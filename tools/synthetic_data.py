#!/usr/bin/env python3
"""Seeded synthetic dataset generator (in-memory).

The data is synthetic and lives only in SQLite — this module produces it as
in-memory DataFrames/dicts; nothing is written to disk.

Two layouts, selected with the ``layout`` argument:

  - ``se_michigan`` — the fast original demo (3 counties: wayne, oakland, macomb).
    Used by parity tests and quick smoke runs.
  - ``national``    — nationwide demo layout: 12 states x ~20 counties (~236
    counties), ~80K members, ~13K entities, ~100K providers. Counties are
    synthetic (clearly labelled ``<state>_dist_NN``) spread around approximate
    state centroids, with a population-like per-county weight so members and
    providers stratify the way real markets do. Used by the real demo DB.
"""

from __future__ import annotations

import random

import pandas as pd

SPECIALTIES = [
    "family practice", "internal medicine", "general practice",
    "cardiology", "orthopedic surgery", "psychiatry",
    "gynecology, ob/gyn", "neurology", "dermatology",
    "pulmonology", "endocrinology",
]

THRESHOLD_RADII_MI = {
    "family practice": 10.0,
    "internal medicine": 10.0,
    "general practice": 15.0,
    "cardiology": 20.0,
    "orthopedic surgery": 20.0,
    "psychiatry": 15.0,
    "gynecology, ob/gyn": 20.0,
    "neurology": 25.0,
    "dermatology": 20.0,
    "pulmonology": 25.0,
    "endocrinology": 25.0,
}

# Probability weights per specialty (roughly 70% family/internal/general)
SPECIALTY_WEIGHTS = {
    "family practice": 18, "internal medicine": 18, "general practice": 12,
    "cardiology": 8, "orthopedic surgery": 5, "psychiatry": 4,
    "gynecology, ob/gyn": 6, "neurology": 4, "dermatology": 3,
    "pulmonology": 4, "endocrinology": 5,
}

# Default objective weights seeded into the DB's weights table
DEFAULT_WEIGHTS = {"efficiency": 0.15, "effectiveness": 0.15}

# -- SE-Michigan layout (the original demo) --------------------------------------
SE_MICHIGAN_COUNTIES = {
    "wayne": (42.322, -83.100),
    "oakland": (42.390, -83.150),
    "macomb": (42.530, -83.060),
}

# -- Nationwide layout -----------------------------------------------------------
# (state_code, lat, lon, spread_deg, n_counties) — approximate state centroids,
# spread is the half-extent of the synthetic county field around the centroid.
# Counties are synthetic (named "<state>_dist_NN") — this is a demo, not a real market.
NATIONAL_STATES = [
    ("mi", 43.9, -84.5, 2.4, 19),
    ("oh", 40.4, -82.8, 1.9, 20),
    ("in", 39.9, -86.2, 2.0, 20),
    ("wi", 44.3, -89.6, 2.0, 20),
    ("mn", 46.3, -94.2, 2.3, 22),
    ("ia", 42.0, -93.6, 2.0, 20),
    ("il", 40.0, -89.2, 2.1, 20),
    ("mo", 38.6, -92.8, 1.9, 18),
    ("tn", 35.9, -86.3, 1.5, 16),
    ("ky", 37.6, -84.6, 1.5, 16),
    ("wv", 39.0, -80.7, 1.3, 12),
    ("ga", 32.6, -83.4, 1.7, 16),
]


def pick_specialty(rng: random.Random) -> str:
    keys = list(SPECIALTY_WEIGHTS)
    weights = [SPECIALTY_WEIGHTS[k] for k in keys]
    return rng.choices(keys, weights=weights, k=1)[0]


def _se_michigan_layout(rng: random.Random, n_counties_hint: int | None):
    return {"mi": [(name, lat, lon) for name, (lat, lon) in SE_MICHIGAN_COUNTIES.items()]}


def _national_layout(rng: random.Random, n_counties_hint: int | None):
    counties: dict[str, list[tuple[str, float, float]]] = {}
    for state, slat, slon, spread, n in NATIONAL_STATES:
        names = []
        if state == "mi":
            # SE-Michigan scope keeps the three real, named-county demo counties.
            for name, (lat, lon) in SE_MICHIGAN_COUNTIES.items():
                names.append((name, lat, lon))
        for k in range(n):
            plat = slat + rng.uniform(-spread, spread)
            plon = slon + rng.uniform(-spread, spread)
            names.append((f"{state}_dist_{k:02d}", plat, plon))
        counties[state] = names
    return counties


