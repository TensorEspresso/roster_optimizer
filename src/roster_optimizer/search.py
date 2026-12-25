"""Two-phase steepest-ascent local search optimizer.

The shipped algorithm is steepest-ascent local search (search_mode="steepest",
the default): each phase evaluates the whole neighborhood and commits the best
improving move. Ties break by entity name, so a plan is a pure function of the
database state. "first_improvement" remains an optional variant.

Phase 1: Greedy additions — add entities one at a time, picking the best scorer.
    (Lazy greedy, steepest + metric-free only: stale gains are upper bounds, so
    only contenders that could still win are re-evaluated — identical picks.)
Phase 2: Swap refinement — swap one roster entity for one outside entity.

Single scoring path: the native C++ engine, which owns the full weighted
objective (access + distance + metric columns). The numpy reference in
scoring.py exists only for tests — it is not a scoring path.
"""

from __future__ import annotations

import heapq
import time
from dataclasses import dataclass, field

import pandas as pd

from .config import OptimizerConfig
from .fast_engine import NativeEngine

# Epsilon for lazy-greedy near-ties (0-100 score scale): computed deltas
# can wiggle by ~1 ulp between roster states, so gains within this band
# are settled by re-evaluating both contenders, not by stale bounds.
_LAZY_EPS = 1e-9


class NativeScorer:
    """Thin adapter over a NativeEngine with the same per-entity semantics
    the Python-side loop expects."""

    def __init__(self, engine: NativeEngine):
        self.engine = engine

    def score(self) -> float:
        return self.engine.score()

    def set_objective(self, weights: dict | None, distance_weight: float) -> None:
        self.engine.set_objective(weights, distance_weight)

    def weighted_score(self) -> float:
        return self.engine.weighted_score()

    def weighted_score_candidate(self, entity: str) -> float:
        return self.engine.weighted_score_candidate(entity)

    def swap_weighted_score(self, outsider: str, insider: str) -> float:
        self.engine.remove(insider)
        try:
            self.engine.add(outsider)
            return self.engine.weighted_score()
        finally:
            self.engine.remove(outsider)
            self.engine.add(insider)

    def is_aside(self, entity: str) -> bool:
        return self.engine.is_aside(entity)

    def add(self, entity: str) -> bool:
        return self.engine.add(entity)

    def remove(self, entity: str) -> bool:
        return self.engine.remove(entity)

    def clear(self) -> None:
        self.engine.clear()

    def set_aside(self, entity: str, aside: bool) -> bool:
        return self.engine.set_aside(entity, aside)

    def distance_score(self) -> float:
        return self.engine.distance_score()

    def touchable_entities(self) -> set[str]:
        return self.engine.touchable_entities()



@dataclass
class SearchResult:
    """Result from the optimization run."""
    roster: pd.DataFrame
    score: float
    access_score: float = 0.0
    distance_score: float = 0.0
    phases: list[dict] = field(default_factory=list)
    elapsed: float = 0.0
    entities_added: list[str] = field(default_factory=list)
    entities_swapped: list[tuple[str, str]] = field(default_factory=list)
    roster_entities: set[str] = field(default_factory=set)
    additions: list[tuple[str, float]] = field(default_factory=list)   # (entity, delta) in order
    swaps: list[tuple[str, str, float]] = field(default_factory=list)  # (in_e, out_e, delta) in order


