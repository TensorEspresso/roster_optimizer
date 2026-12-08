"""Scope resolution: the networks table is the only scope source.

The app derives its scoring universe from the saved networks (this module).
With no networks saved it boots into an empty scope rather than guessing a
geography — a launch-time geography was a silent data truncation (it dropped
network 7's Washtenaw providers and network 8's entire Indiana geography).
Saving or deleting a network is the event that re-labels a running app's
scope (`web_app._rescope_to_networks`).

The engine's memory is no longer the blocker for wide scopes (S2 made masks
county-local and lazily materialized), but build work still is: coverage masks
cost ~sum over cells of (providers of that cell's specialty x members of that
cell's county) haversine tests. `estimate_build_work` computes exactly that from
SQL so a scope can be refused with a number instead of swapping to death.
"""
from __future__ import annotations

import hashlib
import json
import sqlite3
from typing import Any

DERIVED_SCOPE_ID = "networks"


EMPTY_SCOPE_ID = "__no_networks__"


def empty_scope() -> dict:
    """The scope when the app has no saved networks.

    A never-matching state sentinel is deliberate: an empty `states` set means
    "no state filter" downstream, which would load the entire country. This
    yields schema-correct but empty frames, so the app still boots and serves
    listings; saving a network is what gives the app a scoring universe.
    """
    return {
        "id": EMPTY_SCOPE_ID,
        "label": "No networks saved",
        "description": "Save a network to define the scoring universe",
        "states": {EMPTY_SCOPE_ID},
        "counties": None,
        "enabled": True,
        "empty": True,
    }


def network_geography(row: sqlite3.Row | dict) -> tuple[set[str], set[str] | None]:
    """(states, counties) a network spans. counties None = every county in those
    states (the network left the county list empty)."""
    get = row.__getitem__ if not isinstance(row, dict) else row.get
    states: set[str] = set()
    raw_states: Any = None
    for key in ("states", "state"):
        try:
            raw_states = get(key)
        except (KeyError, IndexError):
            raw_states = None
        if raw_states:
            break
    if isinstance(raw_states, str):
        try:
            parsed = json.loads(raw_states)
        except ValueError:
            parsed = [raw_states]
        raw_states = parsed if isinstance(parsed, list) else [str(parsed)]
    for s in raw_states or []:
        text = str(s).strip().lower()
        if text:
            states.add(text.split(":", 1)[0])

    raw_counties = get("counties") if not isinstance(row, dict) else row.get("counties")
    counties: set[str] = set()
    if isinstance(raw_counties, str):
        try:
            parsed = json.loads(raw_counties)
        except ValueError:
            parsed = [raw_counties]
        raw_counties = parsed if isinstance(parsed, list) else [str(parsed)]
    for c in raw_counties or []:
        text = str(c).strip().lower()
        if not text:
            continue
        if ":" in text:                      # "mi:wayne" -> state + county
            states.add(text.split(":", 1)[0])
            counties.add(text.split(":", 1)[1])
        else:
            counties.add(text)
    return states, (counties or None)


def network_scope_spec(row: sqlite3.Row | dict) -> dict:
    """One canonical view of a network's scope, safe to hash (D2/S2/S6).

    Accepts either county spelling on input ('mi:wayne' or bare 'wayne') and
    always emits the canonical one: states authoritative, counties bare lowercase
    (matching cells.county / members.county), radius fields reduced to the mode
    that actually uses them.
    """
    states, counties = network_geography(row)
    get = (row.get if isinstance(row, dict) else row.__getitem__)
    specialties = set()
    raw_spec = get("specialties")
    if isinstance(raw_spec, str):
        try:
            raw_spec = json.loads(raw_spec)
        except ValueError:
            raw_spec = [raw_spec] if raw_spec else []
    for s in raw_spec or []:
        text = str(s).strip().lower()
        if text:
            specialties.add(text)
    mode = str(get("radius_mode") or "global").strip().lower()
    if mode not in ("global", "county_type"):
        mode = "global"
    radius_mi = get("radius_mi") if mode == "global" else None
    radii: dict[str, float] = {}
    if mode == "county_type":
        try:
            raw_radii = get("radii")
        except (IndexError, KeyError):            # pre-v6 database without the column
            raw_radii = None
        if isinstance(raw_radii, str):
            try:
                raw_radii = json.loads(raw_radii)
            except ValueError:
                raw_radii = {}
        for t, v in (raw_radii or {}).items():
            try:
                radii[str(t).strip().lower()] = float(v)
            except (TypeError, ValueError):
                continue
    return {
        "states": states,
        "counties": counties,                    # None = every county in those states
        "specialties": specialties,              # empty set = all in dataset
        "radius_mode": mode,
        "radius_mi": (float(radius_mi) if radius_mi not in (None, "") else None),
        "radii": dict(sorted(radii.items())),    # county-type miles; {} for other modes
    }


