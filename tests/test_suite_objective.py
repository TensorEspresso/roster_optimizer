#!/usr/bin/env python3
"""O3 gate tests: the collective objective and its cost model.

- the cost model locks the structural rule: extend is cheaper than a contract
- contract cost is linear in fresh contracts and extensions
- the collective objective is Σ (suite_weight × score) − costs
- the size-penalty slot is off by default and subtracts λ per assigned entity
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "src"))

from roster_optimizer.suite import (  # noqa: E402
    CostModel,
    collective_objective,
    contract_cost,
)


def test_cost_model_defaults() -> None:
    cm = CostModel()
    assert (cm.contract, cm.extend, cm.size_penalty) == (1.0, 0.5, 0.0)


def test_extend_must_be_cheaper_than_contract() -> None:
    with pytest.raises(ValueError):
        CostModel(contract=1.0, extend=1.5)


def test_negative_costs_rejected() -> None:
    with pytest.raises(ValueError):
        CostModel(contract=-1.0)
    with pytest.raises(ValueError):
        CostModel(extend=-0.1)
    with pytest.raises(ValueError):
        CostModel(size_penalty=-0.1)


def test_contract_cost_is_linear() -> None:
    cm = CostModel(contract=2.0, extend=1.0)
    assert contract_cost(3, 2, cm) == pytest.approx(3 * 2.0 + 2 * 1.0)  # 8.0
    assert contract_cost(0, 0, cm) == pytest.approx(0.0)
    with pytest.raises(ValueError):
        contract_cost(-1, 0, cm)


def test_collective_objective_weights_scores_and_subtracts_cost() -> None:
    cm = CostModel(contract=2.0, extend=1.0)
    scores = {1: (80.0, 1.0), 2: (60.0, 0.5)}
    # 80×1.0 + 60×0.5 − (3×2.0 + 2×1.0) = 110 − 8 = 102
    obj = collective_objective(scores, 3, 2, cm)
    assert obj == pytest.approx(102.0)


def test_size_penalty_subtracts_lambda_per_entity() -> None:
    cm = CostModel(size_penalty=0.5)
    scores = {1: (80.0, 1.0), 2: (50.0, 1.0)}
    sizes = {1: 10, 2: 4}  # (10 + 4) × 0.5 = 7.0
    obj = collective_objective(scores, 0, 0, cm, network_sizes=sizes)
    assert obj == pytest.approx(130.0 - 7.0)


def test_size_penalty_slot_off_by_default() -> None:
    cm = CostModel()  # size_penalty = 0
    scores = {1: (80.0, 1.0)}
    sizes = {1: 10}
    obj = collective_objective(scores, 0, 0, cm, network_sizes=sizes)
    assert obj == pytest.approx(80.0)
