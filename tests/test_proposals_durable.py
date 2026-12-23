#!/usr/bin/env python3
"""Durable proposals (v11) gate tests: finished optimization plans survive
a restart, re-attach on page load, and refuse to apply once stale.

- a per-network search records a durable proposal; the latest-proposal
  read returns it with the same moves/final, fresh, with no in-memory
  state involved
- editing the contracted roster makes the stored proposal stale and
  apply-by-proposal-id refuses it instead of writing against new inputs
- apply-by-proposal-id uses the stored final membership (never the
  caller's copy) and marks the row applied, so it no longer re-attaches
- a suite run's finished plan is readable from the database after the
  in-memory registry is cleared (a simulated restart), and a
  continuation can be grown from the durable parent
- apply-by-proposal-id for a suite plan applies the stored payload and
  marks it applied
"""

from __future__ import annotations

import sqlite3
import subprocess
import sys
import time
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "src"))
sys.path.insert(0, str(REPO / "tools"))

from roster_optimizer import web_app  # noqa: E402
from roster_optimizer.web_app import (  # noqa: E402
    _apply_network_plan,
    _apply_suite_plan,
    _contracted_map,
    _latest_network_proposal,
    _latest_proposal,
    _load_proposal,
    _network_membership_edit,
    _optimize_network,
    _optimize_suite,
    _save_network,
    _score_network,
    _suite_latest,
    _suite_progress,
    _suite_start_run,
)


def _build(db_path: Path) -> None:
    cmd = [sys.executable, str(REPO / "tools" / "build_database.py"),
           "--output", str(db_path), "--layout", "se_michigan"]
    r = subprocess.run(cmd, capture_output=True, text=True)
    assert r.returncode == 0, f"build failed:\n{r.stdout}\n{r.stderr}"


def _seed_roster(db_path: Path, limit: int = 4) -> list[int]:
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


def _contract_outsider(db: Path) -> int:
    """Contract one provider entity that is not on the roster yet."""
    with sqlite3.connect(str(db)) as conn:
        eid = conn.execute(
            "SELECT DISTINCT entity_id FROM providers WHERE entity_id IS NOT NULL "
            "AND entity_id NOT IN (SELECT entity_id FROM roster) LIMIT 1").fetchone()[0]
        conn.execute("INSERT INTO roster (entity_id, session, role) "
                     "VALUES (?, 'default', 'member')", (int(eid),))
        conn.commit()
    return int(eid)


def _wait_run(run_id: str, timeout: float = 120) -> dict:
    deadline = time.time() + timeout
    while time.time() < deadline:
        rec = _suite_progress(run_id)
        assert rec is not None
        if rec["finished"]:
            return rec
        time.sleep(0.05)
    raise AssertionError(f"run {run_id} did not finish in {timeout}s")


def test_network_proposal_is_durable_and_fresh(tmp_path):
    if not _native_available():
        pytest.skip("native engine library not built")
    db = tmp_path / "roster.db"
    _build(db)
    ids = _seed_roster(db, limit=4)
    nid = _network(db, "Durable net")
    assert _network_membership_edit(db, nid, str(ids[0]), add=True)[0]
    assert _score_network(db, nid)

    plan = _optimize_network(db, nid)
    assert "error" not in plan and plan["proposal_id"], plan

    # The durable read needs no in-memory state: same plan, fresh.
    latest = _latest_network_proposal(db, nid)
    assert latest and latest["proposal_id"] == plan["proposal_id"]
    assert latest["final"] == plan["final"] and latest["moves"] == plan["moves"]
    assert latest["stale"] is False
    # The stored row itself is a proposed network proposal for this network.
    row = _load_proposal(db, plan["proposal_id"])
    assert row["kind"] == "network" and row["network_id"] == nid
    assert row["status"] == "proposed"


def test_network_proposal_goes_stale_after_roster_change(tmp_path):
    if not _native_available():
        pytest.skip("native engine library not built")
    db = tmp_path / "roster.db"
    _build(db)
    ids = _seed_roster(db, limit=4)
    nid = _network(db, "Stale net")
    assert _network_membership_edit(db, nid, str(ids[0]), add=True)[0]
    assert _score_network(db, nid)

    plan = _optimize_network(db, nid)
    assert plan["proposal_id"]

    # Contracting a new entity changes the inputs the plan was searched on.
    _contract_outsider(db)
    assert _latest_network_proposal(db, nid)["stale"] is True
    # Apply-by-proposal-id refuses the stale plan and writes nothing.
    ok, msg, rescore = _apply_network_plan(db, nid, plan["final"],
                                           proposal_id=plan["proposal_id"])
    assert not ok and "inputs changed" in msg and rescore is None
    with sqlite3.connect(str(db)) as conn:
        assert conn.execute("SELECT COUNT(*) FROM network_entities "
                            "WHERE network_id = ?", (nid,)).fetchone()[0] == 1


def test_network_apply_by_proposal_id_uses_stored_final(tmp_path):
    if not _native_available():
        pytest.skip("native engine library not built")
    db = tmp_path / "roster.db"
    _build(db)
    ids = _seed_roster(db, limit=4)
    nid = _network(db, "Apply net")
    assert _network_membership_edit(db, nid, str(ids[0]), add=True)[0]
    assert _score_network(db, nid)

    plan = _optimize_network(db, nid)
    assert plan["proposal_id"]
    # A caller-supplied final of [] must not win: the stored final applies.
    ok, msg, rescore = _apply_network_plan(db, nid, [],
                                           proposal_id=plan["proposal_id"])
    assert ok, msg
    assert rescore is not None and "error" not in rescore
    with sqlite3.connect(str(db)) as conn:
        applied = {str(r[0]).lower() for r in conn.execute(
            "SELECT e.name FROM network_entities ne JOIN entities e "
            "ON e.id = ne.entity_id WHERE ne.network_id = ?", (nid,))}
    assert applied == {str(x).lower() for x in plan["final"]}
    # Marked applied: no longer re-attaches, and a second apply is refused.
    assert _latest_network_proposal(db, nid) is None
    assert _load_proposal(db, plan["proposal_id"])["status"] == "applied"
    ok2, msg2, _ = _apply_network_plan(db, nid, plan["final"],
                                       proposal_id=plan["proposal_id"])
    assert not ok2 and "already applied" in msg2


