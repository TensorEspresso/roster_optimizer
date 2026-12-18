#!/usr/bin/env python3
"""O3.2 gate tests: the greedy roster-first suite optimizer.

- the suite optimizer is a proposal: every engine comes back holding the
  membership it was acquired with
- it never worsens the collective objective
- every move contracts a candidate that was not already on the payer roster
- a contract cost no candidate can clear produces no moves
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

from roster_optimizer.suite import CostModel  # noqa: E402
from roster_optimizer.suite_optimizer import SuiteNetwork, optimize_suite  # noqa: E402
from roster_optimizer.web_app import (  # noqa: E402
    _acquire_network_engine,
    _apply_suite_plan,
    _contracted_map,
    _network_membership_edit,
    _optimize_suite,
    _save_network,
)


def _build(db_path: Path) -> None:
    cmd = [sys.executable, str(REPO / "tools" / "build_database.py"),
           "--output", str(db_path), "--layout", "se_michigan"]
    r = subprocess.run(cmd, capture_output=True, text=True)
    assert r.returncode == 0, f"build failed:\n{r.stdout}\n{r.stderr}"


def _seed_roster(db_path: Path, limit: int = 3) -> list[int]:
    """Contract the first `limit` provider entities on the payer roster."""
    with sqlite3.connect(str(db_path)) as conn:
        ids = [int(r[0]) for r in conn.execute(
            "SELECT DISTINCT entity_id FROM providers WHERE entity_id IS NOT NULL "
            "ORDER BY entity_id LIMIT ?", (limit,))]
        conn.execute("DELETE FROM roster")
        for eid in ids:
            conn.execute("INSERT INTO roster (entity_id, session, role) "
                         "VALUES (?, 'default', 'member')", (eid,))
    return ids


def _native_available() -> bool:
    try:
        from roster_optimizer.fast_engine import _load_lib
        _load_lib()
        return True
    except Exception:
        return False


def _network(db: Path, name: str, lobs=(), suite_weight: float = 1.0) -> int:
    nid, err = _save_network(db, {
        "name": name, "states": ["mi"], "counties": [], "specialties": [],
        "lobs": list(lobs), "suite_weight": suite_weight,
        "weights": {"adequacy": 0.7, "distance": 0.3},
        "radius_mode": "global", "radius_mi": 15.0,
    })
    assert err is None and nid > 0
    return nid


def _context(db: Path, nid: int) -> SuiteNetwork:
    """Acquire the network's engine and wrap it as a SuiteNetwork context."""
    ctx, err = _acquire_network_engine(db, nid)
    assert err is None, err
    net = ctx["net"]
    return SuiteNetwork(
        network_id=nid,
        name=str(net["name"]),
        engine=ctx["engine"],
        pool=ctx["pool"],
        members=ctx["members"],
        thresholds=ctx["thresholds"],
        suite_weight=float(net["suite_weight"]),
        targets={str(x).lower() for x in (net["lobs"] or [])},
        metric_weights=dict(ctx["weights"]),
        access_weight=float(ctx["access_weight"]),
        saved_membership=list(ctx["names"]),
    )


def _contracted(db: Path) -> dict[str, set[str]]:
    """{entity name: LOB set} for the contracted payer roster."""
    with sqlite3.connect(str(db)) as conn:
        rows = conn.execute(
            "SELECT e.name, e.lobs FROM roster r JOIN entities e ON e.id = r.entity_id "
            "WHERE r.session = 'default'").fetchall()
    return {str(n).lower(): {str(x).lower() for x in json.loads(lj or "[]")}
            for n, lj in rows}


def _candidates(db: Path) -> list[tuple[str, set[str]]]:
    """(entity name, LOB set) for every uncontracted provider entity."""
    with sqlite3.connect(str(db)) as conn:
        rows = conn.execute(
            "SELECT DISTINCT e.name, e.lobs FROM entities e "
            "JOIN providers p ON p.entity_id = e.id "
            "WHERE e.id NOT IN (SELECT entity_id FROM roster WHERE session='default')"
        ).fetchall()
    return [(str(n).lower(), {str(x).lower() for x in json.loads(lj or "[]")})
            for n, lj in rows]


def test_suite_optimizer_is_a_proposal(tmp_path):
    if not _native_available():
        pytest.skip("native engine library not built")
    db = tmp_path / "roster.db"
    _build(db)
    ids = _seed_roster(db, limit=3)
    assert len(ids) >= 2
    nid = _network(db, "Suite proposal")
    assert _network_membership_edit(db, nid, str(ids[0]), add=True)[0]

    networks = [_context(db, nid)]
    initial_roster = sorted(networks[0].engine.roster_entities())
    contracted = _contracted(db)
    cands = _candidates(db)

    result = optimize_suite(networks, contracted, cands,
                            CostModel(contract=0.0, extend=0.0))

    # proposal invariant: the engine is back to the membership it was acquired with
    assert sorted(networks[0].engine.roster_entities()) == initial_roster
    # the optimizer does something: it contracts candidates and the collective
    # objective strictly improves
    assert len(result.moves) >= 1
    assert result.objective_after > result.objective_before
    # every move contracts a candidate that was not already contracted
    cand_names = {c[0] for c in cands}
    for m in result.moves:
        assert m.action == "contract"
        assert m.entity in cand_names
        assert m.entity not in contracted
    # the reported contract counts track the moves
    assert result.contracted_after == result.contracted_before + len(result.moves)