def scope_hash(spec: dict) -> str:
    """Stable hash of a network_scope_spec: equal scopes hash equal regardless of
    the county spelling or list order the network happened to store."""
    payload = json.dumps({
        "states": sorted(spec["states"]),
        "counties": (sorted(spec["counties"]) if spec["counties"] is not None else None),
        "specialties": sorted(spec["specialties"]),
        "radius_mode": spec["radius_mode"],
        "radius_mi": spec["radius_mi"],
        "radii": spec.get("radii") or {},
    }, sort_keys=True)
    return hashlib.sha256(payload.encode()).hexdigest()[:16]


def derive_scope_from_networks(conn: sqlite3.Connection, label: str = "Saved networks") -> dict | None:
    """A scope covering every saved network. Counties are opened up (None) when
    any network does not pin them, because a county filter would otherwise drop
    that network's geography entirely."""
    try:
        rows = conn.execute("SELECT states, state, counties FROM networks").fetchall()
    except sqlite3.Error:
        return None
    if not rows:
        return None
    states: set[str] = set()
    counties: set[str] | None = set()
    for row in rows:
        st, co = network_geography(row)
        states |= st
        if co is None:
            counties = None
        elif counties is not None:
            counties |= co
    if not states:
        return None
    return {
        "id": DERIVED_SCOPE_ID,
        "label": f"{label} ({len(states)} state{'s' if len(states) != 1 else ''})"
                 + ("" if counties is None else f" · {len(counties)} counties"),
        "description": "Derived from the networks table — every saved network's geography",
        "states": states,
        "counties": counties,
        "enabled": True,
    }


def estimate_build_work(conn: sqlite3.Connection, scope: dict) -> dict:
    """Exact haversine work for coverage-mask construction, plus the size of the
    store the pre-S2 dense engine would have needed (kept for comparison)."""
    where, params = _where(scope)
    q = lambda sql, p=(): conn.execute(sql, p).fetchone()[0]  # noqa: E731
    providers = q(f"SELECT COUNT(*) FROM providers WHERE {where}", params)
    members = q(f"SELECT COUNT(*) FROM members WHERE {where}", params)
    entities = q(f"SELECT COUNT(DISTINCT entity_id) FROM providers WHERE {where}", params)
    cells = q(f"SELECT COUNT(*) FROM cells WHERE {where}", params)

    # coverage masks: per cell, providers of that cell's specialty in that cell's
    # state x members of that cell's county (the county-bbox pass' haversine work)
    coverage = 0
    distance = 0
    members_by_county = {(r[0], r[1]): r[2] for r in conn.execute(
        f"SELECT state, county, COUNT(*) FROM members WHERE {where} GROUP BY 1,2", params)}
    providers_by_spec = {(r[0], r[1]): r[2] for r in conn.execute(
        f"SELECT state, specialty, COUNT(*) FROM providers WHERE {where} GROUP BY 1,2", params)}
    providers_by_state = {r[0]: r[1] for r in conn.execute(
        f"SELECT state, COUNT(*) FROM providers WHERE {where} GROUP BY 1", params)}
    counties_in_scope = {(r[0], r[1]) for r in conn.execute(
        f"SELECT DISTINCT state, county FROM cells WHERE {where}", params)}
    for (state, county) in counties_in_scope:
        # distance: per (entity, county) the engine walks that entity's providers x
        # the county's members; summed over entities that is providers x members.
        distance += members_by_county.get((state, county), 0) * providers_by_state.get(state, 0)
    for (state, county, specialty) in conn.execute(
            f"SELECT state, county, specialty FROM cells WHERE {where}", params):
        coverage += (members_by_county.get((state, county), 0)
                     * providers_by_spec.get((state, specialty), 0))
    dense_mask_bytes = entities * cells * ((members + 63) // 64) * 8
    dense_dist_bytes = entities * members * 8
    return {
        "providers": providers, "members": members, "entities": entities, "cells": cells,
        "coverage_haversine_pairs": coverage,
        "distance_haversine_pairs": distance,
        "dense_mask_store_bytes": dense_mask_bytes,
        "dense_dist_store_bytes": dense_dist_bytes,
    }


def scope_states(scope: dict) -> list[str]:
    states = scope.get("states") or set()
    return sorted(states)


def _where(scope: dict) -> tuple[str, tuple]:
    clauses, params = ["1=1"], []
    states = scope_states(scope)
    if states:
        clauses.append(f"state IN ({','.join('?' * len(states))})")
        params.extend(states)
    counties = scope.get("counties")
    if counties:
        clauses.append(f"county IN ({','.join('?' * len(counties))})")
        params.extend(sorted(counties))
    return " AND ".join(clauses), tuple(params)
