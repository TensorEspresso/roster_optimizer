#!/usr/bin/env python3
"""O1.2 gate: the upper-bound (touchable) candidate prefilter.

The native engine exports the contributor set — entities with >=1 provider
that can reach some cell (they appear in the build-time reach index). When the
objective has no metric term, an entity OUTSIDE this set has weighted delta
exactly 0, so ``RosterOptimizer._candidates`` may skip it. These tests pin the
exactness contract on a minimal fixture with one in-reach entity and one
~170 miles out:

- the contributor set partitions the fixture (near in, far out)
- every entity outside the set has weighted delta exactly 0
- the prefilter guard disengages when any metric weight is nonzero
- the optimizer's candidate list keeps the contributor, drops the outsider

Runs on hand-built geometry — no database build required.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pandas as pd

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

from roster_optimizer.config import OptimizerConfig  # noqa: E402
from roster_optimizer.fast_engine import NativeEngine  # noqa: E402
from roster_optimizer.search import RosterOptimizer  # noqa: E402


def _far_fixture():
    """Members clustered in 'home'; one entity in reach, one ~170 mi away.

    No effectiveness/efficiency columns → the engine carries no metric term,
    so the objective is pure access + distance and the prefilter is exact.
    """
    members = pd.DataFrame({
        "id": [0, 1, 2, 3],
        "state": ["te"] * 4,
        "county": ["home"] * 4,
        "lat": [42.0, 42.01, 41.99, 42.005],
        "lon": [-83.0, -83.01, -82.99, -83.005],
    })
    near = pd.DataFrame({
        "id": [0], "entity": "near_entity", "specialty": "cardiology",
        "lat": [42.005], "lon": [-83.005], "state": ["te"], "county": ["home"],
    })
    far = pd.DataFrame({
        "id": [1], "entity": "far_entity", "specialty": "cardiology",
        "lat": [44.0], "lon": [-85.0], "state": ["te"], "county": ["far"],
    })
    pool = pd.concat([near, far], ignore_index=True)
    thresholds = {"te": {"home": {"cardiology": 20.0}, "far": {}}}
    return pool, members, thresholds


def test_touchable_set_partitions_fixture():
    pool, members, thresholds = _far_fixture()
    eng = NativeEngine(members, pool, thresholds)
    eng.set_objective({}, 0.3)
    touch = eng.touchable_entities()
    assert touch == {"near_entity"}, f"unexpected contributor set: {touch}"


def test_non_touchable_delta_is_zero():
    """Exactness: every entity outside the contributor set has weighted delta
    exactly 0 when the objective has no metric term — the prefilter never drops
    a real improver."""
    pool, members, thresholds = _far_fixture()
    eng = NativeEngine(members, pool, thresholds)
    eng.set_objective({}, 0.3)
    touch = eng.touchable_entities()
    all_e = {str(e).lower() for e in pool["entity"].unique()}
    base = eng.weighted_score()
    for e in all_e - touch:
        delta = eng.weighted_score_candidate(e) - base
        assert abs(delta) < 1e-9, f"{e} is non-touchable but delta = {delta}"
    # Sanity: the in-reach entity IS a contributor (positive delta, empty roster).
    assert eng.weighted_score_candidate("near_entity") - base > 0


def test_prefilter_guard_on_metric_weights():
    """The prefilter engages only when no metric weight is nonzero."""
    pool, members, thresholds = _far_fixture()
    roster = pool.iloc[0:0]  # empty initial roster

    eng1 = NativeEngine(members, pool, thresholds)
    opt = RosterOptimizer(pool, members, thresholds, roster,
                          OptimizerConfig(metric_weights={}, verbosity=0), native=eng1)
    assert opt._prefilter_active() is True

    eng2 = NativeEngine(members, pool, thresholds)
    opt2 = RosterOptimizer(pool, members, thresholds, roster,
                           OptimizerConfig(metric_weights={"effectiveness": 0.2}, verbosity=0),
                           native=eng2)
    assert opt2._prefilter_active() is False


def test_candidates_use_prefilter():
    """End-to-end: the optimizer's candidate list keeps the in-reach
    contributor and drops the out-of-reach outsider; the cache is populated."""
    pool, members, thresholds = _far_fixture()
    eng = NativeEngine(members, pool, thresholds)
    roster = pool.iloc[0:0]
    opt = RosterOptimizer(pool, members, thresholds, roster,
                          OptimizerConfig(verbosity=0), native=eng)
    cands = {e for e, _ in opt._candidates()}
    assert "near_entity" in cands
    assert "far_entity" not in cands
    assert opt._touchable == {"near_entity"}
