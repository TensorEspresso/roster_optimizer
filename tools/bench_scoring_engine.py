#!/usr/bin/env python3
"""Performance bench for the native scoring engine, per saved network.

Replicates the _score_network pipeline exactly (scope, specialty filter, one
radius rule per mode, lowercased entity names, objective weights) but times
each phase instead of storing results: load, engine build, roster add, score,
distance, weighted, candidate deltas, add/remove cycle, warm re-score. Also
compares the recomputed scores against the stored network_scores rows
(read-only) so a perf run doubles as a correctness check.

Usage: .venv/bin/python tools/bench_scoring_engine.py [--db PATH] [--deltas N]
                                                    [--networks 27,28,...]
"""
from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

from roster_optimizer.database import load_members, load_pool, load_thresholds  # noqa: E402


def _reach_pool() -> bool:
    """Mirror of web_app._reach_pool_enabled so the bench honors the S5 flag."""
    return os.environ.get("RO_PROVIDERS_BY_REACH", "").strip().lower() in ("1", "true", "yes", "on")
from roster_optimizer.fast_engine import NativeEngine  # noqa: E402


def load_network(conn, network_id: int) -> dict | None:
    row = conn.execute(
        "SELECT name, state, counties, specialties, lobs, weights, radius_mode, "
        "radius_mi, radii FROM networks WHERE id = ?", (network_id,)).fetchone()
    if not row:
        return None
    return {"name": row[0], "state": row[1], "counties": json.loads(row[2]),
            "specialties": json.loads(row[3]), "weights": json.loads(row[5]),
            "radius_mode": row[6], "radius_mi": row[7], "radii": json.loads(row[8])}


def radius_in_force(net: dict) -> dict:
    if net["radius_mode"] == "global":
        miles = float(net["radius_mi"])
        return {"mode": "global", "miles": miles,
                "text": f"{miles:g} mi — every cell"}
    per_type = {str(k): float(v) for k, v in (net["radii"] or {}).items()}
    return {"mode": "county_type", "per_type": per_type,
            "text": " · ".join(f"{k} {v:g} mi" for k, v in sorted(per_type.items()))}


