"""O3.2: the suite optimizer — steepest-ascent roster-first search over the collective objective.

This module owns the SEARCH; it does not touch SQLite or the warm-engine cache.
The caller (web_app `_optimize_suite`) acquires one engine per network, builds
``SuiteNetwork`` contexts, and hands them here. The suite optimizer then runs the
steepest-ascent roster-first loop from PLAN §5.2 — each round evaluates every
candidate contract and commits the largest net gain:

    add the entity with the largest NET gain (gain − contract cost > 0),
    re-derive membership, repeat.

Two decision layers (PLAN §1.2):
  * roster moves — contract a new (entity, LOB) pair. A fresh pair costs
    ``CostModel.contract``; adding a LOB to an already-contracted entity is the
    "extend" move at the cheaper ``CostModel.extend`` (O3.3).
  * membership moves — after each roster move, every network re-picks its members
    by re-running the O2 membership search (owner decision 2026-12-17: exact,
    reuses the proven per-network search).

Membership is free; contracting is not, so the loop only adds a contract when
its objective gain beats ``CostModel.contract``. The whole run is a PROPOSAL:
engines are restored to the membership they were acquired with before returning,
exactly as `_optimize_network` does for a single network.

An optional ``on_move`` hook lets a caller watch the plan build: it fires after
every committed roster move with the move and the collective objective so far
(the web layer streams it live while the run is in flight).
"""

from __future__ import annotations

import time
from collections.abc import Callable
from dataclasses import dataclass, field

import pandas as pd

from .config import OptimizerConfig
from .fast_engine import NativeEngine
from .search import RosterOptimizer
from .suite import CostModel, collective_objective


@dataclass
class SuiteNetwork:
    """One network in the suite: its engine, data and definition, search-ready.

    The engine is acquired synced to the network's SAVED membership. ``targets``
    is the network's target-LOB set (lowercase; empty gates nothing). The
    objective fields mirror what the scoring pass sets on the engine.
    """
    network_id: int
    name: str
    engine: NativeEngine
    pool: pd.DataFrame
    members: pd.DataFrame
    thresholds: dict
    suite_weight: float
    targets: set[str]
    metric_weights: dict[str, float]
    access_weight: float
    saved_membership: list[str]         # entity names the engine was acquired with


@dataclass
class SuiteMove:
    """One roster move in the plan: contract an (entity, LoB) pair."""
    action: str                         # "contract" (fresh) or "extend" (add a LoB)
    entity: str
    lob: str = ""                       # the LoB being contracted for
    lobs: list[str] = field(default_factory=list)   # [lob], kept for the apply writer
    gain: float = 0.0                   # net gain = objective delta − cost
    cost: float = 0.0
    score_delta: float = 0.0            # weight-normalized Σ w × delta (the objective's score part)


@dataclass
class SuiteResult:
    """The suite optimization proposal."""
    moves: list[SuiteMove] = field(default_factory=list)
    objective_before: float = 0.0
    objective_after: float = 0.0
    contracted_before: int = 0
    contracted_after: int = 0
    networks: dict = field(default_factory=dict)   # network_id -> {score_before, score_after}
    final_membership: dict = field(default_factory=dict)  # network_id -> sorted entity names
    elapsed: float = 0.0


def _eligible_for(sn: SuiteNetwork, contracted_lobs: dict[str, set[str]]) -> set[str]:
    """Entities eligible for this network: contracted for one of its target LOBs."""
    if not sn.targets:
        return set(contracted_lobs)
    return {name for name, lobs in contracted_lobs.items() if lobs & sn.targets}


def _metric_weights_for(sn: SuiteNetwork) -> dict[str, float]:
    """Network metric weights filtered to the engine's actual metric columns."""
    cols = set(sn.engine.metric_columns)
    return {k: float(v) for k, v in sn.metric_weights.items() if k in cols}


