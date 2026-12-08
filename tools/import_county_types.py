#!/usr/bin/env python3
"""Populate the counties table (county -> county_type) of a roster database.

The network editor's county-type radii (schema v10) need one row per member
county. The type map comes from the QHP population sample — the same source the
members table was built from — using the CMS 5-tier class scale validated
against ERS RUCC 2023 (healthcare-desert scripts/fix_county_types.py):
L,M -> urban; I -> suburban; R,C -> rural. Spelling matches
members/cells (lowercase state + county), so the join is exact.

Idempotent: the table contents are replaced on every run.

Usage:
    python tools/import_county_types.py [--db data/roster_real.db]
        [--qhp-db ~/projects/healthcare-desert/data/healthcare.db]
"""

from __future__ import annotations

import argparse
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from roster_optimizer.schema import create_schema  # noqa: E402

DEFAULT_QHP_DB = Path.home() / "projects" / "healthcare-desert" / "data" / "healthcare.db"


def import_county_types(db_path: Path, qhp_db: Path) -> dict:
    """Replace the counties table from the QHP population sample. Returns stats."""
    conn = sqlite3.connect(str(db_path))
    try:
        create_schema(conn)                      # guarantees the v10 counties table
        conn.execute("ATTACH DATABASE ? AS hd", (str(qhp_db),))
        try:
            conn.execute("DELETE FROM counties")
            conn.execute("""
                INSERT INTO counties (state, county, county_type)
                SELECT state, county,
                       CASE WHEN cls IN ('L', 'M') THEN 'urban'
                            WHEN cls = 'I' THEN 'suburban'
                            ELSE 'rural' END
                FROM (SELECT lower(state_fips) AS state, lower(county_name) AS county,
                             MAX(county_class) AS cls
                      FROM hd.population_samples GROUP BY 1, 2)
            """)
            by_type = dict(conn.execute(
                "SELECT county_type, COUNT(*) FROM counties GROUP BY county_type").fetchall())
            member_counties = conn.execute(
                "SELECT COUNT(DISTINCT state || '|' || county) FROM members").fetchone()[0]
            untyped = conn.execute("""
                SELECT COUNT(*) FROM (
                    SELECT DISTINCT m.state, m.county FROM members m
                    LEFT JOIN counties c ON c.state = m.state AND c.county = m.county
                    WHERE c.county_type IS NULL)
            """).fetchone()[0]
            conn.commit()          # end the transaction before DETACH (hd locks)
        finally:
            conn.execute("DETACH DATABASE hd")
        conn.commit()
    finally:
        conn.close()
    return {"by_type": by_type, "member_counties": member_counties,
            "untyped_member_counties": untyped}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        description="Populate the counties table (county -> county_type) from the QHP population sample")
    ap.add_argument("--db", default=str(ROOT / "data" / "roster_real.db"))
    ap.add_argument("--qhp-db", default=str(DEFAULT_QHP_DB))
    args = ap.parse_args(argv)
    qhp = Path(args.qhp_db).expanduser()
    if not qhp.exists():
        print(f"QHP database not found: {qhp}", file=sys.stderr)
        return 1
    out = import_county_types(Path(args.db), qhp)
    total = sum(out["by_type"].values())
    print("counties: " + ", ".join(f"{t} {n}" for t, n in sorted(out["by_type"].items()))
          + f" — {total} rows")
    print(f"member counties: {out['member_counties']} · untyped: {out['untyped_member_counties']}")
    if out["untyped_member_counties"]:
        print("WARNING: member counties missing a type — county-type scoring keeps "
              "their build radii and notes it in the score", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
