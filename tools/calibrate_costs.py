#!/usr/bin/env python3
"""Calibrate the suite cost model (O3 follow-on): sweep contract × extend.

Costs live on the objective scale (0-100 score points), not dollars, so the
only way to choose magnitudes is to watch what they do to real runs. This
builds the se_michigan fixture, pre-contracts one strong Macomb entity for
commercial (so extends can fire), saves two disjoint networks (commercial =
Wayne+Oakland, medicare = Macomb), then runs the suite optimizer across a
grid of (contract_cost, extend = ratio × contract_cost) and prints a
markdown table: how many moves survive, how many are extends, and how much
net objective is given up as costs rise.

Usage:
    python tools/calibrate_costs.py [--db PATH] [--max-moves 20]
        [--contracts 0,0.01,0.1,0.5,1,2] [--ratios 0,0.25,0.5,0.75,1]

The runs are proposals (nothing is written to the roster); the finished
plans are recorded in the proposals table like any other suite run.
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import subprocess
import sys
import tempfile
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "src"))

from roster_optimizer.web_app import _optimize_suite, _save_network  # noqa: E402


def _build(db: Path) -> None:
    r = subprocess.run(
        [sys.executable, str(REPO / "tools" / "build_database.py"),
         "--output", str(db), "--layout", "se_michigan"],
        capture_output=True, text=True)
    assert r.returncode == 0, f"build failed:\n{r.stdout}\n{r.stderr}"


def _fixture(db: Path) -> None:
    """Pre-contract one Macomb entity for commercial; save two networks."""
    _build(db)
    target = "entity_0079_macomb_orthopedic_surgery"
    with sqlite3.connect(str(db)) as conn:
        (eid,) = conn.execute("SELECT id FROM entities WHERE lower(name) = lower(?)",
                              (target,)).fetchone()
        conn.execute("INSERT INTO roster (entity_id, session, role) "
                     "VALUES (?, 'default', 'member')", (eid,))
        conn.execute("UPDATE entities SET lobs = ? WHERE id = ?",
                     (json.dumps(["commercial"]), eid))
    for name, counties, lobs in (("Commercial", ["wayne", "oakland"], ["commercial"]),
                                 ("Medicare", ["macomb"], ["medicare"])):
        nid, err = _save_network(db, {
            "name": name, "states": ["mi"], "counties": counties, "specialties": [],
            "lobs": lobs, "suite_weight": 1.0,
            "weights": {"adequacy": 0.7, "distance": 0.3},
            "radius_mode": "global", "radius_mi": 15.0})
        assert err is None and nid > 0, err


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--db", default=None,
                    help="database to build (default: a temp file)")
    ap.add_argument("--max-moves", type=int, default=20)
    ap.add_argument("--contracts", default="0,0.01,0.1,0.5,1,2")
    ap.add_argument("--ratios", default="0,0.25,0.5,0.75,1")
    args = ap.parse_args()

    if args.db:
        db = Path(args.db)
        if db.exists():
            db.unlink()
    else:
        fd, name = tempfile.mkstemp(suffix=".db", prefix="roster_calibration_")
        import os
        os.close(fd)
        db = Path(name)
        db.unlink()
    _fixture(db)

    contracts = [float(x) for x in args.contracts.split(",") if x.strip()]
    ratios = [float(x) for x in args.ratios.split(",") if x.strip()]
    rows = []
    seen = set()
    for contract in contracts:
        for ratio in ratios:
            extend = ratio * contract
            if (contract, extend) in seen:
                continue
            seen.add((contract, extend))
            res = _optimize_suite(db, {"contract_cost": contract,
                                       "extend_cost": extend,
                                       "max_moves": args.max_moves})
            if "error" in res:
                print(f"ERROR contract={contract} extend={extend}: {res['error']}",
                      file=sys.stderr)
                return 1
            fresh = sum(1 for m in res["moves"] if m["action"] == "contract")
            ext = sum(1 for m in res["moves"] if m["action"] == "extend")
            total_cost = fresh * contract + ext * extend
            net_gain = res["objective_after"] - res["objective_before"]
            rows.append({
                "contract": contract, "extend": extend, "moves": len(res["moves"]),
                "fresh": fresh, "ext": ext,
                "before": res["objective_before"], "after": res["objective_after"],
                "net_gain": net_gain, "gross_gain": net_gain + total_cost,
            })

    print(f"# Cost calibration — se_michigan, commercial (Wayne+Oakland) + "
          f"medicare (Macomb), max_moves={args.max_moves}")
    print()
    print("| contract | extend | moves | fresh | extends | objective before | "
          "objective after | net gain | gross score gain |")
    print("|---:|---:|---:|---:|---:|---:|---:|---:|---:|")
    for r in rows:
        print(f"| {r['contract']:g} | {r['extend']:g} | {r['moves']} | {r['fresh']} | "
              f"{r['ext']} | {r['before']:.2f} | {r['after']:.2f} | "
              f"{r['net_gain']:+.2f} | {r['gross_gain']:+.2f} |")
    print()
    print("Reading: `gross score gain` is the objective gain before costs "
          "(net gain + total cost). As contract cost rises, fewer tail moves "
          "clear the gate (raise --max-moves above the cap to see the plan "
          "shrink); the extend ratio shifts the fresh/extend mix for the "
          "same score gain.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