def test_contract_cost_gates_moves(tmp_path):
    if not _native_available():
        pytest.skip("native engine library not built")
    db = tmp_path / "roster.db"
    _build(db)
    ids = _seed_roster(db, limit=3)
    nid = _network(db, "Cost gate")
    assert _network_membership_edit(db, nid, str(ids[0]), add=True)[0]

    networks = [_context(db, nid)]
    initial_roster = sorted(networks[0].engine.roster_entities())
    contracted = _contracted(db)
    cands = _candidates(db)
    # a contract cost no candidate can clear: no moves, objective unchanged
    result = optimize_suite(networks, contracted, cands, CostModel(contract=1e9))
    assert result.moves == []
    assert result.objective_after == pytest.approx(result.objective_before)
    # and the engine is still untouched
    assert sorted(networks[0].engine.roster_entities()) == initial_roster


def test_web_suite_optimize_is_a_proposal(tmp_path):
    """The /api/optimize_suite path runs the search but writes nothing."""
    if not _native_available():
        pytest.skip("native engine library not built")
    db = tmp_path / "roster.db"
    _build(db)
    ids = _seed_roster(db, limit=3)
    nid = _network(db, "Web proposal")
    assert _network_membership_edit(db, nid, str(ids[0]), add=True)[0]
    before = _contracted_map(db)

    res = _optimize_suite(db, {"contract_cost": 0.0, "max_moves": 5})
    assert "error" not in res, res.get("error")
    assert len(res["moves"]) >= 1
    assert res["objective_after"] > res["objective_before"]
    # proposal: the payer roster is unchanged by running the search
    assert _contracted_map(db) == before
    # the plan carries what the UI and the apply writer need
    assert res["final_membership"]
    assert all("lobs" in m and "gain" in m for m in res["moves"])


def test_web_apply_suite_plan_writes_contracts_and_membership(tmp_path):
    """The /api/apply_suite_plan path is the sole writer: contracts + membership."""
    if not _native_available():
        pytest.skip("native engine library not built")
    db = tmp_path / "roster.db"
    _build(db)
    ids = _seed_roster(db, limit=3)
    nid = _network(db, "Web apply")
    assert _network_membership_edit(db, nid, str(ids[0]), add=True)[0]
    before = len(_contracted_map(db))

    res = _optimize_suite(db, {"contract_cost": 0.0, "max_moves": 5})
    assert "error" not in res, res.get("error")
    ok, msg, rescores = _apply_suite_plan(db, {
        "moves": res["moves"], "final_membership": res["final_membership"]})
    assert ok, msg
    # contracts landed on the roster
    assert len(_contracted_map(db)) == before + len(res["moves"])
    # membership landed on the network
    with sqlite3.connect(str(db)) as conn:
        n_members = conn.execute(
            "SELECT COUNT(*) FROM network_entities WHERE network_id = ?", (nid,)).fetchone()[0]
    assert n_members == len(res["final_membership"][str(nid)])
    assert rescores  # each network was rescored


def test_suite_recommends_the_specific_lob(tmp_path):
    """Per-LoB move set: on a commercial-only network the plan contracts commercial,
    never an out-of-target LoB such as medicare."""
    if not _native_available():
        pytest.skip("native engine library not built")
    db = tmp_path / "roster.db"
    _build(db)
    _seed_roster(db, limit=3)
    # tag a block of uncontracted entities with commercial + medicare
    with sqlite3.connect(str(db)) as conn:
        rows = conn.execute("SELECT id FROM entities ORDER BY id LIMIT 40 OFFSET 5").fetchall()
        for (eid,) in rows:
            conn.execute("UPDATE entities SET lobs = ? WHERE id = ?",
                         (json.dumps(["commercial", "medicare"]), eid))
    _network(db, "Commercial only", lobs=["commercial"])

    res = _optimize_suite(db, {"contract_cost": 0.0, "max_moves": 6})
    assert "error" not in res, res.get("error")
    assert res["moves"], "expected at least one contract on a commercial network"
    for m in res["moves"]:
        # a targeted commercial network never contracts medicare; untagged "any" ok
        assert m["lob"] in ("", "commercial"), m
    # at least one move names a concrete LoB (the tagged entities drive the plan)
    assert any(m["lob"] == "commercial" for m in res["moves"])