def generate(seed: int = 42, n_entities: int = 150, n_members: int = 1000,
             layout: str = "se_michigan") -> dict:
    """Generate the synthetic dataset in memory.

    Returns a dict with:
      pool      — DataFrame (id, entity, specialty, lat, lon, state, county, effectiveness, efficiency)
      members   — DataFrame (id, state, county, lat, lon)
      thresholds— {state: {county: {specialty: radius_mi}}}
      weights   — {metric: weight}
    """
    rng = random.Random(seed)

    county_by_state = _national_layout(rng, None) if layout == "national" else _se_michigan_layout(rng, None)

    # Flatten to (state, county, lat, lon) entries
    all_counties = [(state, name, lat, lon) for state, lst in county_by_state.items() for (name, lat, lon) in lst]
    flat_names = [c[1] for c in all_counties]

    # Per-county population-like weight (lognormal-ish, clipped)
    county_weight = {}
    for _state, name, _, _ in all_counties:
        w = 1.0 + max(0.0, rng.gauss(0.0, 0.9))
        county_weight[name] = w
    total_weight = sum(county_weight.values())

    # -- thresholds (same radius table per county, jittered ±1 mi) ---
    thresholds: dict[str, dict[str, dict[str, float]]] = {}
    for state, name, _, _ in all_counties:
        county_specs = {}
        for specialty in SPECIALTIES:
            base = THRESHOLD_RADII_MI[specialty]
            county_specs[specialty] = round(base + rng.uniform(-1.0, 1.0), 2)
        thresholds.setdefault(state, {})[name] = county_specs

    # -- entities + providers -----------------------------------------
    providers = []
    # Allocate each entity to a county proportional to the county weight
    for i in range(n_entities):
        county = rng.choices(flat_names, weights=[county_weight[n] for n in flat_names], k=1)[0]
        state = next(s for s, lst in county_by_state.items() if any(n == county for n, _, _ in lst))
        base_lat, base_lon = next((lat, lon) for s, names in county_by_state.items() for (n, lat, lon) in names if n == county)
        specialty = pick_specialty(rng)
        n_providers = rng.randint(5, 15)
        entity_name = f"entity_{i:04d}_{county}_{specialty.replace(' ', '_').split(',')[0]}"
        center_lat = base_lat + rng.gauss(0.0, 0.08)
        center_lon = base_lon + rng.gauss(0.0, 0.08)
        for _ in range(n_providers):
            plat = center_lat + rng.gauss(0.0, 0.05)
            plon = center_lon + rng.gauss(0.0, 0.05)
            providers.append({
                "id": len(providers),
                "entity": entity_name,
                "specialty": specialty,
                "lat": plat,
                "lon": plon,
                "state": state,
                "county": county,
                "effectiveness": rng.randint(1, 5),
                "efficiency": rng.randint(1, 5),
            })

    pool = pd.DataFrame(providers)

    # -- members (population-weighted) ---------------------------------
    members = []
    member_county_seq = [name for name in flat_names for _ in range(int(round(county_weight[name] / total_weight * n_members)))]
    # Normalize to exactly n_members by adjusting the largest bucket
    while len(member_county_seq) < n_members:
        member_county_seq.append(flat_names[rng.randrange(len(flat_names))])
    member_county_seq = member_county_seq[:n_members]
    rng.shuffle(member_county_seq)

    for i, county in enumerate(member_county_seq):
        state = next(s for s, lst in county_by_state.items() if any(n == county for n, _, _ in lst))
        base_lat, base_lon = next((lat, lon) for s, names in county_by_state.items() for (n, lat, lon) in names if n == county)
        plat = base_lat + rng.gauss(0.0, 0.10)
        plon = base_lon + rng.gauss(0.0, 0.10)
        members.append({
            "id": i,
            "state": state,
            "county": county,
            "lat": plat,
            "lon": plon,
        })

    mdf = pd.DataFrame(members)

    return {
        "pool": pool,
        "members": mdf,
        "thresholds": thresholds,
        "weights": dict(DEFAULT_WEIGHTS),
    }
