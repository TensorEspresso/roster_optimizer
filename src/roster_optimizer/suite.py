"""O3: the collective (suite-level) objective and its cost model.

O3 optimizes a payer's whole network suite at once, not one network at a
time. The objective is

    objective = Σ_networks (suite_weight × score)  −  costs

where each score is that network's weighted score and the costs come from the
roster moves the optimizer makes. Two decision layers (PLAN §1.2 / §5.2):

  roster moves       add a new (entity, LoB) contract, extend an already-
                     contracted entity into a new LoB, or remove a contract
  membership moves   assign / unassign an eligible entity to a network

Membership is free. Contracting is not: a fresh (entity, LoB) contract costs
``CostModel.contract``; extending an existing entity into a new LoB is the
cheaper amendment, ``CostModel.extend`` (recommended 0.5 × contract). Costs
live on the objective scale — the same units as Σ suite_weight × score — so a
contract is added only when its objective gain exceeds its cost. Removal is
free: it never helps under adequacy/access and only becomes a real move once
column metrics exist.

A per-network linear size penalty (λ = ``CostModel.size_penalty``, default 0 =
off) is shaped into the objective now and switched on later to favour narrow
networks: subtract λ × (entities in the network). High λ = narrow, low λ =
broad.

This module owns the cost model and the collective objective. The greedy
roster-first search that drives them (the suite optimizer), LOB visibility in
the move set, and the web wiring are later O3 items.
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class CostModel:
    """Contract / extension costs on the objective scale (PLAN §5.2).

    Magnitudes are tuning knobs, calibrated against real runs. The one
    structural rule the design locks: extending must be cheaper than a fresh
    contract (the "cheaper amendment").
    """

    contract: float = 1.0        # a fresh (entity, LoB) contract
    extend: float = 0.5          # amending an existing contract into a new LoB
    size_penalty: float = 0.0    # λ per assigned entity (0 = off / broad)

    def __post_init__(self) -> None:
        if self.contract < 0:
            raise ValueError("contract cost must be >= 0")
        if self.extend < 0:
            raise ValueError("extend cost must be >= 0")
        if self.extend > self.contract:
            raise ValueError("extend must be cheaper than a fresh contract")
        if self.size_penalty < 0:
            raise ValueError("size_penalty must be >= 0")


def contract_cost(n_fresh: int, n_extended: int, cost_model: CostModel) -> float:
    """Total contracting cost for a set of roster moves.

    n_fresh     number of new (entity, LoB) contracts.
    n_extended  number of extensions (an existing entity into a new LoB).
    """
    if n_fresh < 0 or n_extended < 0:
        raise ValueError("contract counts must be >= 0")
    return n_fresh * cost_model.contract + n_extended * cost_model.extend


def collective_objective(
    network_scores: dict[int, tuple[float, float]],
    n_fresh: int,
    n_extended: int,
    cost_model: CostModel,
    network_sizes: dict[int, int] | None = None,
) -> float:
    """Σ (suite_weight × score) − contract cost − size penalties.

    network_scores  maps network_id → (weighted_score, suite_weight).
    network_sizes   maps network_id → entities assigned; only consulted when
                    ``cost_model.size_penalty`` is non-zero (the slot is off by
                    default, per the design's "shaped in now, switched on
                    later").
    """
    total = 0.0
    for score, suite_weight in network_scores.values():
        total += suite_weight * score
    total -= contract_cost(n_fresh, n_extended, cost_model)
    if network_sizes and cost_model.size_penalty:
        for n in network_sizes.values():
            total -= cost_model.size_penalty * n
    return total
