#!/usr/bin/env python3
"""Regression gates for the 2026-12 bug sweep.

- Multi-state geography keeps (state, county) pairing end to end: derived
  scopes and member loads must not invent phantom cross-product counties.
- A legacy `states='[]'` row falls back to the singular `state` column.
- Phase 2 swaps consider outsiders whose bare addition does not improve
  (metric-mean dilution), instead of only addition-improving candidates.
- NativeEngine.load rejects a buffer paired with a mismatched pool, and
  close()/__del__ free the native handle exactly once.
"""

from __future__ import annotations

import json
import sqlite3
import sys
from pathlib import Path

import pandas as pd
import pytest

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "src"))

from roster_optimizer.config import OptimizerConfig  # noqa: E402
from roster_optimizer.database import _scope_where, load_members  # noqa: E402
from roster_optimizer.fast_engine import NativeEngine  # noqa: E402
from roster_optimizer.scope import (  # noqa: E402
    derive_scope_from_networks,
    network_geo_pairs,
    network_geography,
)
from roster_optimizer.search import RosterOptimizer  # noqa: E402


def _native_available() -> bool:
    try:
        from roster_optimizer.fast_engine import _load_lib
        _load_lib()
        return True
    except Exception:
        return False


def _members_db() -> sqlite3.Connection:
    con = sqlite3.connect(":memory:")
    con.execute("CREATE TABLE members (id INTEGER PRIMARY KEY, state TEXT, "
                "county TEXT, lat REAL, lon REAL)")
    for i, (st, co) in enumerate(
            [("mi", "wayne"), ("in", "marion"), ("mi", "marion"), ("in", "wayne")], 1):
        con.execute("INSERT INTO members VALUES (?, ?, ?, ?, ?)", (i, st, co, 42.0, -83.0))
    con.commit()
    return con


def test_derived_scope_keeps_state_county_pairs():
    con = sqlite3.connect(":memory:")
    con.row_factory = sqlite3.Row
    con.execute("CREATE TABLE networks (states TEXT, state TEXT, counties TEXT)")
    con.execute("INSERT INTO networks VALUES (?, ?, ?)",
                (json.dumps(["mi"]), "mi", json.dumps(["mi:wayne"])))
    con.execute("INSERT INTO networks VALUES (?, ?, ?)",
                (json.dumps(["in"]), "in", json.dumps(["in:marion"])))
    scope = derive_scope_from_networks(con)
    assert scope is not None
    assert scope["pairs"] == {("mi", "wayne"), ("in", "marion")}
    assert scope["whole_states"] == set()
    df = load_members(_members_db(), scope)
    assert set(zip(df["state"], df["county"])) == {("mi", "wayne"), ("in", "marion")}


def test_scope_where_pair_form_is_exact():
    where, params = _scope_where({"states": {"mi", "in"},
                                  "pairs": {("mi", "wayne"), ("in", "marion")},
                                  "whole_states": set()})
    assert " OR " in where and params == ("mi", "wayne", "in", "marion") or \
        sorted(params) == ["in", "marion", "mi", "wayne"]
    where2, params2 = _scope_where({"states": {"mi", "in"},
                                    "pairs": set(), "whole_states": {"mi"}})
    assert where2 == "WHERE (state IN (?))" and params2 == ("mi",)


def test_network_geography_falls_back_when_states_empty_list():
    assert network_geography({"states": "[]", "state": "mi", "counties": "[]"}) == ({"mi"}, None)
    pairs, whole = network_geo_pairs({"states": "[]", "state": "mi", "counties": "[]"})
    assert pairs == set() and whole == {"mi"}


