#!/usr/bin/env python3
"""O3.2 gate tests: the steepest-ascent roster-first suite optimizer.

- the suite optimizer is a proposal: every engine comes back holding the
  membership it was acquired with
- it never worsens the collective objective
- every move contracts a candidate that was not already on the payer roster
- a contract cost no candidate can clear produces no moves
- the collective objective is the weight-normalized average (Σ w×score / Σ w)
  on the 0–100 scale — not a plain sum of the per-network scores
- the progress hook reports each committed move (the live-plan stream)
- the web run publishes progress off the request path and stays a proposal
- a second start while a run is active hands back the active run's id (the UI
  joins its stream), and the engine gate turns other callers away until the
  run finishes
- a continuation run grows the parent plan from its proposal state, and the
  latest-run endpoint re-attaches a page load to it (skipping applied plans)
"""

from __future__ import annotations

import json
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
from roster_optimizer.suite import CostModel  # noqa: E402
from roster_optimizer.suite_optimizer import SuiteNetwork, optimize_suite  # noqa: E402
from roster_optimizer.web_app import (  # noqa: E402
    _acquire_network_engine,
    _apply_suite_plan,
    _contracted_map,
    _network_membership_edit,
    _optimize_suite,
    _save_network,
    _suite_candidates,
    _suite_latest,
    _suite_networks,
    _suite_progress,
    _suite_start_run,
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


def test_collective_objective_is_a_weighted_average(tmp_path):
    """The collective objective is (Σ suite_weight × score) / Σ suite_weight −
    costs, so it stays on the 0–100 scale of a single network and a weight
    above 1.0 lifts that network's share of it. The live suite's two
    overlapping networks both carry weight 1.0, which made the average read as
    a plain sum; this gate pins the weighting so it can never drop out."""
    if not _native_available():
        pytest.skip("native engine library not built")
    db = tmp_path / "roster.db"
    _build(db)
    _seed_roster(db, limit=3)
    # tag a block of uncontracted entities with both LoBs so each network has
    # candidates, and give the two networks disjoint counties so their engines
    # are distinct (an identical geography shares the warm engine cache)
    with sqlite3.connect(str(db)) as conn:
        rows = conn.execute("SELECT id FROM entities ORDER BY id LIMIT 40 OFFSET 5").fetchall()
        for (eid,) in rows:
            conn.execute("UPDATE entities SET lobs = ? WHERE id = ?",
                         (json.dumps(["commercial", "medicare"]), eid))
    a = _network(db, "Weighted commercial", lobs=["commercial"], suite_weight=1.0)
    b = _network(db, "Weighted medicare", lobs=["medicare"], suite_weight=3.0)
    with sqlite3.connect(str(db)) as conn:
        conn.execute("UPDATE networks SET counties = ? WHERE id = ?",
                     (json.dumps(["macomb"]), a))

    res = _optimize_suite(db, {"contract_cost": 0.0, "max_moves": 6})
    assert "error" not in res, res.get("error")
    assert res["moves"]
    sa = res["networks"][a]["score_after"]
    sb = res["networks"][b]["score_after"]
    assert res["networks"][b]["suite_weight"] == 3.0
    assert sb > 0.5, "the weighted network must score to prove the weighting"
    weighted = (1.0 * sa + 3.0 * sb) / 4.0
    assert res["objective_after"] == pytest.approx(weighted, abs=0.05)
    assert res["objective_after"] <= 100.0
    assert abs(res["objective_after"] - (sa + sb)) > 1.0


def test_suite_progress_hook_reports_each_committed_move(tmp_path):
    """The on_move hook fires once per committed move, in plan order, with a
    collective objective that never decreases: every commit has net gain > 0,
    and the membership re-derivation only improves on the candidate estimate."""
    if not _native_available():
        pytest.skip("native engine library not built")
    db = tmp_path / "roster.db"
    _build(db)
    ids = _seed_roster(db, limit=3)
    nid = _network(db, "Progress hook")
    assert _network_membership_edit(db, nid, str(ids[0]), add=True)[0]

    networks = [_context(db, nid)]
    initial_roster = sorted(networks[0].engine.roster_entities())
    seen: list[tuple[str, str, float]] = []

    def on_move(move, objective):
        seen.append((move.entity, move.lob, objective))

    result = optimize_suite(networks, _contracted(db), _candidates(db),
                            CostModel(contract=0.0, extend=0.0), on_move=on_move)

    assert len(seen) == len(result.moves) >= 1
    assert [(e, lob) for e, lob, _ in seen] == [(m.entity, m.lob) for m in result.moves]
    objs = [o for _, _, o in seen]
    assert all(b >= a - 1e-9 for a, b in zip(objs, objs[1:]))
    # the hook does not disturb the proposal invariant
    assert sorted(networks[0].engine.roster_entities()) == initial_roster


def test_web_suite_run_streams_progress_and_stays_a_proposal(tmp_path):
    """_suite_start_run publishes live progress on a worker thread; the
    finished record carries the full proposal and the roster is untouched."""
    if not _native_available():
        pytest.skip("native engine library not built")
    db = tmp_path / "roster.db"
    _build(db)
    ids = _seed_roster(db, limit=3)
    nid = _network(db, "Streamed run")
    assert _network_membership_edit(db, nid, str(ids[0]), add=True)[0]
    before = _contracted_map(db)

    run_id, err = _suite_start_run(db, {"contract_cost": 0.0, "max_moves": 5})
    assert err is None and run_id
    deadline = time.time() + 120
    rec = None
    while time.time() < deadline:
        rec = _suite_progress(run_id)
        assert rec is not None
        if rec["finished"]:
            break
        time.sleep(0.05)
    assert rec is not None and rec["finished"] and rec["error"] is None
    result = rec["result"]
    assert len(result["moves"]) >= 1
    assert result["objective_after"] > result["objective_before"]
    # what streamed matches the final plan exactly
    assert rec["moves"] == result["moves"]
    assert rec["objective_now"] is not None
    # proposal: the payer roster is unchanged by the run
    assert _contracted_map(db) == before


def test_suite_progress_reports_staleness_on_the_live_path(tmp_path):
    """The registry path recomputes `stale` from the run-start fingerprint,
    like the durable snapshot — editing a network after the run ages it."""
    if not _native_available():
        pytest.skip("native engine library not built")
    db = tmp_path / "roster.db"
    _build(db)
    _seed_roster(db, limit=3)
    nid = _network(db, "Stale check")
    run_id, err = _suite_start_run(db, {"contract_cost": 0.0, "max_moves": 3})
    assert err is None and run_id
    deadline = time.time() + 120
    rec = None
    while time.time() < deadline:
        rec = _suite_progress(run_id, db)
        if rec and rec["finished"]:
            break
        time.sleep(0.05)
    assert rec is not None and rec["finished"] and rec["error"] is None
    assert rec["stale"] is False
    assert rec["proposal_id"] is not None
    with sqlite3.connect(str(db)) as conn:
        conn.execute("UPDATE networks SET suite_weight = 2.0 WHERE id = ?", (nid,))
        conn.commit()
    assert _suite_progress(run_id, db)["stale"] is True


def test_suite_refuses_a_second_run_and_gates_engine_access(tmp_path):
    """While a run is active: a second start hands back the ACTIVE run's id so
    the UI joins its live stream instead of starting a second mutator, and
    _acquire_network_engine turns other callers away — the cached engines
    never see two mutators. The run's own worker thread is exempt (it is the
    mutator); the gate opens again once no run is active."""
    if not _native_available():
        pytest.skip("native engine library not built")
    db = tmp_path / "roster.db"
    _build(db)
    _seed_roster(db, limit=2)
    nid = _network(db, "Busy gate")

    with web_app._suite_runs_lock:
        web_app._suite_runs["fake-run"] = {"run_id": "fake-run", "finished": False}
    try:
        run_id, err = _suite_start_run(db, {})
        assert run_id == "fake-run" and err and "already running" in err
        # another caller is gated off the shared engine
        ctx, gate_err = _acquire_network_engine(db, nid)
        assert ctx is None and gate_err and "suite optimization" in gate_err
    finally:
        with web_app._suite_runs_lock:
            web_app._suite_runs.pop("fake-run", None)
    # and the gate opens again once no run is active
    ctx, err = _acquire_network_engine(db, nid)
    assert err is None and ctx is not None


def _wait_run(run_id: str, timeout: float = 120) -> dict:
    """Poll a run until it finishes; returns its final snapshot."""
    deadline = time.time() + timeout
    rec = None
    while time.time() < deadline:
        rec = _suite_progress(run_id)
        assert rec is not None
        if rec["finished"]:
            return rec
        time.sleep(0.05)
    raise AssertionError(f"run {run_id} did not finish in {timeout}s")


def test_suite_continuation_grows_the_plan(tmp_path):
    """A continuation run searches from the parent plan's proposal state: the
    parent's moves keep their place, new contracts append, the objective story
    spans the whole merge from the original baseline, and the roster is still
    untouched (both runs are proposals)."""
    if not _native_available():
        pytest.skip("native engine library not built")
    db = tmp_path / "roster.db"
    _build(db)
    ids = _seed_roster(db, limit=3)
    nid = _network(db, "Continue net")
    assert _network_membership_edit(db, nid, str(ids[0]), add=True)[0]
    before = _contracted_map(db)

    run1, err = _suite_start_run(db, {"contract_cost": 0.0, "max_moves": 1})
    assert err is None and run1
    rec1 = _wait_run(run1)
    assert rec1["finished"] and rec1["error"] is None and rec1["moves"]

    run2, err = _suite_start_run(db, {"contract_cost": 0.0, "max_moves": 3,
                                      "continue_from": run1})
    assert err is None and run2
    rec2 = _wait_run(run2)
    assert rec2["finished"] and rec2["error"] is None
    assert rec2["continued_from"] == run1
    assert rec2["base_moves"] == rec1["moves"]
    # the merged plan: parent moves keep their place, new ones append
    assert rec2["result"]["moves"][:len(rec1["moves"])] == rec1["moves"]
    assert len(rec2["result"]["moves"]) > len(rec1["moves"])
    # the objective runs from the original baseline across the whole merge
    assert rec2["result"]["objective_before"] == rec1["result"]["objective_before"]
    assert rec2["result"]["objective_after"] > rec1["result"]["objective_after"]
    assert rec2["result"]["run_id"] == run2
    assert rec2["result"]["final_membership"]
    # proposal: neither run wrote to the payer roster
    assert _contracted_map(db) == before


def test_suite_latest_returns_the_newest_unapplied_run(tmp_path):
    """Page-load re-attach: the latest endpoint returns the newest run, and
    skips it once its plan has been applied."""
    if not _native_available():
        pytest.skip("native engine library not built")
    db = tmp_path / "roster.db"
    _build(db)
    _seed_roster(db, limit=2)
    _network(db, "Latest net")
    # The registry is module-level and shared across tests: start clean so
    # "latest" means this test's runs only.
    with web_app._suite_runs_lock:
        web_app._suite_runs.clear()

    run1, err = _suite_start_run(db, {"contract_cost": 0.0, "max_moves": 1})
    assert err is None and run1
    assert _wait_run(run1)["finished"]
    latest = _suite_latest()
    assert latest and latest["run_id"] == run1
    with web_app._suite_runs_lock:
        web_app._suite_runs[run1]["applied"] = True
    assert _suite_latest() is None


def test_suite_candidates_offer_unheld_lobs_for_rostered_entities(tmp_path):
    """Rostered entities are candidates for their UNHELD LoBs only: a
    commercial-held entity is offered medicare (an extend), never re-offered
    commercial; an entity holding every LoB is dropped entirely."""
    if not _native_available():
        pytest.skip("native engine library not built")
    db = tmp_path / "roster.db"
    _build(db)
    ids = _seed_roster(db, limit=3)
    with sqlite3.connect(str(db)) as conn:
        names = [str(r[0]).lower() for r in conn.execute(
            "SELECT e.name FROM roster r JOIN entities e ON e.id = r.entity_id "
            "ORDER BY r.entity_id")]
        # first seeded entity: commercial only; second: both LoBs; third: untagged
        conn.execute("UPDATE entities SET lobs = ? WHERE id = ?",
                     (json.dumps(["commercial"]), ids[0]))
        conn.execute("UPDATE entities SET lobs = ? WHERE id = ?",
                     (json.dumps(["commercial", "medicare"]), ids[1]))
    _network(db, "Commercial", lobs=["commercial"])
    _network(db, "Medicare", lobs=["medicare"])
    nets, err = _suite_networks(db)
    assert err is None and len(nets) == 2
    cands = dict(_suite_candidates(db, nets, _contracted_map(db)))
    assert cands[names[0]] == {"medicare"}          # extend into the unheld LoB
    assert names[1] not in cands                     # holds every LoB: dropped
    assert cands[names[2]] == {"commercial", "medicare"}  # contracted, untagged
    # uncontracted entities still get the full universe
    assert any(name not in _contracted_map(db)
               and lobs == {"commercial", "medicare"}
               for name, lobs in cands.items())


def test_suite_extends_a_precontracted_entity(tmp_path):
    """End-to-end: an entity already on the payer roster for commercial is
    recommended as an extend into medicare, at half the contract cost."""
    if not _native_available():
        pytest.skip("native engine library not built")
    db = tmp_path / "roster.db"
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
        assert err is None and nid > 0
    before = _contracted_map(db)
    res = _optimize_suite(db, {"contract_cost": 0.01, "max_moves": 5})
    assert "error" not in res, res.get("error")
    extends = [m for m in res["moves"] if m["action"] == "extend"]
    assert extends, f"expected an extend move, got {res['moves']}"
    assert any(m["entity"] == target.lower() and m["lob"] == "medicare"
               and m["cost"] == pytest.approx(0.005) for m in extends)
    # still a proposal: the payer roster is unchanged by running the search
    assert _contracted_map(db) == before


def test_suite_networks_give_duplicate_scopes_distinct_engines(tmp_path):
    """Two networks with identical geography/specialties/radius share a warm
    cache key, but the suite must hand each its own engine — otherwise the
    second network's membership overwrites the first's."""
    if not _native_available():
        pytest.skip("native engine library not built")
    db = tmp_path / "roster.db"
    _build(db)
    ids = _seed_roster(db, limit=2)
    a = _network(db, "Commercial", lobs=["commercial"])
    _network(db, "Medicare", lobs=["medicare"])
    assert _network_membership_edit(db, a, str(ids[0]), add=True)[0]
    with sqlite3.connect(str(db)) as conn:
        (member,) = conn.execute("SELECT lower(name) FROM entities WHERE id = ?",
                                 (ids[0],)).fetchone()
    nets, err = _suite_networks(db)
    assert err is None and len(nets) == 2
    assert nets[0].engine is not nets[1].engine
    assert set(nets[0].engine.roster_entities()) == {member}
    assert nets[1].engine.roster_entities() == []
    assert nets[0].saved_membership == [member]
    assert nets[1].saved_membership == []


def test_suite_extend_cost_is_independent_and_clamped(tmp_path):
    """extend_cost is its own knob: an explicit value prices extends at that
    value, omission falls back to half the contract cost, and a value above
    the contract cost is clamped to it (an extend never costs more than a
    fresh contract)."""
    if not _native_available():
        pytest.skip("native engine library not built")
    db = tmp_path / "roster.db"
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
        assert err is None and nid > 0

    res = _optimize_suite(db, {"contract_cost": 0.01, "extend_cost": 0.009,
                               "max_moves": 5})
    assert "error" not in res, res.get("error")
    assert res["extend_cost"] == pytest.approx(0.009)
    extends = [m for m in res["moves"] if m["action"] == "extend"]
    assert extends and all(m["cost"] == pytest.approx(0.009) for m in extends)

    res = _optimize_suite(db, {"contract_cost": 0.01, "max_moves": 5})
    assert "error" not in res, res.get("error")
    assert res["extend_cost"] == pytest.approx(0.005)  # default: half of contract

    res = _optimize_suite(db, {"contract_cost": 0.01, "extend_cost": 5.0,
                               "max_moves": 5})
    assert "error" not in res, res.get("error")
    assert res["extend_cost"] == pytest.approx(0.01)  # clamped to contract


def test_suite_identical_scope_networks_get_separate_plans(tmp_path):
    """End-to-end: identical-scope commercial + medicare networks must each
    get their own moves and final membership (before the private-copy fix
    both reported the same score and membership, all moves commercial)."""
    if not _native_available():
        pytest.skip("native engine library not built")
    db = tmp_path / "roster.db"
    _build(db)
    a = _network(db, "Commercial", lobs=["commercial"])
    b = _network(db, "Medicare", lobs=["medicare"])
    res = _optimize_suite(db, {"contract_cost": 0.01, "max_moves": 5})
    assert "error" not in res, res.get("error")
    assert any(m["lob"] == "medicare" for m in res["moves"]), res["moves"]
    finals = {str(k): set(v) for k, v in res["final_membership"].items()}
    assert finals[str(a)] != finals[str(b)]
