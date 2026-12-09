#!/usr/bin/env python3
"""Build the SQLite database from the seeded synthetic dataset.

Idempotent, rebuild-safe: the target database is dropped and recreated on
every run. The dataset is generated in memory (tools/synthetic_data.py) —
no CSVs, no JSON inputs. SQLite is the only data store.

Two layouts:
  - se_michigan (default: 150 entities / 1000 members, 3 counties) — fast demo
  - national    (default: 14000 entities / 80000 members, 12 states / 222 counties)

Usage:
    python tools/build_database.py [--layout national] [--output data/roster.db]
        [--seed 42] [--entities N] [--members M] [--roster "entity_a,entity_b"]
        [--weights '{"efficiency": 0.3}']
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sqlite3
import sys
from datetime import datetime, timezone
from pathlib import Path

import pandas as pd

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "src"))
sys.path.insert(0, str(REPO / "tools"))

from synthetic_data import generate  # noqa: E402

from roster_optimizer.schema import (  # noqa: E402
    SCHEMA_VERSION,
    create_schema,
    drop_schema,
)


def _fingerprint(data: dict) -> str:
    """SHA-256 over the canonical content of the generated dataset."""
    pool = data["pool"]
    members = data["members"]
    payload = {
        "pool": [
            [
                int(r.id), r.entity, r.specialty, r.state, r.county,
                float(r.lat), float(r.lon),
                None if pd.isna(r.effectiveness) else float(r.effectiveness),
                None if pd.isna(r.efficiency) else float(r.efficiency),
            ]
            for r in pool.itertuples(index=False)
        ],
        "members": [
            [int(r.id), r.state, r.county, float(r.lat), float(r.lon)]
            for r in members.itertuples(index=False)
        ],
        "thresholds": data["thresholds"],
        "weights": data["weights"],
    }
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode()).hexdigest()


def _parse_weights(raw: str | None, seed_weights: dict) -> dict:
    if raw is None:
        return dict(seed_weights)
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError as e:
        raise SystemExit(f"Weights must be a JSON object, got: {e}") from e
    if not isinstance(parsed, dict):
        raise SystemExit(f"Weights must be a JSON object, got {type(parsed).__name__}")
    for key, val in parsed.items():
        if not isinstance(key, str) or not isinstance(val, (int, float)) or isinstance(val, bool):
            raise SystemExit(f"Invalid weight: {key!r}: {val!r} (must be a string key with a numeric value)")
    return {k: float(v) for k, v in parsed.items()}


def _parse_lobs(raw: str) -> dict:
    """Parse 'entity_a:commercial,entity_b:commercial|medicare' -> {name: [lob, ...]}."""
    out: dict = {}
    for part in raw.split(","):
        part = part.strip()
        if not part:
            continue
        name, sep, lob_list = part.partition(":")
        name = name.strip().lower()
        if not sep or not name:
            raise SystemExit(f"Invalid --lobs entry (expected 'entity_name:lob,lob'): {part!r}")
        lobs = [lob.strip().lower() for lob in lob_list.split("|") if lob.strip()]
        if not lobs:
            raise SystemExit(f"Empty LOB list for entity {name!r}")
        out[name] = lobs
    return out


def build(args) -> None:
    data = generate(seed=args.seed, n_entities=args.entities, n_members=args.members,
                    layout=args.layout)
    pool = data["pool"]
    members = data["members"]
    thresholds = data["thresholds"]
    weights = _parse_weights(args.weights, data["weights"])

    roster_entities: set | None = None
    if args.roster is not None:
        roster_entities = set(
            part.strip().lower() for part in args.roster.split(",") if part.strip()
        )

    entity_lobs: dict = {}
    if args.lobs is not None:
        entity_lobs = _parse_lobs(args.lobs)

    # --- entities: dedup by name, stable ids (sorted order) ---
    entity_names = sorted(set(pool["entity"].unique()))
    entity_id = {name: idx for idx, name in enumerate(entity_names, start=1)}

    # --- cells: one row per (state, county, specialty) ---
    cells = [
        (state, county, specialty, radius)
        for state, counties in thresholds.items()
        for county, specialties in counties.items()
        for specialty, radius in specialties.items()
    ]

    # --- roster: entities to seed (live state) ---
    if roster_entities is None:
        roster_entity_ids: list[int] = []
    else:
        roster_entity_ids = [entity_id[name] for name in roster_entities if name in entity_id]
        unknown = roster_entities - set(entity_id)
        if unknown:
            print(f"  WARNING: roster contains {len(unknown)} unknown entities (not in pool): {sorted(unknown)[:5]}")

    fingerprint = _fingerprint({"pool": pool, "members": members, "thresholds": thresholds, "weights": weights})

    out_path = Path(args.output)
    if out_path.exists():
        out_path.unlink()

    conn = sqlite3.connect(str(out_path))
    try:
        drop_schema(conn)
        create_schema(conn)

        conn.executemany("INSERT INTO entities (id, name, lobs) VALUES (?, ?, ?)", [
            (entity_id[name], name, json.dumps(entity_lobs.get(name, []))) for name in entity_names
        ])

        conn.executemany(
            "INSERT OR REPLACE INTO providers (id, entity_id, specialty, state, county, lat, lon, effectiveness, efficiency) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            [
                (
                    int(row["id"]),
                    entity_id[row["entity"]],
                    row["specialty"],
                    None if pd.isna(row.get("state")) else row["state"],
                    None if pd.isna(row.get("county")) else row["county"],
                    float(row["lat"]),
                    float(row["lon"]),
                    None if pd.isna(row.get("effectiveness")) else float(row["effectiveness"]),
                    None if pd.isna(row.get("efficiency")) else float(row["efficiency"]),
                )
                for _, row in pool.iterrows()
            ],
        )

        conn.executemany(
            "INSERT OR REPLACE INTO members (id, state, county, lat, lon) VALUES (?, ?, ?, ?, ?)",
            [
                (int(row["id"]), row["state"], row["county"], float(row["lat"]), float(row["lon"]))
                for _, row in members.iterrows()
            ],
        )

        conn.executemany("INSERT OR REPLACE INTO cells (state, county, specialty, radius_mi) VALUES (?, ?, ?, ?)", cells)

        conn.executemany("INSERT OR REPLACE INTO weights (metric, value) VALUES (?, ?)", [
            (metric, float(value)) for metric, value in weights.items()
        ])

        conn.executemany(
            "INSERT OR REPLACE INTO roster (entity_id, session, role) VALUES (?, 'default', 'member')",
            [(eid,) for eid in roster_entity_ids],
        )

        info = {
            "schema_version": str(SCHEMA_VERSION),
            "fingerprint": fingerprint,
            "built_at": datetime.now(timezone.utc).isoformat(),
            "seed": str(args.seed),
            "providers": str(len(pool)),
            "members": str(len(members)),
            "entities": str(len(entity_names)),
            "cells": str(len(cells)),
            "roster_entities": str(len(roster_entity_ids)),
        }
        conn.executemany("INSERT OR REPLACE INTO build_info (key, value) VALUES (?, ?)", list(info.items()))

        conn.commit()
    finally:
        conn.close()

    print(f"Wrote {out_path}")
    print(f"  Pool: {len(pool)} providers, {len(entity_names)} entities, "
          f"{pool['specialty'].nunique()} specialties, {pool['county'].nunique() if 'county' in pool.columns else 0} counties")
    print(f"  Members: {len(members)} across {members['county'].nunique()} counties")
    print(f"  Layout: {args.layout}")
    print(f"  Cells: {len(cells)} across {len(thresholds)} states")
    print(f"  Weights: {len(weights)} ({', '.join(weights)})")
    print(f"  Roster: {len(roster_entity_ids)} entities (default session)")
    lobbed = {n: lobs for n, lobs in entity_lobs.items() if n in entity_id}
    print(f"  Tagged LOBs: {len(lobbed)} entities ({', '.join(sorted(lobbed))})")
    print(f"  Fingerprint: {fingerprint[:16]}...")


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Build the SQLite database from the seeded synthetic dataset "
                    "(in-memory — no CSVs, no JSON inputs)"
    )
    parser.add_argument("--output", type=Path, default=Path("data/roster.db"),
                        help="Output SQLite path (default: data/roster.db)")
    parser.add_argument("--layout", type=str, default="national", choices=["se_michigan", "national"],
                        help="Dataset layout (default: national)")
    parser.add_argument("--seed", type=int, default=42, help="Random seed (default: 42)")
    parser.add_argument("--entities", type=int, default=None,
                        help="Entities to generate (default: 150 for se_michigan, 14000 for national)")
    parser.add_argument("--members", type=int, default=None,
                        help="Members to generate (default: 1000 for se_michigan, 80000 for national)")
    parser.add_argument("--roster", type=str, default=None,
                        help='Comma-separated entity names to seed the roster table (default: empty)')
    parser.add_argument("--lobs", type=str, default=None,
                        help="Entity LOB tags, e.g. 'entity_a:commercial,entity_b:commercial|medicare' "
                             "(default: no tags)")
    parser.add_argument("--weights", type=str, default=None,
                        help='JSON object of metric weights, e.g. \'{"efficiency": 0.3}\' (default: dataset defaults)')
    args = parser.parse_args()
    if args.entities is None:
        args.entities = 150 if args.layout == "se_michigan" else 14000
    if args.members is None:
        args.members = 1000 if args.layout == "se_michigan" else 80000

    build(args)


if __name__ == "__main__":
    main()
