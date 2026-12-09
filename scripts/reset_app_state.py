#!/usr/bin/env python3
"""Reset the app's own state tables, leaving the source data untouched.

Clears the working roster and the saved networks (plus their membership /
score / service side tables) so the UI can be tested from an empty slate:
add entities to the roster, create networks, remove them, and so on.

The database is cloned (APFS copy-on-write, instant) before any delete, and the
clone path is printed so the previous state can be restored.

Providers, entities, members, cells, counties, geography and the payer/entity
reference data are never touched.
"""
from __future__ import annotations

import datetime as _dt
import shutil
import sqlite3
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DB = ROOT / "data" / "roster_real.db"

# App-authored state (created through the UI), in FK-safe order.
STATE_TABLES = [
    "network_entity_service",
    "network_scores",
    "network_entities",
    "networks",
    "roster",
]
# UI-chosen scope pin; scope should derive from the networks, not outlive them.
STATE_BUILD_INFO_KEYS = ["app_scope"]


def counts(con: sqlite3.Connection) -> dict[str, int]:
    return {t: con.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
            for t in STATE_TABLES}


def main() -> int:
    stamp = _dt.datetime.now().strftime("%Y%m%d-%H%M%S")
    backup = ROOT / "data" / f"pre-reset-{stamp}.db"
    try:
        # APFS clone when available, plain copy otherwise.
        subprocess.run(["cp", "-c", str(DB), str(backup)], check=True)
        method = "APFS clone"
    except subprocess.CalledProcessError:
        shutil.copy2(DB, backup)
        method = "full copy"
    print(f"backup ({method}): {backup}")

    con = sqlite3.connect(DB)
    try:
        print("before:", counts(con))
        for table in STATE_TABLES:
            con.execute(f"DELETE FROM {table}")
        for key in STATE_BUILD_INFO_KEYS:
            con.execute("DELETE FROM build_info WHERE key = ?", (key,))
        con.commit()
        print("after :", counts(con))
        print("build_info keys:", sorted(r[0] for r in con.execute("SELECT key FROM build_info")))
        n_prov = con.execute("SELECT COUNT(*) FROM providers").fetchone()[0]
        n_ent = con.execute("SELECT COUNT(*) FROM entities").fetchone()[0]
        n_mem = con.execute("SELECT COUNT(*) FROM members").fetchone()[0]
        print(f"source data intact: providers={n_prov} entities={n_ent} members={n_mem}")
    finally:
        con.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
