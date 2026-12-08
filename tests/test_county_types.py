"""County-type radii (schema v10): the counties map import and the radius rule.

- tools/import_county_types.py maps QHP county_class codes to county types
  (L,M -> urban; I -> suburban; R,C -> rural — the CMS scale validated against
  ERS RUCC 2023, healthcare-desert scripts/fix_county_types.py) with the members' spelling
- _radius_in_force resolves the two modes: 'global' and 'county_type'
- _save_network stores county-type radii, fills defaults, rejects unknown type
  keys, and clears the radii column when the other mode is stored (D2)
"""
from __future__ import annotations

import json
import sqlite3
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "src"))
sys.path.insert(0, str(REPO / "tools"))

from import_county_types import import_county_types  # noqa: E402

from roster_optimizer.schema import create_schema  # noqa: E402
from roster_optimizer.web_app import (  # noqa: E402
    COUNTY_TYPE_RADII,
    _radius_in_force,
    _save_network,
)


def _fake_qhp(path: Path) -> None:
    conn = sqlite3.connect(path)
    conn.execute("CREATE TABLE population_samples "
                 "(state_fips TEXT, county_name TEXT, county_class TEXT)")
    conn.executemany("INSERT INTO population_samples VALUES (?, ?, ?)", [
        ("AK", "Aleutians East", "C"),     # C -> rural (core/tiny rural)
        ("AK", "Anchorage", "I"),          # I -> suburban (intermediate)
        ("MI", "Wayne", "M"),              # M -> urban (mid-size urban)
        ("MI", "Alger", "R"),              # R -> rural (rural-adjacent)
        ("TX", "Harris", "L"),             # L -> urban (largest metro)
    ])
    conn.commit()
    conn.close()


def _roster_db_with_one_member(path: Path) -> None:
    conn = sqlite3.connect(path)
    create_schema(conn)
    conn.execute("INSERT INTO members (state, county, lat, lon) VALUES ('mi', 'wayne', 0, 0)")
    conn.commit()
    conn.close()


def test_import_maps_classes_to_types(tmp_path):
    qhp, db = tmp_path / "qhp.db", tmp_path / "roster.db"
    _fake_qhp(qhp)
    _roster_db_with_one_member(db)

    out = import_county_types(db, qhp)
    conn = sqlite3.connect(db)
    got = {f"{s}|{c}": t for s, c, t in conn.execute(
        "SELECT state, county, county_type FROM counties")}
    conn.close()
    assert got == {
        "ak|aleutians east": "rural",
        "ak|anchorage": "suburban",
        "mi|wayne": "urban",
        "mi|alger": "rural",
        "tx|harris": "urban",
    }
    assert out["untyped_member_counties"] == 0
    # idempotent: a second run replaces, does not duplicate
    import_county_types(db, qhp)
    conn = sqlite3.connect(db)
    assert conn.execute("SELECT COUNT(*) FROM counties").fetchone()[0] == 5
    conn.close()


def test_radius_in_force_two_modes():
    g = _radius_in_force({"radius_mode": "global", "radius_mi": 20})
    assert g["mode"] == "global" and g["miles"] == 20.0 and g["per_type"] == {}

    ct = _radius_in_force({"radius_mode": "county_type", "radii": {"urban": 12}})
    assert ct["mode"] == "county_type" and ct["miles"] is None
    assert ct["per_type"]["urban"] == 12.0
    assert ct["per_type"]["suburban"] == COUNTY_TYPE_RADII["suburban"]  # default fills the gap

    legacy = _radius_in_force({"radius_mode": "specialty", "radii": {"cardiology": 30}})
    assert legacy["mode"] == "county_type"                  # legacy mode -> defaults
    assert legacy["per_type"] == dict(COUNTY_TYPE_RADII)


def test_save_network_radius_columns(tmp_path):
    db = tmp_path / "roster.db"
    conn = sqlite3.connect(db)
    create_schema(conn)
    conn.commit()
    conn.close()

    nid, err = _save_network(db, {
        "name": "Type radii", "states": ["mi"], "counties": [], "specialties": [],
        "lobs": [], "suite_weight": 1.0, "weights": {"adequacy": 0.7, "distance": 0.3},
        "radius_mode": "county_type",
        "radii": {"urban": 12, "suburban": 25, "rural": 50, "bogus": 99},
    })
    assert err is None
    conn = sqlite3.connect(db)
    mode, mi, radii = conn.execute(
        "SELECT radius_mode, radius_mi, radii FROM networks WHERE id = ?", (nid,)).fetchone()
    conn.close()
    assert mode == "county_type" and mi is None
    assert json.loads(radii) == {"urban": 12.0, "suburban": 25.0, "rural": 50.0}  # 'bogus' rejected

    # global mode: radius_mi in force, the radii column cleared (D2)
    gid, err = _save_network(db, {
        "name": "Global", "states": ["mi"], "radius_mode": "global", "radius_mi": 20,
        "radii": {"urban": 12},
    })
    assert err is None
    conn = sqlite3.connect(db)
    mode, mi, radii = conn.execute(
        "SELECT radius_mode, radius_mi, radii FROM networks WHERE id = ?", (gid,)).fetchone()
    conn.close()
    assert mode == "global" and mi == 20.0 and json.loads(radii) == {}

    # legacy mode input is coerced to the new model
    lid, err = _save_network(db, {"name": "Legacy", "states": ["mi"], "radius_mode": "dataset"})
    assert err is None
    conn = sqlite3.connect(db)
    mode, mi, radii = conn.execute(
        "SELECT radius_mode, radius_mi, radii FROM networks WHERE id = ?", (lid,)).fetchone()
    conn.close()
    assert mode == "global" and mi == 15.0 and json.loads(radii) == {}
