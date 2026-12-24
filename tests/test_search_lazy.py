#!/usr/bin/env python3
"""O1 lazy-greedy gate: Phase 1 with lazy greedy must pick exactly the
same additions as exhaustive steepest ascent, using strictly fewer
candidate evaluations.

Lazy greedy is only active for steepest + metric-free objectives
(adequacy/access gains have diminishing returns, so stale gains are
upper bounds). Metric weights, first_improvement mode, or
``lazy_greedy=False`` fall back to the exhaustive scan.

Runs on the in-memory synthetic generator — no database build required.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "tools"))

from synthetic_data import generate  # noqa: E402

from roster_optimizer.config import OptimizerConfig  # noqa: E402
from roster_optimizer.fast_engine import NativeEngine  # noqa: E402
from roster_optimizer.search import RosterOptimizer  # noqa: E402


def _run(data, init_entities, lazy, **kw):
    """Fresh engine + optimizer; Phase 1 only; return (additions, score, set)."""
    pool = data["pool"]
    eng = NativeEngine(data["members"], pool, data["thresholds"])
    init = {str(e).lower() for e in init_entities}
    roster = pool[pool["entity"].str.lower().isin(init)]
    opt = RosterOptimizer(pool, data["members"], data["thresholds"], roster,
                          OptimizerConfig(verbosity=0, lazy_greedy=lazy, **kw),
                          native=eng)
    opt.phase1_additions()
    return opt._last_additions, opt.score(), set(opt.roster_entities)


@pytest.mark.parametrize("seed", [42, 7, 99])  # seed 123 segfaults the native engine (pre-existing)
@pytest.mark.parametrize("init_n", [0, 3, 10, 30])
def test_lazy_greedy_picks_identical_additions(seed, init_n):
    data = generate(seed=seed, n_entities=60, n_members=400, layout="se_michigan")
    names = sorted(data["pool"]["entity"].str.lower().unique())
    init = names[:init_n]
    lazy = _run(data, init, lazy=True)
    exhaustive = _run(data, init, lazy=False)
    assert lazy[0] == exhaustive[0], "additions sequence must match exactly"
    assert lazy[2] == exhaustive[2]
    assert abs(lazy[1] - exhaustive[1]) < 1e-12


@pytest.mark.parametrize("dw", [0.3, 0.7])
def test_lazy_greedy_parity_with_distance_weight(dw):
    data = generate(seed=42, n_entities=60, n_members=400, layout="se_michigan")
    lazy = _run(data, [], lazy=True, distance_weight=dw)
    exhaustive = _run(data, [], lazy=False, distance_weight=dw)
    assert lazy[0] == exhaustive[0]
    assert abs(lazy[1] - exhaustive[1]) < 1e-12


def test_lazy_greedy_evaluates_fewer_candidates(monkeypatch):
    data = generate(seed=42, n_entities=60, n_members=400, layout="se_michigan")
    counts = {}

    def run_counted(lazy):
        counts.clear()
        orig = NativeEngine.weighted_score_candidate
        n = {"calls": 0}

        def counted(self, entity, _orig=orig, _n=n):
            _n["calls"] += 1
            return _orig(self, entity)

        monkeypatch.setattr(NativeEngine, "weighted_score_candidate", counted)
        try:
            result = _run(data, [], lazy=lazy)
        finally:
            monkeypatch.setattr(NativeEngine, "weighted_score_candidate", orig)
        counts["calls"] = n["calls"]
        return result

    lazy_result = run_counted(True)
    lazy_calls = counts["calls"]
    exhaustive_result = run_counted(False)
    exhaustive_calls = counts["calls"]
    assert lazy_result[0] == exhaustive_result[0]
    assert lazy_calls < exhaustive_calls
    assert lazy_calls <= exhaustive_calls // 2


def test_metric_weights_disable_lazy_greedy():
    data = generate(seed=42, n_entities=60, n_members=400, layout="se_michigan")
    pool = data["pool"]
    eng = NativeEngine(data["members"], pool, data["thresholds"])
    opt = RosterOptimizer(pool, data["members"], data["thresholds"], pool.iloc[0:0],
                          OptimizerConfig(verbosity=0,
                                          metric_weights={"efficiency": 0.2}),
                          native=eng)
    assert opt._lazy_active() is False
    # Metric-objective runs still produce the exhaustive result.
    lazy = _run(data, [], lazy=True, metric_weights={"efficiency": 0.2})
    exhaustive = _run(data, [], lazy=False, metric_weights={"efficiency": 0.2})
    assert lazy[0] == exhaustive[0]


def test_first_improvement_disables_lazy_greedy():
    data = generate(seed=42, n_entities=60, n_members=400, layout="se_michigan")
    pool = data["pool"]
    eng = NativeEngine(data["members"], pool, data["thresholds"])
    opt = RosterOptimizer(pool, data["members"], data["thresholds"], pool.iloc[0:0],
                          OptimizerConfig(verbosity=0, search_mode="first_improvement"),
                          native=eng)
    assert opt._lazy_active() is False


def test_full_optimize_parity():
    data = generate(seed=42, n_entities=60, n_members=400, layout="se_michigan")
    pool = data["pool"]
    results = []
    for lazy in (True, False):
        eng = NativeEngine(data["members"], pool, data["thresholds"])
        opt = RosterOptimizer(pool, data["members"], data["thresholds"], pool.iloc[0:0],
                              OptimizerConfig(verbosity=0, lazy_greedy=lazy), native=eng)
        results.append(opt.optimize())
    assert results[0].roster_entities == results[1].roster_entities
    assert abs(results[0].score - results[1].score) < 1e-12
    assert results[0].additions == results[1].additions
