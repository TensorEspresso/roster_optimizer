#!/usr/bin/env python3
"""O2 gate tests: the network-scoped membership search.

- the candidate set is (payer roster ∩ network target LOBs)
- running a plan is a proposal: no table or stored score changes until apply
- the search never worsens the network's weighted score
- apply writes exactly the plan's final membership and the rescore is exact
- apply keeps the roster-master gate (no un-contracted entity, ever)
"""

from __future__ import annotations

import json
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "src"))
sys.path.insert(0, str(REPO / "tools"))

from roster_optimizer.web_app import (  # noqa: E402
    _apply_network_plan,
    _load_payer_roster,
    _network_detail,
    _network_membership_edit,
    _optimize_network,
    _save_network,
    _score_network,
)


def _build(db_path: Path) -> None:
    cmd = [sys.executable, str(REPO / "tools" / "build_database.py"),
           "--output", str(db_path), "--layout", "se_michigan"]
    r = subprocess.run(cmd, capture_output=True, text=True)
    assert r.returncode == 0, f"build failed:\n{r.stdout}\n{r.stderr}"


def _seed_roster(db_path: Path, limit: int = 4) -> list[int]:
    """Pick entities that actually have provider rows and contract them."""
    with sqlite3.connect(str(db_path)) as conn:
        ids = [int(r[0]) for r in conn.execute(
            "SELECT DISTINCT entity_id FROM providers WHERE entity_id IS NOT NULL "
            "ORDER BY entity_id LIMIT ?", (limit,))]
        conn.execute("DELETE FROM roster")
        for eid in ids:
            conn.execute("INSERT INTO roster (entity_id, session, role) "
                         "VALUES (?, 'default', 'member')", (eid,))
    return ids


def _names(db_path: Path, ids: list[int]) -> list[str]:
    with sqlite3.connect(str(db_path)) as conn:
        return [str(r[0]) for r in conn.execute(
            f"SELECT name FROM entities WHERE id IN ({','.join('?' * len(ids))})", ids)]


def _native_available() -> bool:
    try:
        from roster_optimizer.fast_engine import _load_lib
        _load_lib()
        return True
    except Exception:
        return False


def _fixture(tmp_path, member_count: int = 1, lobs=()):
    """DB + roster + scored network with `member_count` members."""
    db = tmp_path / "roster.db"
    _build(db)
    ids = _seed_roster(db, limit=4)
    assert len(ids) >= 3, "need >= 3 provider entities for the search"
    nid, err = _save_network(db, {
        "name": "O2 test", "states": ["mi"], "counties": [], "specialties": [],
        "lobs": list(lobs), "suite_weight": 1.0,
        "weights": {"adequacy": 0.7, "distance": 0.3},
        "radius_mode": "global", "radius_mi": 15.0,
    })
    assert err is None and nid > 0
    for eid in ids[:member_count]:
        assert _network_membership_edit(db, nid, str(eid), add=True)[0]
    rescore = _score_network(db, nid)
    assert "error" not in rescore, rescore
    return db, nid, ids


def test_optimize_is_a_proposal(tmp_path):
    if not _native_available():
        pytest.skip("native engine library not built")
    db, nid, ids = _fixture(tmp_path)
    before = _score_network(db, nid)["weighted"]

    plan = _optimize_network(db, nid)
    assert "error" not in plan, plan

    # nothing moved: membership and the stored score are untouched
    detail = _network_detail(db, nid, _load_payer_roster(db))
    assert {e["entity_id"] for e in detail["entities"]} == set(ids[:1])
    assert detail["score"] and detail["score"]["weighted"] == before
    assert plan["score_before"] == before
    # the plan's final membership and eligible set are subsets of the roster
    roster_names = {str(n).lower() for n in _names(db, ids)}
    assert set(plan["final"]) <= roster_names
    assert set(plan["eligible"]) <= roster_names
    # every move references an eligible (or starting) entity
    allowed = set(plan["eligible"]) | set(plan["start"])
    for m in plan["moves"]:
        key = "entity" if m["action"] == "add" else "in"
        assert m[key] in allowed, m


def test_eligible_is_roster_intersect_target_lobs(tmp_path):
    if not _native_available():
        pytest.skip("native engine library not built")
    db, nid, ids = _fixture(tmp_path)
    # tag LOBs: first entity commercial, the rest medicare-only
    with sqlite3.connect(str(db)) as conn:
        conn.execute("UPDATE entities SET lobs = ? WHERE id = ?",
                     (json.dumps(["commercial"]), ids[0]))
        for eid in ids[1:]:
            conn.execute("UPDATE entities SET lobs = ? WHERE id = ?",
                         (json.dumps(["medicare"]), eid))
        conn.commit()

    # ungated network: every roster entity is eligible
    plan = _optimize_network(db, nid)
    assert set(plan["eligible"]) == {str(n).lower() for n in _names(db, ids)}

    # gated network: only the commercial entity is eligible
    nid2, err = _save_network(db, {
        "name": "O2 gated", "states": ["mi"], "counties": [], "specialties": [],
        "lobs": ["commercial"], "suite_weight": 1.0,
        "weights": {"adequacy": 0.7, "distance": 0.3},
        "radius_mode": "global", "radius_mi": 15.0,
    })
    assert err is None
    plan2 = _optimize_network(db, nid2)
    assert plan2["eligible"] == [str(_names(db, [ids[0]])[0]).lower()]


def test_search_never_worsens_and_apply_is_exact(tmp_path):
    if not _native_available():
        pytest.skip("native engine library not built")
    db, nid, ids = _fixture(tmp_path, member_count=1)
    plan = _optimize_network(db, nid, enable_swaps=True)
    assert plan["score_after"] >= plan["score_before"]

    ok, msg, rescore = _apply_network_plan(db, nid, plan["final"])
    assert ok, msg
    assert rescore is not None
    assert "error" not in rescore, rescore
    # exactness: the stored score after apply equals the plan's promised score
    assert rescore["weighted"] == plan["score_after"]
    # membership on disk == the plan's final
    detail = _network_detail(db, nid, _load_payer_roster(db))
    assert {str(e["name"]).lower() for e in detail["entities"]} == set(plan["final"])
    assert detail["score"] and detail["score"]["stale"] is False


def test_apply_requires_roster_contract(tmp_path):
    if not _native_available():
        pytest.skip("native engine library not built")
    db, nid, ids = _fixture(tmp_path)
    with sqlite3.connect(str(db)) as conn:
        outsider = conn.execute(
            "SELECT name FROM entities WHERE id NOT IN (SELECT entity_id FROM roster) "
            "AND id IN (SELECT DISTINCT entity_id FROM providers) LIMIT 1").fetchone()
    assert outsider, "no uncontracted provider entity for the gate test"
    ok, msg, rescore = _apply_network_plan(db, nid, [outsider[0]])
    assert not ok and "roster" in msg
    assert rescore is None
    ok2, msg2, _ = _apply_network_plan(db, nid, ["no such entity anywhere"])
    assert not ok2 and "unknown entity" in msg2


def test_plan_is_deterministic(tmp_path):
    if not _native_available():
        pytest.skip("native engine library not built")
    db, nid, ids = _fixture(tmp_path)
    p1 = _optimize_network(db, nid, enable_swaps=True)
    p2 = _optimize_network(db, nid, enable_swaps=True)
    assert p1["final"] == p2["final"]
    assert p1["moves"] == p2["moves"]
    assert p1["score_after"] == p2["score_after"]
