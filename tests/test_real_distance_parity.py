#!/usr/bin/env python3
"""Parity on REAL data, focused on the distance objective.

The distance objective is the radius-normalized access ramp: each member
contributes max(0, 1 − d/r) against its cell radius r, cell value = 100 ×
mean contribution, scalar = mean over scored cells. This test loads the real
database at the SE-Michigan scope, subsamples it to a size the numpy reference
can hold, and compares coverage, distance, the max_distance diagnostic, and
candidate deltas. Skips if the real DB is absent.

Usage: .venv/bin/python tests/test_real_distance_parity.py [entities] [prov_per_entity]
"""
from __future__ import annotations

import sys
from pathlib import Path

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

from roster_optimizer.database import load_all  # noqa: E402
from roster_optimizer.fast_engine import NativeEngine  # noqa: E402
from roster_optimizer.scoring import (  # noqa: E402
    EARTH_RADIUS_MI,
    access_score,
    distance_score,
    weighted_score,
)

DB = ROOT / "data" / "roster_real.db"
SCOPE = {"id": "se-michigan", "label": "SE Michigan · 3 counties",
         "states": {"mi"}, "counties": {"wayne", "oakland", "macomb"}, "enabled": True}
MAX_BYTES = 450_000_000  # bound the numpy reference's provider×member matrix


def reference_max_distance(members: pd.DataFrame, pool: pd.DataFrame) -> float:
    """Chunked equivalent of scoring.distance_score's max over all pairs."""
    m_lat = members["lat"].to_numpy(np.float64)
    m_lon = members["lon"].to_numpy(np.float64)
    p_lat = pool["lat"].to_numpy(np.float64)
    p_lon = pool["lon"].to_numpy(np.float64)
    best = 0.0
    chunk = max(1, MAX_BYTES // (8 * len(members)))
    for i in range(0, len(p_lat), chunk):
        pl, pn = p_lat[i:i + chunk], p_lon[i:i + chunk]
        phi1 = np.radians(m_lat)[:, None]
        phi2 = np.radians(pl)[None, :]
        dphi = phi2 - phi1
        dl = np.radians(pn)[None, :] - np.radians(m_lon)[:, None]
        a = np.sin(dphi / 2) ** 2 + np.cos(phi1) * np.cos(phi2) * np.sin(dl / 2) ** 2
        d = 2 * np.arcsin(np.sqrt(np.clip(a, 0, 1))) * EARTH_RADIUS_MI
        best = max(best, float(d.max()))
    return best


def engine_distance_internals(eng: NativeEngine) -> dict:
    """Additive diagnostics added with the S2 engine; absent from the dense
    engine, in which case the caller skips the internals comparison.
    The singleton normalization slots are retired — raw_access replaces them."""
    probe = getattr(eng, "distance_internals", None)
    if probe is None:
        return {}
    d = probe()
    return {"max_distance": d["max_distance"], "raw": d["raw_access"]}


def subsample(pool: pd.DataFrame, entities: int, prov_per_entity: int) -> pd.DataFrame:
    # Entity names in the real DB are uppercase; NativeEngine.entity_list is
    # lowercased. Normalize once so the reference and the engine select the
    # same rows (an empty reference roster scores 0 and hides everything).
    pool = pool.copy()
    pool["entity"] = pool["entity"].astype(str).str.lower()
    counts = pool.groupby("entity")["id"].size().sort_values(ascending=False)
    keep = list(counts.index[:entities])
    parts = [g.head(prov_per_entity) for _, g in pool[pool["entity"].isin(keep)].groupby("entity")]
    return pd.concat(parts, ignore_index=True)


def main() -> int:
    if not DB.exists():
        print(f"SKIP: {DB} not present")
        return 0
    n_entities = int(sys.argv[1]) if len(sys.argv) > 1 else 380
    prov_per_entity = int(sys.argv[2]) if len(sys.argv) > 2 else 8

    pool, members, thresholds, _ = load_all(DB, scope=SCOPE)
    pool = subsample(pool, n_entities, prov_per_entity)
    print(f"scope={SCOPE}  providers={len(pool)} entities={pool['entity'].nunique()} "
          f"members={len(members)} cells={sum(len(s) for c in thresholds.values() for s in c.values())}")

    eng = NativeEngine(members, pool, thresholds)
    names = eng.entity_list
    picks = names[:: max(1, len(names) // 5)][:5]
    for ent in picks:
        assert eng.add(ent), f"failed to add {ent}"
    roster = pool[pool["entity"].isin(picks)].reset_index(drop=True)

    native_cov = eng.score()
    ref_cov = access_score(members, thresholds, roster)

    native_dist = eng.distance_score()
    ref_dist = distance_score(members, pool, thresholds, roster)

    internals = engine_distance_internals(eng)
    ref_max = reference_max_distance(members, pool)

    # The real build has NULL effectiveness/efficiency for every provider row,
    # so fast_engine drops them (object dtype -> not numeric) and the engine
    # carries metric_count = 0: a non-zero column weight would be silently
    # ignored. Derive the columns instead of assuming them, and say so.
    metric_cols = [c for c in ("efficiency", "effectiveness")
                   if c in pool.columns and pd.api.types.is_numeric_dtype(pool[c])
                   and pool[c].notna().any()]
    weights = {c: 0.15 for c in metric_cols}
    if not metric_cols:
        print("note: no usable metric columns in this build "
              "(effectiveness/efficiency are NULL) -> objective is access + distance only")

    eng.set_objective(weights, distance_weight=0.3)
    native_w = eng.weighted_score()
    pool_stats = {c: {"min": float(pool[c].min()), "max": float(pool[c].max())} for c in weights}
    ref_w = weighted_score(ref_cov, roster, weights, pool_stats,
                           distance=ref_dist, distance_weight=0.3)

    cand = next(e for e in names if e not in set(picks))
    cand_df = pd.concat([roster, pool[pool["entity"] == cand]], ignore_index=True)
    native_wc = eng.weighted_score_candidate(cand)
    ref_wc = weighted_score(
        access_score(members, thresholds, cand_df), cand_df, weights, pool_stats,
        distance=distance_score(members, pool, thresholds, cand_df), distance_weight=0.3,
    )

    print(f"coverage   native {native_cov:10.4f}%   ref {ref_cov:10.4f}%   diff {abs(native_cov-ref_cov):.4f}")
    print(f"distance   native {native_dist:10.4f}%   ref {ref_dist:10.4f}%   diff {abs(native_dist-ref_dist):.4f}")
    print(f"weighted   native {native_w:10.4f}%   ref {ref_w:10.4f}%   diff {abs(native_w-ref_w):.4f}")
    print(f"candidate  native {native_wc:10.4f}%   ref {ref_wc:10.4f}%   diff {abs(native_wc-ref_wc):.4f}")

    ok = (abs(native_cov - ref_cov) < 0.5 and abs(native_dist - ref_dist) < 0.5
          and abs(native_w - ref_w) < 0.5 and abs(native_wc - ref_wc) < 0.5)
    if internals:
        rel = abs(internals["max_distance"] - ref_max) / max(ref_max, 1e-9)
        print(f"max_distance engine {internals['max_distance']:.6f} mi   ref {ref_max:.6f} mi   rel err {rel:.2e}")
        print(f"raw access engine {internals['raw']:.4f}  (native distance {native_dist:.4f})")
        ok = ok and rel < 1e-9
    else:
        print("max_distance internals: not exposed by this engine build (skipped)")
    print("PASS" if ok else "FAIL")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