def _sync_engine(sn: SuiteNetwork, membership: list[str]) -> None:
    """Set the engine's roster to exactly ``membership`` (add missing, drop extra)."""
    current = set(sn.engine.roster_entities())
    target = set(membership)
    for nm in sorted(current - target):
        sn.engine.remove(nm)
    for nm in sorted(target - current):
        sn.engine.add(nm)


def _derive_membership(sn: SuiteNetwork, eligible: set[str], initial_membership: list[str],
                       enable_swaps: bool, max_rounds: int, patience: int) -> tuple[list[str], float]:
    """Re-derive one network's membership with the O2 search. Returns (membership, score).

    The RosterOptimizer sets the engine objective from the config and pre-syncs
    the roster, so this is self-contained. It leaves the engine holding the
    derived membership — the caller keeps the suite in its working state and
    restores everything once at the end.
    """
    config = OptimizerConfig(
        metric_weights=_metric_weights_for(sn),
        distance_weight=sn.access_weight,
        enable_swaps=enable_swaps,
        max_rounds=max_rounds,
        patience=patience,
        verbosity=0,
    )
    # dtype=object keeps the column string-typed when the membership is empty.
    initial = pd.DataFrame({"entity": pd.Series(list(initial_membership), dtype=object)})
    opt = RosterOptimizer(sn.pool, sn.members, sn.thresholds, initial,
                          config=config, native=sn.engine, eligible_entities=eligible)
    result = opt.optimize()
    return sorted(sn.engine.roster_entities()), float(result.score)


def _network_scores(networks: list[SuiteNetwork]) -> dict[int, tuple[float, float]]:
    """{network_id: (weighted_score, suite_weight)} for the current engine rosters."""
    return {sn.network_id: (float(sn.engine.weighted_score()), sn.suite_weight)
            for sn in networks}