def test_suite_proposal_survives_registry_clear(tmp_path):
    if not _native_available():
        pytest.skip("native engine library not built")
    db = tmp_path / "roster.db"
    _build(db)
    ids = _seed_roster(db, limit=3)
    nid = _network(db, "Restart net")
    assert _network_membership_edit(db, nid, str(ids[0]), add=True)[0]
    with web_app._suite_runs_lock:
        web_app._suite_runs.clear()

    run_id, err = _suite_start_run(db, {"contract_cost": 0.0, "max_moves": 5})
    assert err is None and run_id
    rec = _wait_run(run_id)
    assert rec["finished"] and rec["error"] is None and rec["result"]["moves"]
    assert rec["result"].get("proposal_id")

    # Simulate a server restart: the registry is gone, the DB is not.
    with web_app._suite_runs_lock:
        web_app._suite_runs.clear()
    latest = _suite_latest(db)
    assert latest and latest["finished"] and latest["run_id"] == run_id
    assert latest["result"]["moves"] == rec["result"]["moves"]
    assert latest["result"]["proposal_id"] == rec["result"]["proposal_id"]
    assert latest["stale"] is False


def test_suite_continuation_from_durable_parent(tmp_path):
    if not _native_available():
        pytest.skip("native engine library not built")
    db = tmp_path / "roster.db"
    _build(db)
    ids = _seed_roster(db, limit=3)
    nid = _network(db, "Durable continue")
    assert _network_membership_edit(db, nid, str(ids[0]), add=True)[0]
    with web_app._suite_runs_lock:
        web_app._suite_runs.clear()

    run1, err = _suite_start_run(db, {"contract_cost": 0.0, "max_moves": 1})
    assert err is None and run1
    rec1 = _wait_run(run1)
    assert rec1["result"]["moves"]
    # Restart between the runs: only the durable parent survives.
    with web_app._suite_runs_lock:
        web_app._suite_runs.clear()

    run2, err = _suite_start_run(db, {"contract_cost": 0.0, "max_moves": 3,
                                      "continue_from": run1})
    assert err is None and run2
    rec2 = _wait_run(run2)
    assert rec2["finished"] and rec2["error"] is None, rec2
    assert rec2["continued_from"] == run1
    assert rec2["result"]["moves"][:len(rec1["result"]["moves"])] == rec1["result"]["moves"]
    assert len(rec2["result"]["moves"]) > len(rec1["result"]["moves"])
    assert rec2["result"]["objective_after"] > rec1["result"]["objective_after"]


def test_suite_apply_by_proposal_id_uses_stored_payload(tmp_path):
    if not _native_available():
        pytest.skip("native engine library not built")
    db = tmp_path / "roster.db"
    _build(db)
    ids = _seed_roster(db, limit=3)
    nid = _network(db, "Durable apply")
    assert _network_membership_edit(db, nid, str(ids[0]), add=True)[0]
    before = len(_contracted_map(db))

    res = _optimize_suite(db, {"contract_cost": 0.0, "max_moves": 5})
    assert "error" not in res and res["moves"] and res["proposal_id"], res
    # No moves/final_membership supplied: the stored payload is authoritative.
    ok, msg, rescores = _apply_suite_plan(db, {"proposal_id": res["proposal_id"]})
    assert ok, msg
    assert len(_contracted_map(db)) == before + len(res["moves"])
    assert _load_proposal(db, res["proposal_id"])["status"] == "applied"
    assert _latest_proposal(db, "suite") is None or \
        _latest_proposal(db, "suite")["id"] != res["proposal_id"]
    assert rescores


def test_suite_apply_by_proposal_id_refuses_stale(tmp_path):
    if not _native_available():
        pytest.skip("native engine library not built")
    db = tmp_path / "roster.db"
    _build(db)
    _seed_roster(db, limit=3)
    _network(db, "Stale suite")
    before = len(_contracted_map(db))

    res = _optimize_suite(db, {"contract_cost": 0.0, "max_moves": 5})
    assert "error" not in res and res["proposal_id"], res
    _contract_outsider(db)
    ok, msg, rescores = _apply_suite_plan(db, {"proposal_id": res["proposal_id"]})
    assert not ok and "inputs changed" in msg and rescores == []
    assert len(_contracted_map(db)) == before + 1  # only the outsider we added
    assert _load_proposal(db, res["proposal_id"])["status"] == "proposed"


def test_latest_proposal_prunes_to_history(tmp_path):
    """More than _PROPOSAL_HISTORY proposed plans supersede the oldest."""
    if not _native_available():
        pytest.skip("native engine library not built")
    db = tmp_path / "roster.db"
    _build(db)
    _seed_roster(db, limit=2)
    nid = _network(db, "Prune net")
    pids = []
    for _ in range(web_app._PROPOSAL_HISTORY + 2):
        plan = _optimize_network(db, nid)
        assert plan["proposal_id"]
        pids.append(plan["proposal_id"])
    statuses = [_load_proposal(db, pid)["status"] for pid in pids]
    assert statuses.count("proposed") == web_app._PROPOSAL_HISTORY
    assert statuses.count("superseded") == 2
    assert _latest_network_proposal(db, nid)["proposal_id"] == pids[-1]
