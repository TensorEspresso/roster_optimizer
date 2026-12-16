#!/usr/bin/env python3
"""O1.1 gate: roster bookkeeping in the optimizer.

The entity-name SET is the source of truth; the provider-row roster is
materialized from the pool on demand (``RosterOptimizer.roster``). These tests
pin that contract:

- the materialized roster matches the entity set after adds/removes
- entity matching is case-insensitive (the old per-add pool filter was not)
- Phase 1 greedy additions never lower the weighted score
- add-then-remove round-trips back to the initial roster, engine in sync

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


@pytest.fixture(scope="module")
def data():
    return generate(seed=42, n_entities=60, n_members=400, layout="se_michigan")


def _make(data, pool, initial_entities):
    """Fresh engine + optimizer over ``pool`` seeded with ``initial_entities``."""
    eng = NativeEngine(data["members"], pool, data["thresholds"])
    init = {str(e).lower() for e in initial_entities}
    roster = pool[pool["entity"].str.lower().isin(init)]
    opt = RosterOptimizer(pool, data["members"], data["thresholds"], roster,
                          OptimizerConfig(verbosity=0), native=eng)
    return opt


def _roster_entities(opt) -> set:
    return {str(e).lower() for e in opt.roster["entity"].unique()}


def test_materialized_roster_matches_entity_set(data):
    pool = data["pool"]
    names = sorted(pool["entity"].str.lower().unique())
    init = names[:3]
    opt = _make(data, pool, init)

    assert _roster_entities(opt) == {e.lower() for e in init}
    assert len(opt.roster) == len(pool[pool["entity"].str.lower().isin(init)])

    add_e = names[3]
    opt._add_entity(add_e)
    assert add_e in opt.roster_entities
    assert add_e in _roster_entities(opt)

    opt._remove_entity(add_e)
    assert add_e not in opt.roster_entities
    assert _roster_entities(opt) == {e.lower() for e in init}


def test_case_insensitive_entity_matching(data):
    pool = data["pool"].copy()
    names = sorted(pool["entity"].str.lower().unique())
    # Force mixed case on two entities; the pool rows keep their original case.
    rename = {names[0]: names[0].upper(), names[1]: names[1].title()}
    pool["entity"] = pool["entity"].map(lambda e: rename.get(str(e).lower(), e))

    opt = _make(data, pool, [])  # empty initial roster
    assert opt.roster_entities == set()

    # The search loop tracks entities lowercased — add via the lowercase name
    # while the pool stores mixed case. The old per-add filter `pool[entity==e]`
    # would match nothing; the materialized roster must still find the rows.
    opt._add_entity(names[0])
    assert names[0] in opt.roster_entities
    assert names[0] in _roster_entities(opt)

    opt._add_entity(names[1])
    assert _roster_entities(opt) == {names[0], names[1]}


def test_phase1_is_monotonic(data):
    pool = data["pool"]
    names = sorted(pool["entity"].str.lower().unique())
    opt = _make(data, pool, names[:2])

    scores = [opt.score()]
    for _ in range(8):
        cands = opt._candidates()
        if not cands:
            break
        opt._add_entity(cands[0][0])
        scores.append(opt.score())

    assert len(scores) >= 2, "expected at least one improving addition"
    assert all(scores[i + 1] >= scores[i] - 1e-9 for i in range(len(scores) - 1))
    assert scores[-1] > scores[0]


def test_add_remove_round_trip_keeps_engine_in_sync(data):
    pool = data["pool"]
    names = sorted(pool["entity"].str.lower().unique())
    init = names[:3]
    opt = _make(data, pool, init)
    base_score = opt.score()
    base_rows = len(opt.roster)

    added = names[3:7]
    for e in added:
        opt._add_entity(e)
    assert opt.roster_entities == {e.lower() for e in init} | {e.lower() for e in added}
    assert set(opt.native.engine.roster_entities()) == opt.roster_entities

    for e in added:
        opt._remove_entity(e)
    assert opt.roster_entities == {e.lower() for e in init}
    assert set(opt.native.engine.roster_entities()) == opt.roster_entities
    assert len(opt.roster) == base_rows
    assert abs(opt.score() - base_score) < 1e-9
