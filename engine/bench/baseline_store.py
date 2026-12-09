#!/usr/bin/env python3
"""S1 baseline harness: measure the native engine's build cost per scope.

Reports, for each geography scope: rows loaded, build wall time, peak process
RSS, and the analytic size of the engine's dense stores (entity_cell_mask =
E x C x ceil(M/64) x 8 bytes; entity_member_dist = E x M x 8 bytes) so a
county-local rewrite (S2) can be judged against a measured before-number.

Usage: .venv/bin/python engine/bench/baseline_store.py [michigan ...]
"""
from __future__ import annotations

import resource
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))

from roster_optimizer.database import load_all
from roster_optimizer.fast_engine import NativeEngine

# Bench presets: the app derives its scope from the networks table; the bench
# keeps fixed geographies so stored baselines stay comparable.
SCOPE_PRESETS = {
    "se-michigan": {"id": "se-michigan", "label": "SE Michigan · 3 counties",
                    "states": {"mi"}, "counties": {"wayne", "oakland", "macomb"}},
    "michigan": {"id": "michigan", "label": "Michigan · all counties",
                 "states": {"mi"}, "counties": None},
}

DB = Path(__file__).resolve().parents[2] / "data" / "roster_real.db"


def rss_bytes() -> int:
    return resource.getrusage(resource.RUSAGE_SELF).ru_maxrss  # macOS: bytes


def analytic_bytes(pool, members, thresholds) -> tuple[int, int]:
    e = pool["entity"].astype(str).str.lower().nunique()
    m = len(members)
    c = sum(len(specs) for county in thresholds.values() for specs in county.values())
    words = (m + 63) // 64
    return e * c * words * 8, e * m * 8


def run(scope_id: str) -> None:
    if scope_id == "derived":
        # The scope the app derives from the saved networks table (both saved
        # networks, union of their states) rather than a launch preset.
        import sqlite3

        from roster_optimizer.scope import derive_scope_from_networks

        con = sqlite3.connect(DB)
        con.row_factory = sqlite3.Row
        scope = derive_scope_from_networks(con)
        con.close()
        assert scope, "no saved networks to derive a scope from"
    else:
        scope = SCOPE_PRESETS[scope_id]
    t0 = time.perf_counter()
    pool, members, thresholds, initial = load_all(DB, scope=scope)
    t_load = time.perf_counter() - t0
    mask_b, dist_b = analytic_bytes(pool, members, thresholds)
    t0 = time.perf_counter()
    eng = NativeEngine(members, pool, thresholds)
    t_build = time.perf_counter() - t0
    cells = eng.cell_count
    ent = len(eng.entity_list)
    print(f"\n=== {scope_id} ===")
    print(f"  loaded        {len(pool):7d} providers · {ent} entities · {len(members)} members · {cells} cells ({t_load:.1f}s)")
    print(f"  engine build  {t_build:7.1f}s   peak RSS {rss_bytes()/2**30:6.2f} GiB")
    print(f"  analytic      entity_cell_mask {mask_b/2**30:8.1f} GiB · entity_member_dist {dist_b/2**30:6.1f} GiB")
    for r in (2, 5):
        names = eng.entity_list[:r]
        t0 = time.perf_counter()
        for n in names:
            eng.add(n)
        print(f"  add {r}         {(time.perf_counter()-t0)*1000:8.1f} ms  score={eng.score():.2f}%")
    cand = eng.entity_list[r + 1]
    t0 = time.perf_counter()
    for _ in range(50):
        eng.delta_candidate(cand)
    print(f"  candidate     {(time.perf_counter()-t0)/50*1000:8.3f} ms/eval")
    try:
        print(f"  cache         {eng.cache_stats()}")
    except Exception as exc:  # diagnostics are additive, absent on dense builds
        print(f"  cache         unavailable ({exc})")
    del eng


if __name__ == "__main__":
    for s in (sys.argv[1:] or ["se-michigan", "michigan"]):
        run(s)