def bench(db_path: Path, network_id: int, deltas: int) -> dict:
    conn = sqlite3.connect(str(db_path))
    try:
        net = load_network(conn, network_id)
        mine = conn.execute(
            "SELECT ne.entity_id, e.name FROM network_entities ne "
            "LEFT JOIN entities e ON e.id = ne.entity_id WHERE ne.network_id = ?",
            (network_id,)).fetchall()
        typed: dict[tuple[str, str], str] = {}
        try:
            for st, co, t in conn.execute("SELECT state, county, county_type FROM counties"):
                typed[(str(st).lower(), str(co).lower())] = str(t).lower()
        except sqlite3.OperationalError:
            typed = {}
        stored = conn.execute(
            "SELECT adequacy, access, weighted, provider_rows, members, cells "
            "FROM network_scores WHERE network_id = ?", (network_id,)).fetchone()
    finally:
        conn.close()
    if not net:
        return {"error": f"no network {network_id}"}

    scope: dict = {"states": {net["state"].lower()}}
    if net["counties"]:
        scope["counties"] = {c.lower() for c in net["counties"]}
    radius = radius_in_force(net)
    names = [str(r[1]).lower() for r in mine if r[1]]
    net_weights = dict(net["weights"] or {})
    weights = {k: float(v) for k, v in net_weights.items()
               if k not in ("distance", "access", "columns")}
    access_weight = float(net_weights.get("access") or net_weights.get("distance") or 0.0)

    t = {}
    t0 = time.perf_counter()
    conn = sqlite3.connect(str(db_path))
    try:
        pool = load_pool(conn, scope, providers_by_reach=_reach_pool())
        members = load_members(conn, scope)
        thresholds = load_thresholds(conn, scope)
    finally:
        conn.close()
    t["load"] = time.perf_counter() - t0

    specs = [str(s) for s in net["specialties"]]
    if specs:
        pool = pool[pool["specialty"].isin(specs)].reset_index(drop=True)
        thresholds = {st: {co: {sp: r for sp, r in inner.items() if sp in specs}
                           for co, inner in cos.items() if any(sp in specs for sp in inner)}
                      for st, cos in thresholds.items()}
        thresholds = {st: cos for st, cos in thresholds.items() if cos}
    untyped = 0
    if radius["mode"] == "global":
        for cos in thresholds.values():
            for inner in cos.values():
                for sp in list(inner):
                    inner[sp] = radius["miles"]
    else:
        for st, cos in thresholds.items():
            for co, inner in cos.items():
                ctype = typed.get((st, co))
                if ctype is None:
                    untyped += len(inner)
                    continue
                for sp in list(inner):
                    inner[sp] = radius["per_type"][ctype]

    t0 = time.perf_counter()
    pool["entity"] = pool["entity"].astype(str).str.lower()
    engine = NativeEngine(members, pool, thresholds)
    t["build"] = time.perf_counter() - t0

    t0 = time.perf_counter()
    engine.set_objective(weights, access_weight)
    added = sum(1 for nm in names if engine.add(nm))
    t["add_roster"] = time.perf_counter() - t0

    t0 = time.perf_counter()
    adequacy = engine.score()
    t["score"] = time.perf_counter() - t0
    t0 = time.perf_counter()
    access = engine.distance_score()
    t["distance"] = time.perf_counter() - t0
    t0 = time.perf_counter()
    weighted = engine.weighted_score()
    t["weighted"] = time.perf_counter() - t0

    roster_names = {nm for nm in names if engine.is_in_roster(nm)}
    cands = [e for e in engine.entity_list if e not in roster_names][:deltas]
    t0 = time.perf_counter()
    for c in cands:
        engine.delta_candidate(c)
    t["deltas"] = time.perf_counter() - t0
    per_delta = t["deltas"] / max(1, len(cands))

    t0 = time.perf_counter()
    if cands:
        engine.add(cands[0])
    t["add_one"] = time.perf_counter() - t0
    t0 = time.perf_counter()
    if cands:
        engine.remove(cands[0])
    t["remove_one"] = time.perf_counter() - t0
    t0 = time.perf_counter()
    warm_score = engine.score()
    t["warm_score"] = time.perf_counter() - t0

    stats = engine.cache_stats()
    n_cells = sum(len(inner) for cos in thresholds.values() for inner in cos.values())
    out = {
        "network_id": network_id, "name": net["name"],
        "entities": added, "provider_rows": int(len(pool)), "members": int(len(members)),
        "cells": n_cells,
        "adequacy": round(adequacy, 2), "access": round(access, 2),
        "weighted": round(weighted, 2),
        "stored": ([round(float(stored[0]), 2), round(float(stored[1]), 2),
                    round(float(stored[2]), 2)] if stored else None),
        "match": (stored is not None
                  and abs(round(adequacy, 2) - round(float(stored[0]), 2)) < 0.011
                  and abs(round(access, 2) - round(float(stored[1]), 2)) < 0.011
                  and abs(round(weighted, 2) - round(float(stored[2]), 2)) < 0.011),
        "timings_s": {k: round(v, 3) for k, v in t.items()},
        "ms_per_delta": round(per_delta * 1000, 3),
        "mask_cache_bytes": stats["mask_bytes"], "mask_entries": stats["mask_entries"],
        "mask_hits": stats["mask_hits"], "mask_misses": stats["mask_misses"],
        "reach_prunes": stats["reach_prunes"],
        "untyped_cells": untyped,
    }
    return out


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", default=str(ROOT / "data" / "roster_real.db"))
    ap.add_argument("--deltas", type=int, default=100)
    ap.add_argument("--networks", default="")
    args = ap.parse_args()
    db = Path(args.db)
    if not db.exists():
        print(f"no database at {db}")
        return 1
    ids = ([int(x) for x in args.networks.split(",") if x.strip()]
           or [r[0] for r in sqlite3.connect(str(db)).execute(
               "SELECT id FROM networks ORDER BY id")])
    for nid in ids:
        r = bench(db, nid, args.deltas)
        if "error" in r:
            print(f"network {nid}: {r['error']}")
            continue
        ti = r["timings_s"]
        print(f"── network {r['network_id']} · {r['name']} ──")
        print(f"  entities {r['entities']} · providers {r['provider_rows']} · "
              f"members {r['members']} · cells {r['cells']} · untyped {r['untyped_cells']}")
        print(f"  adequacy {r['adequacy']:7.2f} · access {r['access']:7.2f} · "
              f"weighted {r['weighted']:7.2f} · stored {r['stored']} · match {r['match']}")
        print(f"  load {ti['load']:6.2f}s · build {ti['build']:6.2f}s · add_roster {ti['add_roster']:6.2f}s · "
              f"score {ti['score']:6.3f}s · distance {ti['distance']:6.3f}s · weighted {ti['weighted']:6.3f}s")
        print(f"  deltas {ti['deltas']:6.2f}s ({r['ms_per_delta']} ms/cand) · "
              f"add_one {ti['add_one']:6.3f}s · remove_one {ti['remove_one']:6.3f}s · "
              f"warm_score {ti['warm_score']:6.3f}s")
        print(f"  masks {r['mask_entries']} entries / {r['mask_cache_bytes']} bytes · "
              f"hits {r['mask_hits']} · misses {r['mask_misses']} · reach_prunes {r['reach_prunes']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())