#!/usr/bin/env python3
"""Tests for network membership and the stored per-network score.

- exactly one radius rule is ever in force (global / county-type)
- entities can be contracted into a network and read back with their in-scope fit
- a network is scored on its own entity set, the score is stored, and editing
  membership marks the stored score stale
"""

from __future__ import annotations

import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "src"))
sys.path.insert(0, str(REPO / "tools"))

from roster_optimizer.web_app import (  # noqa: E402
    _load_payer_roster,
    _network_detail,
    _network_membership_edit,
    _networks_list,
    _radius_in_force,
    _save_network,
    _score_network,
)


def _build(db_path: Path) -> None:
    cmd = [sys.executable, str(REPO / "tools" / "build_database.py"),
           "--output", str(db_path), "--layout", "se_michigan"]
    r = subprocess.run(cmd, capture_output=True, text=True)
    assert r.returncode == 0, f"build failed:\n{r.stdout}\n{r.stderr}"


def _seed_roster(db_path: Path, limit: int = 2) -> list[int]:
    """Pick entities that actually have provider rows and contract them."""
    with sqlite3.connect(str(db_path)) as conn:
        ids = [int(r[0]) for r in conn.execute(
            "SELECT DISTINCT entity_id FROM providers WHERE entity_id IS NOT NULL "
            "ORDER BY entity_id LIMIT ?", (limit,))]
        conn.execute("DELETE FROM roster")
        for eid in ids:
            conn.execute("INSERT INTO roster (entity_id, session, role) VALUES (?, 'default', 'member')",
                         (eid,))
    return ids


def _native_available() -> bool:
    try:
        from roster_optimizer.fast_engine import _load_lib
        _load_lib()
        return True
    except Exception:
        return False


def test_exactly_one_radius_rule_in_force():
    from roster_optimizer.web_app import COUNTY_TYPE_RADII

    g = _radius_in_force({"radius_mode": "global", "radius_mi": 20})
    assert (g["mode"], g["miles"]) == ("global", 20.0)
    assert g["per_type"] == {}

    ct = _radius_in_force({"radius_mode": "county_type",
                           "radii": {"urban": 12, "suburban": 30, "rural": 45}})
    assert ct["mode"] == "county_type" and ct["miles"] is None
    assert ct["per_type"] == {"urban": 12.0, "suburban": 30.0, "rural": 45.0}

    # legacy modes fall back to the county-type defaults
    b = _radius_in_force({"radius_mode": "dataset"})
    assert b["mode"] == "county_type" and b["per_type"] == dict(COUNTY_TYPE_RADII)


def test_membership_roundtrip_and_staleness(tmp_path):
    db = tmp_path / "roster.db"
    _build(db)
    ids = _seed_roster(db, limit=3)
    assert ids, "no provider entities available to contract"
    roster = _load_payer_roster(db)

    nid, err = _save_network(db, {
        "name": "Membership test", "states": ["mi"], "counties": [], "specialties": [],
        "lobs": [], "suite_weight": 1.0, "weights": {"adequacy": 0.7, "distance": 0.3},
        "radius_mode": "global", "radius_mi": 15.0,
    })
    assert err is None and nid > 0

    ok, msg = _network_membership_edit(db, nid, str(ids[0]), add=True)
    assert ok, msg
    # idempotent
    ok2, msg2 = _network_membership_edit(db, nid, str(ids[0]), add=True)
    assert ok2 and "already" in msg2

    d = _network_detail(db, nid, roster)
    assert d["network"]["name"] == "Membership test"
    assert d["radius"]["mode"] == "global" and d["radius"]["miles"] == 15.0
    assert [e["entity_id"] for e in d["entities"]] == [ids[0]]
    assert d["entities"][0]["rows_in_scope"] >= 0
    assert d["scope_counts"]["cells"] > 0 and d["scope_counts"]["members"] > 0
    # candidates exclude what is already in the network
    assert ids[0] not in [c["entity_id"] for c in d["candidates"]]

    lst = _networks_list(db, roster)["networks"]
    row = next(n for n in lst if n["id"] == nid)
    assert row["entity_count"] == 1 and row["score"] is None

    if len(ids) > 1:
        assert _network_membership_edit(db, nid, str(ids[1]), add=True)[0]
        d2 = _network_detail(db, nid, roster)
        assert {e["entity_id"] for e in d2["entities"]} == {ids[0], ids[1]}
        ok3, _ = _network_membership_edit(db, nid, str(ids[1]), add=False)
        assert ok3
        assert [e["entity_id"] for e in _network_detail(db, nid, roster)["entities"]] == [ids[0]]


def test_membership_requires_roster_contract(tmp_path):
    db = tmp_path / "roster.db"
    _build(db)
    ids = _seed_roster(db, limit=1)
    with sqlite3.connect(str(db)) as conn:
        outsider = conn.execute(
            "SELECT id FROM entities WHERE id NOT IN (SELECT entity_id FROM roster) "
            "AND id IN (SELECT DISTINCT entity_id FROM providers) LIMIT 1").fetchone()
    assert outsider, "no uncontracted provider entity available for the gate test"
    nid, err = _save_network(db, {"name": "Gate test", "states": ["mi"], "radius_mode": "global"})
    assert err is None
    ok, msg = _network_membership_edit(db, nid, str(outsider[0]), add=True)
    assert not ok and "roster" in msg
    ok2, msg2 = _network_membership_edit(db, nid, str(ids[0]), add=True)
    assert ok2, msg2


def test_network_scored_on_its_own_entities_and_stored(tmp_path):
    if not _native_available():
        pytest.skip("native engine library not built")
    db = tmp_path / "roster.db"
    _build(db)
    ids = _seed_roster(db, limit=2)
    roster = _load_payer_roster(db)
    nid, err = _save_network(db, {
        "name": "Score test", "states": ["mi"], "counties": [], "specialties": [],
        "lobs": [], "suite_weight": 1.0, "weights": {"adequacy": 0.7, "distance": 0.3},
        "radius_mode": "global", "radius_mi": 15.0,
    })
    assert err is None
    assert _network_membership_edit(db, nid, str(ids[0]), add=True)[0]

    res = _score_network(db, nid)
    assert "error" not in res, res
    assert 0.0 <= res["adequacy"] <= 100.0
    assert 0.0 <= res["access"] <= 100.0
    assert res["entities_requested"] == 1 and res["cells"] > 0

    # stored, and fresh until membership moves again
    d = _network_detail(db, nid, roster)
    assert d["score"] and d["score"]["stale"] is False
    assert d["score"]["adequacy"] == res["adequacy"]

    if len(ids) > 1:
        assert _network_membership_edit(db, nid, str(ids[1]), add=True)[0]
        assert _network_detail(db, nid, roster)["score"]["stale"] is True
        bigger = _score_network(db, nid)
        assert bigger["entities_requested"] == 2
        assert _network_detail(db, nid, roster)["score"]["stale"] is False


def test_network_detail_reports_the_stored_score_in_the_list(tmp_path):
    if not _native_available():
        pytest.skip("native engine library not built")
    db = tmp_path / "roster.db"
    _build(db)
    ids = _seed_roster(db, limit=1)
    first = ids[0]
    roster = _load_payer_roster(db)
    nid, err = _save_network(db, {"name": "List score", "states": ["mi"], "radius_mode": "global"})
    assert err is None
    _network_membership_edit(db, nid, str(first), add=True)
    _score_network(db, nid)
    row = next(n for n in _networks_list(db, roster)["networks"] if n["id"] == nid)
    assert row["score"] and row["score"]["stale"] is False
    assert row["score"]["adequacy"] is not None
