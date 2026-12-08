#!/usr/bin/env python3
"""Parity gate for the adequacy_reach prune (S2).

The SE-Michigan scope sits inside its own r + rho bound, so the prune never
fires there and a parity run cannot prove the prune exact. This test uses two
far-apart Michigan counties (wayne + isabella), where providers in one county
are provably out of reach of the other, asserts the prune fires (reach_prunes >
0), and compares the native coverage score against the numpy reference on the
same roster and the same candidate. Skips if the real DB is absent.

Usage: .venv/bin/python tests/test_reach_prune_parity.py
"""
from __future__ import annotations

import sys
from pathlib import Path

import pandas as pd

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

from roster_optimizer.database import load_all  # noqa: E402
from roster_optimizer.fast_engine import NativeEngine  # noqa: E402
from roster_optimizer.scoring import access_score  # noqa: E402

DB = ROOT / "data" / "roster_real.db"
SCOPE = {"id": "wayne-isabella", "label": "wayne + isabella",
         "states": {"mi"}, "counties": {"wayne", "isabella"}, "enabled": True}


def main() -> int:
    if not DB.exists():
        print(f"SKIP: {DB} not present")
        return 0

    pool, members, thresholds, _ = load_all(DB, scope=SCOPE)
    # Real DB entity names are uppercase; NativeEngine lowercases them.
    pool = pool.copy()
    pool["entity"] = pool["entity"].astype(str).str.lower()
    eng = NativeEngine(members, pool, thresholds)

    names = eng.entity_list
    picks = names[:: max(1, len(names) // 5)][:5]
    for ent in picks:
        assert eng.add(ent), f"failed to add {ent}"

    native_score = eng.score()
    roster = pool[pool["entity"].isin(picks)].reset_index(drop=True)
    ref_score = access_score(members, thresholds, roster)

    cand = next(e for e in names if e not in set(picks))
    native_cand = eng.score_candidate(cand)
    cand_df = pd.concat([roster, pool[pool["entity"] == cand]], ignore_index=True)
    ref_cand = access_score(members, thresholds, cand_df)

    stats = eng.cache_stats()
    prunes = stats["reach_prunes"]
    print(f"reach_prunes {prunes} over {stats['mask_misses']} mask materializations")
    if prunes <= 0:
        print("FAIL: the prune never fired; this scope does not exercise the bound")
        return 1

    print(f"coverage  native {native_score:10.4f}%  ref {ref_score:10.4f}%  diff {abs(native_score - ref_score):.6f}")
    print(f"candidate native {native_cand:10.4f}%  ref {ref_cand:10.4f}%  diff {abs(native_cand - ref_cand):.6f}")

    ok = abs(native_score - ref_score) < 0.5 and abs(native_cand - ref_cand) < 0.5
    print("PASS" if ok else "FAIL")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())