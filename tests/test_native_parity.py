#!/usr/bin/env python3
"""Parity test: native C++ engine vs pure-numpy reference.

Builds the synthetic dataset, adds the same entity set to both paths, and
compares coverage, distance, and the full weighted objective (the engine owns
the weighted formula authoritatively; scoring.weighted_score() is the parity
reference). S8 declared tolerance: <= 0.01 percentage points absolute (same
haversine math, fp noise only).
"""

import subprocess
import sys
import tempfile
from pathlib import Path

import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from roster_optimizer.database import load_all
from roster_optimizer.scoring import access_score, compute_coverage, distance_score, weighted_score
from roster_optimizer.fast_engine import NativeEngine


def main() -> int:
    repo = Path(__file__).resolve().parent.parent
    with tempfile.TemporaryDirectory() as tmp:
        db = Path(tmp) / "roster.db"
        result = subprocess.run(
            [sys.executable, str(repo / "tools" / "build_database.py"), "--output", str(db), "--layout", "se_michigan"],
            capture_output=True, text=True,
        )
        if result.returncode != 0:
            print(f"database build failed:\n{result.stdout}\n{result.stderr}")
            return 1
        return _run(repo, db)


def _run(repo: Path, db: Path) -> int:
    pool, members, thresholds, _ = load_all(db)

    eng = NativeEngine(members, pool, thresholds)

    # Deterministic entity pick: every 30th entity, 5 of them
    entity_names = eng.entity_list
    picks = [entity_names[i] for i in range(0, len(entity_names), 30)][:5]
    print(f"Testing {len(picks)} entities: {picks}")

    # Add to native engine
    for ent in picks:
        assert eng.add(ent), f"failed to add {ent}"

    native_score = eng.score()

    # Build the same roster in the reference path
    net = pool[pool["entity"].isin(picks)].reset_index(drop=True)
    reference_score = access_score(members, thresholds, net)

    # Per-cell comparison
    reference_cov = compute_coverage(members, thresholds, net)
    # Native per-cell score is not exposed — compare via the aggregate only

    print(f"Native score:    {native_score:.4f}%")
    print(f"Reference score: {reference_score:.4f}%")
    diff = abs(native_score - reference_score)
    print(f"Absolute diff:   {diff:.4f} percentage points")

    # Candidate delta sanity: native delta for a non-picked entity should be > 0
    remaining = [e for e in entity_names if e not in set(picks)]
    cand = remaining[0]
    native_delta = eng.delta_candidate(cand)
    print(f"Native delta for {cand!r}: {native_delta:+.4f} points")

    # ── distance objective parity: native vs numpy reference ──
    native_dist = eng.distance_score()
    reference_dist = distance_score(members, pool, thresholds, net)
    print(f"Native distance:    {native_dist:.4f}%")
    print(f"Reference distance: {reference_dist:.4f}%")
    dist_diff = abs(native_dist - reference_dist)
    print(f"Absolute distance diff: {dist_diff:.4f} percentage points")

    # Distance delta sanity: a non-picked entity's distance delta should be >= 0
    native_dist_delta = eng.delta_distance_candidate(cand)
    print(f"Native distance delta for {cand!r}: {native_dist_delta:+.4f} points")

    # ── weighted objective parity: native (engine-owned) vs numpy reference ──
    weights = {"efficiency": 0.15, "effectiveness": 0.15}
    eng.set_objective(weights, distance_weight=0.3)
    native_weighted = eng.weighted_score()

    pool_stats = {
        c: {"min": float(pool[c].min()), "max": float(pool[c].max())}
        for c in weights
    }
    ref_weighted_ref_inputs = weighted_score(
        reference_score, net, weights, pool_stats,
        distance=reference_dist, distance_weight=0.3,
    )
    native_weighted_for_native_inputs = weighted_score(
        native_score, net, weights, pool_stats,
        distance=native_dist, distance_weight=0.3,
    )
    print(f"Native weighted:  {native_weighted:.4f}%")
    print(f"Ref weighted (ref inputs): {ref_weighted_ref_inputs:.4f}%")
    print(f"Ref weighted (native inputs): {native_weighted_for_native_inputs:.4f}%")
    wdiff_ref = abs(native_weighted - ref_weighted_ref_inputs)
    wdiff_native = abs(native_weighted - native_weighted_for_native_inputs)
    print(f"Weighted parity (vs ref inputs):   {wdiff_ref:.4f} percentage points")
    print(f"Weighted parity (vs native inputs): {wdiff_native:.4f} percentage points")

    # Weighted candidate parity: native vs numpy reference on the same candidate
    remaining_before = [e for e in entity_names if e not in set(picks)]
    cand = remaining_before[0]
    native_cand = eng.weighted_score_candidate(cand)
    cand_df = pd.concat([net, pool[pool["entity"] == cand]], ignore_index=True)
    ref_cand = weighted_score(
        access_score(members, thresholds, cand_df), cand_df,
        weights, pool_stats,
        distance=distance_score(members, pool, thresholds, cand_df),
        distance_weight=0.3,
    )
    cand_diff = abs(native_cand - ref_cand)
    print(f"Candidate weighted: native {native_cand:.4f}%  ref {ref_cand:.4f}%  diff {cand_diff:.4f} pt")

    # S8 declared tolerance: 0.01 percentage points on every scalar.
    passed = (diff <= 0.01 and native_delta > 0 and dist_diff <= 0.01
              and native_dist_delta >= -0.01
              and wdiff_ref <= 0.01 and wdiff_native <= 0.01
              and cand_diff <= 0.01)
    print("PASS" if passed else "FAIL")
    return 0 if passed else 1


if __name__ == "__main__":
    raise SystemExit(main())
