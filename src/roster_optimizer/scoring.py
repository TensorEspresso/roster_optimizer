"""Scoring — the numpy reference + the shared objective combine.

This module is the independent reference implementation of the native
engine: it computes the same per-cell coverage AND county-scoped mean-
distance semantics with plain numpy, so tests can verify the native engine
against an implementation that shares no code with it. It is NOT the
production scoring path — the native C++ engine is. Nothing here is called
per-candidate during a run.

Coverage semantics (matches engine/native/engine.cpp):
  - per cell (state, county, specialty, radius_mi):
      members in that county; providers of the matching specialty in the roster
      covered = members within radius of ANY qualifying provider
      coverage_pct = covered / total * 100 (0 if the county is empty)
  - score = mean coverage_pct across all cells (0–100)

Distance semantics (matches engine/native/engine.cpp):
  - per cell (state, county, specialty, radius r):
      members in that county; each member contributes max(0, 1 − min(d, r)/r)
      where d = min haversine distance (miles) to any roster provider of the
      cell's specialty. When the roster has no such provider, d is the
      PLACEHOLDER_DISTANCE sentinel — the cap min(d, r) makes the exact value
      irrelevant (it caps at r and contributes 0 either way).
  - cell value = 100 × mean contribution (0 when unservable or r <= 0)
  - scalar = mean over cells with members, clamped 0–100
  - no normalization range: access is graded against each cell's own radius

Distances: haversine, Earth radius 3958.8 mi (radians of arc).
"""

from __future__ import annotations

import numpy as np
import pandas as pd

EARTH_RADIUS_MI = 3958.8

# Placeholder "worst case" distance (miles) — mirrors the native engine's
# kPlaceholderDistance. Provably >= any real member-provider distance on Earth
# (max ~12,450 mi); the ramp caps every value at the cell radius, so the exact
# figure never enters a decision.
PLACEHOLDER_DISTANCE = 20000.0


def miles_to_radians(miles: float, earth_radius: float = EARTH_RADIUS_MI) -> float:
    """Convert miles to radians of arc for haversine distance."""
    return miles / earth_radius


def normalize_to_100(value: float, min_val: float, max_val: float) -> float:
    """Scale a value from [min_val, max_val] to [0, 100]."""
    if max_val == min_val:
        return 50.0
    return (value - min_val) / (max_val - min_val) * 100.0


def _haversine_rad(lat1, lon1, lat2, lon2):
    """Vectorized haversine distance in radians (same formula as engine.cpp)."""
    phi1 = lat1 * np.pi / 180.0
    phi2 = lat2 * np.pi / 180.0
    dphi = lat2 - lat1
    dphi = dphi * np.pi / 180.0
    dl = (lon2 - lon1) * np.pi / 180.0
    s2 = np.sin(dphi / 2.0) ** 2 + np.cos(phi1) * np.cos(phi2) * np.sin(dl / 2.0) ** 2
    a = np.where(s2 < 0.0, 0.0, s2)
    return 2.0 * np.arcsin(np.sqrt(a))