def optimize_suite(networks: list[SuiteNetwork],
                   contracted: dict[str, set[str]],
                   candidates: list[tuple[str, set[str]]],
                   cost_model: CostModel,
                   max_moves: int = 20,
                   enable_swaps: bool = False,
                   max_rounds: int = 30,
                   patience: int = 5,
                   on_move: Callable[[SuiteMove, float], None] | None = None) -> SuiteResult:
    """Steepest-ascent roster-first search over the suite's collective objective. A proposal.

    ``contracted`` maps entity name -> held LOB set (the current payer roster).
    ``candidates`` is the (entity, LOB) move set not yet contracted — the caller
    cuts it by reach (the O1.2 touchable prefilter) so this loop never evaluates
    an entity that cannot contribute. Returns a ``SuiteResult``; writes nothing.

    ``on_move(move, objective)`` is an optional progress hook: it fires after
    each committed roster move — once that round's membership re-derivation is
    done — with the move and the collective objective so far (costs counted
    fresh-vs-extend exactly as the final ``objective_after`` counts them). It
    only observes; the run's proposal semantics are unchanged.
    """
    t0 = time.time()

    # Apply each network's objective up front so the baseline scores are
    # meaningful regardless of how the engines were acquired.
    for sn in networks:
        sn.engine.set_objective(_metric_weights_for(sn), sn.access_weight)

    # Snapshot the membership each engine was acquired with, for restoration.
    saved = {sn.network_id: list(sn.saved_membership) for sn in networks}
    # Mutable copy of the contract state (entity -> LOB set).
    state = {name: set(lobs) for name, lobs in contracted.items()}

    scores_before = _network_scores(networks)
    objective_before = collective_objective(scores_before, 0, 0, cost_model)
    # The collective objective is the weight-normalized average, so every
    # move's score part lands on the same 0–100 scale the objective reports.
    weight_sum = sum(sn.suite_weight for sn in networks)

    moves: list[SuiteMove] = []
    candidate_map = {name: set(lobs) for name, lobs in candidates}
    final_mem: dict[int, list[str]] = {}

    try:
        for _ in range(max_moves):
            # Per-round snapshot: engine rosters do not change during a candidate
            # scan, so each network's base score is read once.
            base = {sn.network_id: sn.engine.weighted_score() for sn in networks}

            best_entity: str | None = None
            best_lob: str | None = None
            best_net = 0.0
            best_move: SuiteMove | None = None

            # Per-LoB move set: consider contracting each uncontracted LoB of each
            # candidate. A fresh (entity, LoB) costs `contract`; adding a LoB to an
            # already-contracted entity is the cheaper amendment (`extend`). The gain
            # counts only the networks this LoB makes the entity eligible for.
            for entity in sorted(candidate_map):
                have = state.get(entity, set())
                # An entity with no LOB tags still gets one "any" move: eligible for
                # networks without a target LoB, never for a targeted one.
                for lob in sorted(candidate_map[entity]) or [""]:
                    if lob in have:
                        continue
                    action = "extend" if entity in state else "contract"
                    cost = cost_model.extend if action == "extend" else cost_model.contract
                    score_delta = 0.0
                    for sn in networks:
                        if sn.targets and lob not in sn.targets:
                            continue
                        # Entities outside the engine's own pool index fall back to
                        # the base score, contributing delta 0 — no guard needed.
                        delta = sn.engine.weighted_score_candidate(entity) - base[sn.network_id]
                        score_delta += sn.suite_weight * delta
                    if weight_sum > 0:
                        score_delta /= weight_sum
                    net = score_delta - cost
                    if net > best_net:
                        best_net = net
                        best_entity = entity
                        best_lob = lob
                        best_move = SuiteMove(action=action, entity=entity, lob=lob,
                                              lobs=[lob] if lob else [], gain=net, cost=cost,
                                              score_delta=score_delta)

            if best_move is None or best_entity is None or best_lob is None:
                break

            # Commit the roster move, then re-derive membership everywhere.
            state.setdefault(best_entity, set()).add(best_lob)
            for sn in networks:
                elig = _eligible_for(sn, state)
                _derive_membership(sn, elig, sorted(sn.engine.roster_entities()),
                                   enable_swaps, max_rounds, patience)
            moves.append(best_move)
            if on_move is not None:
                # Progress hook: the move committed this round and the collective
                # objective after the re-derivation above. Counted fresh-vs-extend
                # exactly as the final objective_after counts them.
                n_fresh = sum(1 for m in moves if m.action == "contract")
                on_move(best_move, collective_objective(
                    _network_scores(networks), n_fresh, len(moves) - n_fresh, cost_model))
            if state[best_entity] >= candidate_map[best_entity]:
                del candidate_map[best_entity]
        # Final derived state, captured BEFORE the engines are restored below.
        scores_after = _network_scores(networks)
        final_mem = {sn.network_id: sorted(sn.engine.roster_entities()) for sn in networks}
    finally:
        # A proposal: put every engine back to the membership it was acquired with.
        for sn in networks:
            _sync_engine(sn, saved[sn.network_id])

    # Final objective: fresh contracts and cheaper extensions counted as such
    # (the same accounting the on_move hook uses mid-run).
    n_fresh = sum(1 for m in moves if m.action == "contract")
    objective_after = collective_objective(scores_after, n_fresh,
                                           len(moves) - n_fresh, cost_model)

    net_scores = {}
    for sn in networks:
        net_scores[sn.network_id] = {
            "name": sn.name,
            "score_before": round(scores_before[sn.network_id][0], 2),
            "score_after": round(scores_after[sn.network_id][0], 2),
            "suite_weight": sn.suite_weight,
            "members_before": len(sn.saved_membership),
            "members_after": len(final_mem.get(sn.network_id, [])),
            "final": final_mem.get(sn.network_id, []),
        }

    return SuiteResult(
        moves=moves,
        objective_before=round(objective_before, 4),
        objective_after=round(objective_after, 4),
        contracted_before=len(contracted),
        contracted_after=len(state),
        networks=net_scores,
        final_membership=final_mem,
        elapsed=round(time.time() - t0, 2),
    )