def _tiny_engine():
    rows: list[dict] = []
    pid = 1

    def add(entity: str, n: int, eff: float) -> None:
        nonlocal pid
        for _ in range(n):
            rows.append({"id": pid, "entity": entity, "specialty": "pcp",
                         "lat": 42.0, "lon": -83.0, "state": "mi", "county": "wayne",
                         "effectiveness": eff, "efficiency": eff})
            pid += 1

    add("bad", 1, 0.0)
    add("high", 10, 100.0)
    add("mid", 1, 50.0)
    members = pd.DataFrame([{"id": 1, "state": "mi", "county": "wayne",
                             "lat": 42.0, "lon": -83.0}])
    thresholds = {"mi": {"wayne": {"pcp": 25.0}}}
    return members, pd.DataFrame(rows), thresholds


def test_phase2_swap_improves_where_addition_dilutes():
    if not _native_available():
        pytest.skip("native engine library not built")
    members, pool, thresholds = _tiny_engine()
    eng = NativeEngine(members, pool, thresholds, metrics=["efficiency"])
    initial = pd.DataFrame({"entity": ["bad", "high"]})
    cfg = OptimizerConfig(metric_weights={"efficiency": 0.9}, enable_swaps=True,
                          verbosity=0)
    result = RosterOptimizer(pool, members, thresholds, initial,
                             config=cfg, native=eng).optimize()
    # Adding 'mid' alone dilutes the metric mean (91.82 -> 88.75); swapping
    # bad -> mid improves it (95.91).
    assert result.entities_swapped == [("bad", "mid")]
    assert result.score > 91.82


def test_optimizer_pre_sync_clears_reused_engine():
    """A reused engine pre-loaded with a different roster must be reset to
    exactly the initial roster, not scored as the union."""
    if not _native_available():
        pytest.skip("native engine library not built")
    members, pool, thresholds = _tiny_engine()
    eng = NativeEngine(members, pool, thresholds, metrics=["efficiency"])
    eng.add("bad")
    eng.add("high")
    initial = pd.DataFrame({"entity": ["mid"]})
    RosterOptimizer(pool, members, thresholds, initial,
                    config=OptimizerConfig(metric_weights={"efficiency": 0.9},
                                           enable_swaps=False, verbosity=0),
                    native=eng)
    assert eng.roster_entities() == ["mid"]


def _pool(entities: list[tuple[str, float]]) -> pd.DataFrame:
    rows = []
    for pid, (name, eff) in enumerate(entities, 1):
        rows.append({"id": pid, "entity": name, "specialty": "pcp", "lat": 42.0,
                     "lon": -83.0, "state": "mi", "county": "wayne",
                     "effectiveness": eff, "efficiency": eff})
    return pd.DataFrame(rows)


def test_engine_load_rejects_mismatched_pool(tmp_path):
    if not _native_available():
        pytest.skip("native engine library not built")
    members = pd.DataFrame([{"id": 1, "state": "mi", "county": "wayne",
                             "lat": 42.0, "lon": -83.0}])
    th = {"mi": {"wayne": {"pcp": 25.0}}}
    NativeEngine(members, _pool([("alpha", 10.0), ("beta", 20.0)]), th).save(
        tmp_path / "engine.bin")
    # A different entity count is detectable from the native side; a
    # same-count pool with different names is not (no name API), so the
    # guard is counts-only by design.
    with pytest.raises(ValueError, match="does not match"):
        NativeEngine.load(tmp_path / "engine.bin",
                          {"members": members, "thresholds": th, "metrics": None},
                          _pool([("gamma", 1.0)]))


def test_engine_specialty_case_and_close_idempotent():
    if not _native_available():
        pytest.skip("native engine library not built")
    members = pd.DataFrame([{"id": 1, "state": "mi", "county": "wayne",
                             "lat": 42.0, "lon": -83.0}])
    pool = _pool([("alpha", 10.0)])
    pool["specialty"] = "Cardiology"
    eng = NativeEngine(members, pool, {"mi": {"wayne": {"Cardiology": 25.0}}})
    eng.close()
    eng.close()          # second free must be a no-op, not a double-free
    eng.__del__()        # and an explicit __del__ after close is safe too