class RosterOptimizer:
    """Two-phase steepest-ascent local search for provider roster optimization.

    Requires a NativeEngine — the optimizer runs entirely on it.
    """

    def __init__(
        self,
        pool: pd.DataFrame,
        members: pd.DataFrame,
        thresholds: dict,
        initial_roster: pd.DataFrame,
        config: OptimizerConfig | None = None,
        native: NativeEngine | None = None,
        eligible_entities: set[str] | None = None,
    ):
        if native is None:
            raise TypeError("RosterOptimizer requires a NativeEngine — no fallback path exists")
        self.pool = pool
        self.members = members
        self.thresholds = thresholds
        self.config = config or OptimizerConfig()
        self.native = NativeScorer(native)

        # Current roster state. The entity-name SET is the source of truth;
        # the provider-row DataFrame is materialized on demand from the pool
        # (the `roster` property), so the search loop never touches it and
        # never pays a per-add filter+concat.
        self.roster_entities = set(initial_roster["entity"].dropna().str.lower().unique())
        all_entities = set(pool["entity"].dropna().str.lower().unique())
        self.outside_entities = all_entities - self.roster_entities
        # O2: a network-scoped search restricts the candidate pool to an
        # eligible set (payer roster ∩ the network's target LOBs). None keeps
        # the universe-wide behavior. The intersection with the pool keeps the
        # candidate list inside the engine's entity index.
        # Kept for _remove_entity: a swapped-out insider re-enters the
        # candidate set only when the eligible gate allows it.
        self._eligible: set[str] | None = None
        if eligible_entities is not None:
            eligible = {str(e).lower() for e in eligible_entities}
            self._eligible = eligible
            self.outside_entities &= (all_entities & eligible)
        self._roster_cache: pd.DataFrame | None = None
        # O1.2: upper-bound prefilter cache — the engine's contributor set.
        # Build-time state; fetched at most once per optimizer.
        self._touchable: set[str] | None = None

        # Set the engine's session objective spec from the config, then
        # pre-sync the native engine with the Python-side roster. Clear
        # first: a reused engine holding a different roster must not score
        # the union while roster_entities reports only the initial set.
        self.native.set_objective(self.config.metric_weights, self.config.distance_weight)
        self.native.clear()
        for entity in sorted(self.roster_entities):
            if not self.native.is_aside(entity):
                self.native.add(entity)

        self.phases: list[dict] = []
        self._last_additions: list[tuple[str, float]] = []
        self._last_swaps: list[tuple[str, str, float]] = []
        # Lazy-greedy heap: [(-gain, entity)], gains are upper bounds on the
        # entity's true delta at the current roster (Phase 1 only).
        self._lazy_heap: list[tuple[float, str]] | None = None

    @property
    def roster(self) -> pd.DataFrame:
        """Provider rows for the current roster, materialized from the pool.

        The entity-name set is the source of truth; this DataFrame is built
        on demand and cached, and invalidated on every add/remove, so the
        search loop never reads it and never pays a per-add filter+concat.
        Entity matching is case-insensitive — the pool may carry mixed case.
        """
        if self._roster_cache is None:
            keys = self.pool["entity"].astype(str).str.lower()
            self._roster_cache = self.pool[keys.isin(self.roster_entities)].reset_index(drop=True)
        return self._roster_cache

    def score(self) -> float:
        """Weighted score of the current roster."""
        return self._score()

    # ------------------------------------------------------------------
    # Scoring
    # ------------------------------------------------------------------

    def _score(self) -> float:
        """Weighted score of the current roster (engine-owned formula)."""
        return self.native.weighted_score()

    def _access(self) -> float:
        """Native coverage score (0-100) for the current roster."""
        return self.native.score()

    def _distance(self) -> float:
        """Native distance score (0-100) for the current roster."""
        return self.native.distance_score()

    def _add_entity(self, entity: str) -> None:
        self.roster_entities.add(entity.lower())
        self.outside_entities.discard(entity.lower())
        self._roster_cache = None
        self.native.add(entity)

    def _remove_entity(self, entity: str) -> None:
        self.roster_entities.discard(entity.lower())
        # Respect the eligible gate: an ineligible starting member swapped
        # out must not become a candidate again.
        if self._eligible is None or entity.lower() in self._eligible:
            self.outside_entities.add(entity.lower())
        self._roster_cache = None
        self.native.remove(entity)

    def _set_aside(self, entity: str, aside: bool) -> None:
        self.native.set_aside(entity, aside)

    def _log(self, message: str) -> None:
        if self.config.verbosity >= 1:
            print(message)

    # ------------------------------------------------------------------
    # Candidate evaluation
    # ------------------------------------------------------------------

    def _prefilter_active(self) -> bool:
        """True when the touchable prefilter is exact: no metric term.

        A non-contributor entity has weighted delta exactly 0 only when the
        objective has no metric component — otherwise adding it shifts the
        normalized metric sums even with zero geographic reach.
        """
        return all(abs(float(w)) < 1e-12 for w in self.config.metric_weights.values())

    def _candidates(self) -> list[tuple[str, float]]:
        """(entity, weighted delta) for outside entities whose addition improves the
        weighted score, sorted by delta desc, ties broken by entity name. The
        name tie-break keeps the steepest-ascent pick a pure function of the
        data: set-iteration order is hash-randomized per process and would
        otherwise flip tied picks across restarts."""
        current_weighted = self._score()
        outside = self.outside_entities
        # O1.2: upper-bound prefilter. When the objective has no metric term,
        # entities outside the engine's contributor set have weighted delta
        # exactly 0 (adequacy and access are both reach-gated), so evaluating
        # them is wasted work. Contributor set is build-time state — fetch once.
        if self._prefilter_active():
            if self._touchable is None:
                self._touchable = self.native.touchable_entities()
            outside = outside & self._touchable
        scored: list[tuple[str, float]] = []
        for entity in outside:
            if self.native.is_aside(entity):
                continue
            delta = self.native.weighted_score_candidate(entity) - current_weighted
            if delta > 0:
                scored.append((entity, delta))
        # Steepest-ascent selection order: best delta first, ties by name.
        scored.sort(key=lambda x: (-x[1], x[0]))
        return scored

    def _lazy_active(self) -> bool:
        """True when lazy greedy may replace exhaustive Phase-1 evaluation.

        Steepest + metric-free only: adequacy/access gains have diminishing
        returns, so a gain measured at an earlier (smaller) roster is an
        upper bound on the gain at the current roster. Metric (mean-based)
        terms do not guarantee that bound, so they use the exhaustive scan.
        """
        return (self.config.lazy_greedy
                and self.config.search_mode == "steepest"
                and self._prefilter_active())

    def _lazy_init(self) -> None:
        """Evaluate every candidate once and seed the upper-bound heap.

        Only strictly positive deltas enter the heap: a non-positive gain at
        this roster can only shrink as the roster grows (diminishing
        returns), so it can never improve later.
        """
        current_score = self._score()
        outside = self.outside_entities
        if self._touchable is None:
            self._touchable = self.native.touchable_entities()
        outside = outside & self._touchable
        heap: list[tuple[float, str]] = []
        for entity in outside:
            if self.native.is_aside(entity):
                continue
            delta = self.native.weighted_score_candidate(entity) - current_score
            if delta > 0:
                heapq.heappush(heap, (-delta, entity))
        self._lazy_heap = heap

    def _lazy_best(self) -> tuple[str, float] | None:
        """Steepest pick from the heap, re-evaluating only entries that
        could still win; None when the heap is exhausted (no candidate can
        improve — every remaining bound was re-evaluated to <= 0).

        Pops the highest stale bound and re-evaluates it exactly. It
        commits when its fresh gain clears the next entry's stale bound
        by more than _LAZY_EPS; a near-tie is settled by re-evaluating
        the challenger and comparing fresh gains (name breaks exact
        ties). The epsilon exists because computed deltas can wiggle by
        ~1 ulp between roster states (a difference of two rounded
        sums), so a stale bound can sit epsilon-below the true gain.
        The base score is re-queried from the engine each call so deltas
        match the exhaustive scan bit-for-bit.
        """
        current_score = self._score()
        heap = self._lazy_heap
        assert heap is not None
        # Re-evaluate contenders in bound order until the next stale bound
        # is clearly below the best fresh gain. A stale bound is an upper
        # bound on the true gain (diminishing returns, up to ~1 ulp of
        # floating-point wiggle), so once the next bound is below the
        # best fresh gain by more than _LAZY_EPS, no remaining entry can
        # beat it. The _LAZY_EPS margin forces entries whose bound is
        # within epsilon of the best fresh gain to be re-evaluated too,
        # so epsilon-level bound violations cannot flip a tie.
        contenders: list[tuple[float, str]] = []  # (fresh gain, entity)
        while heap:
            _, entity = heapq.heappop(heap)
            fresh = self.native.weighted_score_candidate(entity) - current_score
            if fresh <= 0:
                continue
            contenders.append((fresh, entity))
            best_fresh = max(f for f, _ in contenders)
            if not heap or -heap[0][0] < best_fresh - _LAZY_EPS:
                break
        if not contenders:
            return None
        # Max fresh gain; name breaks exact ties (heap order already
        # encodes it, but the explicit key keeps this a pure function).
        best_fresh = max(f for f, _ in contenders)
        winners = [e for f, e in contenders if f == best_fresh]
        winner = min(winners)
        # Losers go back into the heap with their fresh gain as the new
        # bound: their true gain at the next roster is <= that value.
        for f, e in contenders:
            if e != winner:
                heapq.heappush(heap, (-f, e))
        return winner, best_fresh

    def _eval_swap(self, outsider: str, insider: str) -> float:
        """Weighted score after swapping outsider in for insider (no commit)."""
        return self.native.swap_weighted_score(outsider, insider)

    # ------------------------------------------------------------------
    # Phases
    # ------------------------------------------------------------------

    def phase1_additions(self) -> list[str]:
        """Phase 1: Greedy additions — steepest-ascent selection.

        Each round evaluates every candidate and commits the outside entity
        with the largest delta. The candidate list arrives delta-sorted, so
        the first-improvement loop picks identically. Stops when no candidate
        improves or patience is exhausted.
        """
        mode_label = "Steepest Ascent" if self.config.search_mode == "steepest" else "First Improvement"
        self._log(f"\n--- Phase 1: Greedy Additions ({mode_label}) ---")
        added = []
        additions: list[tuple[str, float]] = []
        no_improve_count = 0
        start_time = time.time()
        initial_score = self._score()
        initial_access = self._access()
        initial_distance = self._distance()
        dist_note = f", distance: {initial_distance:.2f}%" if self.config.distance_weight > 0 else ""
        self._log(f"  Initial score: {initial_score:.2f}% (access: {initial_access:.2f}%{dist_note})")

        lazy = self._lazy_active()
        if lazy:
            self._lazy_init()

        for round_num in range(self.config.max_rounds):
            if self.config.time_budget and (time.time() - start_time) > self.config.time_budget:
                self._log(f"  Time budget reached ({self.config.time_budget}s)")
                break

            best_entity = None
            best_score = initial_score
            best_improvement = 0.0

            if lazy:
                # Lazy greedy: re-evaluate only heap entries that could
                # still win; the returned gain is exact for this roster.
                pick = self._lazy_best()
                if pick is not None:
                    best_entity, best_improvement = pick
                    best_score = self._score() + best_improvement
                if self.config.verbosity >= 2:
                    self._log(f"  Round {round_num + 1}: lazy heap "
                              f"{len(self._lazy_heap or [])} bounds")
            else:
                candidates = self._candidates()

                if self.config.verbosity >= 2:
                    self._log(f"  Round {round_num + 1}: {len(candidates)} candidates (filtered from {len(self.outside_entities)})")

                for entity, delta in candidates:
                    if self.config.search_mode == "first_improvement" and delta > 0:
                        best_improvement = delta
                        best_score = initial_score + delta
                        best_entity = entity
                        break

                    if delta > best_improvement:
                        best_improvement = delta
                        best_score = initial_score + delta
                        best_entity = entity

            # Check convergence
            if self.config.convergence_threshold > 0:
                relative = best_improvement / max(initial_score, 0.001)
                if relative < self.config.convergence_threshold:
                    self._log(f"  Converged at round {round_num + 1} (relative improvement {relative:.4f} < {self.config.convergence_threshold})")
                    break

            if best_entity is None or best_improvement <= 0:
                no_improve_count += 1
                self._log(f"  Round {round_num + 1}: No improvement, {no_improve_count}/{self.config.patience} no-improve")
                if no_improve_count >= self.config.patience:
                    self._log(f"  Stopping after {no_improve_count} rounds without improvement")
                    break
                continue

            # Commit best entity
            self._add_entity(best_entity)
            added.append(best_entity)
            additions.append((best_entity, best_improvement))
            initial_score = best_score
            no_improve_count = 0

            if self.config.verbosity >= 2:
                cur_access = self._access()
                cur_distance = self._distance()
                dist_note = f", distance {cur_distance:.2f}%" if self.config.distance_weight > 0 else ""
                self._log(f"  Round {round_num + 1}: Added '{best_entity}' → score {best_score:.2f}% (+{best_improvement:.2f}%), access {cur_access:.2f}%{dist_note}")

        final_access = self._access()
        final_distance = self._distance()
        self._log(f"  Phase 1 complete: {len(added)} entities added, score {initial_score:.2f}% (access: {final_access:.2f}%)")

        self.phases.append({
            "phase": 1,
            "entities_added": len(added),
            "final_score": initial_score,
            "final_access": round(final_access, 2),
            "final_distance": round(final_distance, 2) if self.config.distance_weight > 0 else None,
            "elapsed": time.time() - start_time,
        })
        self._last_additions = additions

        return added

    def phase2_swaps(self) -> list[tuple[str, str]]:
        """Phase 2: Swap refinement — steepest ascent over (insider, outsider) pairs.

        Steepest mode (the default) scans every pair and commits the best
        improvement; first_improvement commits the first improving pair it
        finds. Stops when no swap improves the score or max_rounds is reached.
        """
        if not self.config.enable_swaps:
            self._log("\n--- Phase 2: Swaps disabled ---")
            return []

        if not self.roster_entities or not self.outside_entities:
            self._log("\n--- Phase 2: Skipped (no entities to swap) ---")
            return []

        mode_label = "Steepest Ascent" if self.config.search_mode == "steepest" else "First Improvement"
        self._log(f"\n--- Phase 2: Swap Refinement ({mode_label}) ---")
        swapped = []
        swap_deltas: list[tuple[str, str, float]] = []
        no_improve_count = 0
        start_time = time.time()
        initial_score = self._score()
        initial_access = self._access()
        initial_distance = self._distance()
        dist_note = f", distance: {initial_distance:.2f}%" if self.config.distance_weight > 0 else ""
        self._log(f"  Starting score: {initial_score:.2f}% (access: {initial_access:.2f}%{dist_note})")

        for round_num in range(self.config.max_rounds):
            if self.config.time_budget and (time.time() - start_time) > self.config.time_budget:
                self._log(f"  Time budget reached ({self.config.time_budget}s)")
                break

            best_swap = None
            best_score = initial_score
            best_improvement = 0.0

            in_entities = sorted(self.roster_entities)
            # Every outside entity, not just addition-improving ones: a swap
            # can improve where the bare addition dilutes (metric means) or
            # the roster already covers the outsider's reach. _candidates()
            # filters to delta > 0 additions, which empties this list after
            # Phase 1 converges and makes Phase 2 dead code.
            out_entities = sorted(e for e in self.outside_entities
                                  if not self.native.is_aside(e))

            for in_entity in in_entities:
                for out_entity in out_entities:
                    score = self._eval_swap(out_entity, in_entity)
                    improvement = score - initial_score

                    if self.config.search_mode == "first_improvement" and improvement > 0:
                        best_improvement = improvement
                        best_score = score
                        best_swap = (in_entity, out_entity)
                        break

                    if improvement > best_improvement:
                        best_improvement = improvement
                        best_score = score
                        best_swap = (in_entity, out_entity)
                if self.config.search_mode == "first_improvement" and best_swap is not None:
                    break

            # Check convergence
            if self.config.convergence_threshold > 0:
                relative = best_improvement / max(initial_score, 0.001)
                if relative < self.config.convergence_threshold:
                    self._log(f"  Converged at round {round_num + 1}")
                    break

            if best_swap is None or best_improvement <= 0:
                no_improve_count += 1
                self._log(f"  Round {round_num + 1}: No improvement, {no_improve_count}/{self.config.patience} no-improve")
                if no_improve_count >= self.config.patience:
                    self._log(f"  Stopping after {no_improve_count} rounds without improvement")
                    break
                continue

            # Commit best swap
            in_e, out_e = best_swap
            self._remove_entity(in_e)
            self._add_entity(out_e)
            swapped.append((in_e, out_e))
            swap_deltas.append((in_e, out_e, best_improvement))
            initial_score = best_score
            no_improve_count = 0

            if self.config.verbosity >= 2:
                cur_access = self._access()
                cur_distance = self._distance()
                dist_note = f", distance {cur_distance:.2f}%" if self.config.distance_weight > 0 else ""
                self._log(f"  Round {round_num + 1}: Swapped '{in_e}' → '{out_e}' → score {best_score:.2f}% (+{best_improvement:.2f}%), access {cur_access:.2f}%{dist_note}")

        final_access = self._access()
        final_distance = self._distance()
        self._log(f"  Phase 2 complete: {len(swapped)} swaps, score {initial_score:.2f}% (access: {final_access:.2f}%)")

        self.phases.append({
            "phase": 2,
            "swaps": len(swapped),
            "final_score": initial_score,
            "final_access": round(final_access, 2),
            "final_distance": round(final_distance, 2) if self.config.distance_weight > 0 else None,
            "elapsed": time.time() - start_time,
        })
        self._last_swaps = swap_deltas

        return swapped

    def optimize(self) -> SearchResult:
        """Run the full optimization."""
        overall_start = time.time()
        entities_added = []
        entities_swapped = []

        if not self.config.swap_only:
            entities_added = self.phase1_additions()

        entities_swapped = self.phase2_swaps()

        final_roster = self.roster
        final_score = self._score()
        elapsed = time.time() - overall_start

        final_access = self._access()
        final_distance = self._distance()
        dist_note = f", distance: {final_distance:.2f}%" if self.config.distance_weight > 0 else ""
        self._log(f"\n=== Final Score: {final_score:.2f}% (access: {final_access:.2f}%{dist_note}) ===")
        self._log(f"  Entities in roster: {len(self.roster_entities)}")
        self._log(f"  Providers in roster: {len(final_roster)}")
        self._log(f"  Time: {elapsed:.1f}s")

        return SearchResult(
            roster=final_roster,
            score=final_score,
            access_score=final_access,
            distance_score=final_distance,
            elapsed=elapsed,
            entities_added=entities_added,
            entities_swapped=entities_swapped,
            roster_entities=set(self.roster_entities),
            additions=list(self._last_additions),
            swaps=list(self._last_swaps),
        )
