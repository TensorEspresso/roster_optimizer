#!/usr/bin/env python3
"""S8 gates: scale, warm-switch and build budgets on the real database.

Scores the two saved networks at opposite ends of the cell range — network 27
(two counties) and network 28 (736 cells, Indiana statewide) — and checks the
declared budgets: (the PLAN's networks 7/8 fixtures no longer exist in the
database; 27/28 are the current extremes):

1. warm scope switch < 1 s (second score of a network, warm-engine hit path),
2. SE-Michigan engine build <= 15 s single-threaded,
3. Michigan statewide engine build <= 60 s single-threaded,
4. reach-pool adequacy >= county-scoped adequacy (the reach pool only adds
   coverage; it never removes what county scoping got right).

Usage: .venv/bin/python tests/test_network_scale.py
"""
from __future__ import annotations

import sys
import time
from pathlib import Path

import pandas as pd

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

DB = ROOT / "data" / "roster_real.db"
SE_MI = {"id": "se-michigan", "label": "SE Michigan · 3 counties",
         "states": {"mi"}, "counties": {"wayne", "oakland", "macomb"}, "enabled": True}
MI = {"id": "michigan", "label": "Michigan", "states": {"mi"},
      "counties": set(), "enabled": True}

WARM_BUDGET_S = 1.0
SE_MI_BUILD_BUDGET_S = 15.0
MI_BUILD_BUDGET_S = 60.0


def _build_time(members: pd.DataFrame, pool: pd.DataFrame, thresholds: dict) -> float:
    from roster_optimizer.fast_engine import NativeEngine
    t0 = time.time()
    NativeEngine(members, pool, thresholds)
    return time.time() - t0


def main() -> int:
    if not DB.exists():
        print("SKIP: roster_real.db not present")
        return 0
    import roster_optimizer.web_app as wa

    ok = True

    # 1. scale + warm switch on networks 7 and 8.
    for nid, label in ((27, "network 27 (2 counties)"), (28, "network 28 (736 cells)")):
        t0 = time.time()
        out = wa._score_network(str(DB), nid)
        cold = time.time() - t0
        if "error" in out:
            print(f"{label}: ERROR {out['error']}")
            ok = False
            continue
        t0 = time.time()
        out2 = wa._score_network(str(DB), nid)
        warm = time.time() - t0
        same = (out["adequacy"], out["access"], out["weighted"]) == \
               (out2["adequacy"], out2["access"], out2["weighted"])
        good = warm < WARM_BUDGET_S and same
        ok &= good
        print(f"{label}: cold {cold:.2f}s warm {warm:.2f}s (<{WARM_BUDGET_S}s) "
              f"identical {same} adeq={out['adequacy']} acc={out['access']} "
              f"{'OK' if good else 'FAIL'}")

    # 2./3. build budgets, single-threaded.
    from roster_optimizer.database import load_all
    for scope, budget in ((SE_MI, SE_MI_BUILD_BUDGET_S), (MI, MI_BUILD_BUDGET_S)):
        t0 = time.time()
        pool, members, thresholds, _ = load_all(DB, scope=scope)
        load_s = time.time() - t0
        build_s = _build_time(members, pool, thresholds)
        good = build_s <= budget
        ok &= good
        print(f"{scope['id']}: load {load_s:.2f}s build {build_s:.2f}s "
              f"(<{budget:.0f}s) cells={len(thresholds) and sum(len(v) for v in thresholds.values())} "
              f"{'OK' if good else 'FAIL'}")

    # 4. reach pool only adds coverage.
    t0 = time.time()
    pool_n, members_n, thresholds_n, _ = load_all(DB, scope=SE_MI)
    load_n = time.time() - t0
    pool_c = pool_n[pool_n["county"].isin(SE_MI["counties"])].reset_index(drop=True)
    from roster_optimizer.fast_engine import NativeEngine
    eng_n = NativeEngine(members_n, pool_n, thresholds_n)
    eng_c = NativeEngine(members_n, pool_c, thresholds_n)
    # Roster from the in-scope pool so coverage is non-vacuous.
    names = sorted(set(pool_c["entity"]))[:25]
    for nm in names:
        eng_n.add(nm)
        eng_c.add(nm)
    adeq_n, adeq_c = eng_n.score(), eng_c.score()
    good = adeq_n >= adeq_c - 1e-9 and adeq_n > 0.0
    ok &= good
    print(f"SE-MI reach monotonic: national {adeq_n:.6f} >= county-scoped {adeq_c:.6f} "
          f"(pool {len(pool_n)} vs {len(pool_c)} providers) {'OK' if good else 'FAIL'}")

    print("PASS" if ok else "FAIL")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())