def compute_coverage(
    members: pd.DataFrame,
    thresholds: dict,
    roster: pd.DataFrame,
) -> list[dict]:
    """Pure-numpy reference: per-(state, county, specialty) coverage.

    Returns a list of dicts with state/county/specialty lowercased:
    members_with_access, total_members, coverage_percentage (0-100).
    Sorted by (state, county, specialty).
    """
    roster = roster.reset_index(drop=True)

    # member index groups keyed by exact (state, county) pair
    member_state = members["state"].astype(str).to_numpy()
    member_county = members["county"].astype(str).to_numpy()
    member_lat = members["lat"].to_numpy(dtype=np.float64)
    member_lon = members["lon"].to_numpy(dtype=np.float64)
    pair_index: dict[tuple[str, str], np.ndarray] = {}
    for i, (s, c) in enumerate(zip(member_state, member_county)):
        pair_index.setdefault((s, c), []).append(i)
    pair_index = {k: np.array(v, dtype=np.int64) for k, v in pair_index.items()}

    # roster specialties (lowercase, for matching)
    if not roster.empty:
        roster_spec = roster["specialty"].astype(str).str.lower().to_numpy()
        roster_lat = roster["lat"].to_numpy(dtype=np.float64)
        roster_lon = roster["lon"].to_numpy(dtype=np.float64)
    else:
        roster_spec = np.array([], dtype=str)
        roster_lat = np.array([], dtype=np.float64)
        roster_lon = np.array([], dtype=np.float64)

    results = []
    for state, county_dict in thresholds.items():
        for county, spec_dict in county_dict.items():
            m_idxs = pair_index.get((state, county), np.array([], dtype=np.int64))
            total = len(m_idxs)
            for specialty, miles in spec_dict.items():
                spec_key = str(specialty).lower()
                rad = miles_to_radians(float(miles))
                if total == 0:
                    results.append({
                        "state": str(state).lower(), "county": str(county).lower(),
                        "specialty": spec_key,
                        "members_with_access": 0, "total_members": 0,
                        "coverage_percentage": 0.0,
                    })
                    continue
                mask = roster_spec == spec_key
                if not mask.any():
                    results.append({
                        "state": str(state).lower(), "county": str(county).lower(),
                        "specialty": spec_key,
                        "members_with_access": 0, "total_members": total,
                        "coverage_percentage": 0.0,
                    })
                    continue
                p_lat = roster_lat[mask]
                p_lon = roster_lon[mask]
                m_lat = member_lat[m_idxs]
                m_lon = member_lon[m_idxs]
                # (M, P) haversine matrix
                d = _haversine_rad(
                    m_lat[:, None], m_lon[:, None], p_lat[None, :], p_lon[None, :]
                )
                min_d = np.min(d, axis=1)
                covered = int((min_d <= rad).sum())
                pct = round(covered / total * 100.0, 2)
                results.append({
                    "state": str(state).lower(), "county": str(county).lower(),
                    "specialty": spec_key,
                    "members_with_access": covered, "total_members": total,
                    "coverage_percentage": pct,
                })

    results.sort(key=lambda x: (x["state"], x["county"], x["specialty"]))
    return results


def access_score(
    members: pd.DataFrame,
    thresholds: dict,
    roster: pd.DataFrame,
) -> float:
    """Mean coverage percentage across all cells (the reference score)."""
    coverage = compute_coverage(members, thresholds, roster)
    if not coverage:
        return 0.0
    return sum(r["coverage_percentage"] for r in coverage) / len(coverage)


def weighted_score(
    access: float,
    roster: pd.DataFrame,
    weights: dict[str, float],
    pool_stats: dict[str, dict[str, float]],
    distance: float | None = None,
    distance_weight: float = 0.0,
) -> float:
    """Combine access (0-100) with the distance objective (0-100, closer = higher)
    and normalized column metrics.

    Access gets the remainder weight: 1.0 - distance_weight - sum(weights).
    Each weighted column is normalized to 0-100 by its pool min/max. If the
    roster is empty, the score is 0.

    This is the numpy PARITY REFERENCE — the native C++ engine owns the
    authoritative weighted formula (engine_set_objective /
    engine_score_weighted / engine_score_weighted_candidate). This function
    exists for tests only; parity is verified in tests/test_native_parity.py.
    """
    if roster.empty:
        return 0.0
    total_metric_w = sum(weights.values())
    non_access_w = total_metric_w + distance_weight
    if non_access_w <= 0.0:
        return access
    access_w = max(0.0, 1.0 - non_access_w)
    score = access_w * access
    if distance_weight > 0.0 and distance is not None:
        score += distance_weight * distance
    for col, w in weights.items():
        if col in roster.columns and col in pool_stats:
            col_mean = roster[col].mean()
            norm = normalize_to_100(col_mean, pool_stats[col]["min"], pool_stats[col]["max"])
            score += w * norm
    return score


# ── radius-normalized distance access objective (numpy reference) ──────────

def _cell_member_index_map(members):
    member_state = members["state"].astype(str).str.lower().to_numpy()
    member_county = members["county"].astype(str).str.lower().to_numpy()
    pair_index = {}
    for i, (s, c) in enumerate(zip(member_state, member_county)):
        pair_index.setdefault((s, c), []).append(i)
    return {k: np.array(v, dtype=np.int64) for k, v in pair_index.items()}


def distance_score(members, pool, thresholds, roster):
    """Radius-normalized distance access objective (0–100, higher = closer).

    Semantics (mirror the native engine): per (state, county, specialty) cell
    with members and radius r (miles):
      each member contributes max(0, 1 − d/r), where d = the member's min
      distance to any provider OF THAT SPECIALTY of a roster entity serving
      it (specialty-scoped, S4: the min over providers of the entity that
      carry the cell's specialty — never over all of the entity's providers).
      cell value = 100 × mean contribution; r ≤ 0 or no eligible entity → 0.
    scalar = mean over scored cells. The radius is the normalization bound;
    there is no singleton-roster normalization.
    """
    member_lat = members["lat"].to_numpy(dtype=np.float64)
    member_lon = members["lon"].to_numpy(dtype=np.float64)

    member_index_map = _cell_member_index_map(members)

    entities = sorted(pool["entity"].astype(str).str.lower().unique())
    entity_spec_by_name = {
        e: set(str(s).lower() for s in pool.loc[pool["entity"].str.lower() == e, "specialty"])
        for e in entities
    }
    entity_spec = {j: entity_spec_by_name[e] for j, e in enumerate(entities)}
    entity_idx = {e: i for i, e in enumerate(entities)}

    # Sentinel for "no provider of this entity reached this member": the fixed
    # placeholder. The ramp caps every value at the cell radius, so the exact
    # dataset-wide worst case is never computed — and never needed.
    placeholder = PLACEHOLDER_DISTANCE

    # S4 specialty scoping: min distance per (entity, specialty) over the
    # members of one county, computed lazily and cached. Mirrors the engine's
    # dist_for(entity, county, specialty); the old entity-level matrix fed
    # every specialty from all of an entity's providers.
    dmin_cache: dict = {}

    def dmin_es(e: str, state: str, county: str, spec: str, m_idx):
        key = (e, state, county, spec)
        if key in dmin_cache:
            return dmin_cache[key]
        g = pool[(pool["entity"].str.lower() == e)
                 & (pool["specialty"].astype(str).str.lower() == spec)]
        arr = None
        if not g.empty:
            lat = g["lat"].to_numpy(dtype=np.float64)
            lon = g["lon"].to_numpy(dtype=np.float64)
            d = _haversine_rad(
                member_lat[m_idx][:, None], member_lon[m_idx][:, None],
                lat[None, :], lon[None, :]
            ) * EARTH_RADIUS_MI
            arr = d.min(axis=1)
        dmin_cache[key] = arr
        return arr

    roster_entities = sorted(set(str(e).lower() for e in roster["entity"].astype(str))) if not roster.empty else []
    idx_list = [entity_idx[e] for e in roster_entities if e in entity_idx]

    vals = []
    for state, county_dict in thresholds.items():
        for county, spec_dict in county_dict.items():
            m_idx = member_index_map.get((str(state).lower(), str(county).lower()), np.array([], dtype=np.int64))
            if len(m_idx) == 0:
                continue
            for specialty, radius in spec_dict.items():
                spec_key = str(specialty).lower()
                r = float(radius)
                eligible = [j for j in idx_list if spec_key in entity_spec[j]]
                if not eligible or r <= 0.0:
                    vals.append(0.0)
                    continue
                per_member = np.full(len(m_idx), placeholder, dtype=np.float64)
                for j in eligible:
                    arr = dmin_es(entities[j], str(state), str(county), spec_key, m_idx)
                    if arr is not None:
                        per_member = np.minimum(per_member, arr)
                capped = np.minimum(per_member, r)
                vals.append(100.0 * (1.0 - float(capped.mean()) / r))

    if not vals:
        return 0.0
    return float(min(100.0, max(0.0, float(np.mean(vals)))))
