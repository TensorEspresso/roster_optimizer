"""Scope resolution: the networks table is the only scope source.

The app derives its scoring universe from the saved networks (this module).
With no networks saved it boots into an empty scope rather than guessing a
geography — a launch-time geography was a silent data truncation (it dropped
network 7's Washtenaw providers and network 8's entire Indiana geography).
Saving or deleting a network is the event that re-labels a running app's
scope (`web_app._rescope_to_networks`).

The engine's memory is no longer the blocker for wide scopes (S2 made masks
county-local and lazily materialized; S5 scopes providers by reach). The old
startup work-budget check and its --force-scope escape are retired.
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


def _parse_json_list(raw: Any) -> list:
    if isinstance(raw, str):
        try:
            parsed = json.loads(raw)
        except ValueError:
            parsed = [raw]
        raw = parsed if isinstance(parsed, list) else [str(parsed)]
    return list(raw or [])


def network_geography(row: sqlite3.Row | dict) -> tuple[set[str], set[str] | None]:
    """(states, counties) a network spans. counties None = every county in those
    states (the network left the county list empty)."""
    get = row.__getitem__ if not isinstance(row, dict) else row.get
    states: set[str] = set()
    # 'states' first, but a stored '[]' (legacy pre-v5 shape) is empty, not
    # authoritative: fall through to the singular `state` column.
    for key in ("states", "state"):
        try:
            raw = get(key)
        except (KeyError, IndexError):
            raw = None
        found = set()
        for s in _parse_json_list(raw):
            text = str(s).strip().lower()
            if text:
                found.add(text.split(":", 1)[0])
        if found:
            states = found
            break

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


def network_geo_pairs(row: sqlite3.Row | dict) -> tuple[set[tuple[str, str]], set[str]]:
    """(pinned (state, county) pairs, whole_states) for one network.

    A pinned county keeps its state pairing: bare county names attach to the
    primary (first) state, 'state:county' entries keep their own. A network
    with no pinned counties spans every county of every state in `whole_states`.
    Pairing matters: unioning bare states and bare counties separately and
    re-joining with AND invents phantom (state, county) combinations.
    """
    get = row.__getitem__ if not isinstance(row, dict) else row.get
    states, counties = network_geography(row)
    if counties is None:
        return set(), set(states)
    primary = sorted(states)[0] if states else ""
    pairs: set[tuple[str, str]] = set()
    for c in _parse_json_list(get("counties") if not isinstance(row, dict) else row.get("counties")):
        text = str(c).strip().lower()
        if not text:
            continue
        if ":" in text:
            st, name = text.split(":", 1)
            if st and name:
                pairs.add((st, name))
        elif primary:
            pairs.add((primary, text))
    return pairs, set()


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
    pairs, whole_states = network_geo_pairs(row)
    return {
        "states": states,
        "counties": counties,                    # None = every county in those states
        "pairs": pairs,                          # pinned (state, county) pairs
        "whole_states": whole_states,            # states with no pinned counties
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
        "pairs": sorted([list(p) for p in spec.get("pairs", ())]),
        "whole_states": sorted(spec.get("whole_states", ())),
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
    pairs: set[tuple[str, str]] = set()
    whole_states: set[str] = set()
    for row in rows:
        st, co = network_geography(row)
        states |= st
        if co is None:
            counties = None
        elif counties is not None:
            counties |= co
        row_pairs, row_whole = network_geo_pairs(row)
        pairs |= row_pairs
        whole_states |= row_whole
    if not states:
        return None
    return {
        "id": DERIVED_SCOPE_ID,
        "label": f"{label} ({len(states)} state{'s' if len(states) != 1 else ''})"
                 + ("" if counties is None else f" · {len(counties)} counties"),
        "description": "Derived from the networks table — every saved network's geography",
        "states": states,
        "counties": counties,
        # Pair-preserving view: a bare state×county cross-product would
        # invent phantom (state, county) combinations across networks.
        "pairs": pairs,
        "whole_states": whole_states,
        "enabled": True,
    }


def scope_states(scope: dict) -> list[str]:
    states = scope.get("states") or set()
    return sorted(states)


def _where(scope: dict) -> tuple[str, tuple]:
    # Pair-preserving form first: (state IN whole_states) OR (state,county) pairs.
    if "pairs" in scope or "whole_states" in scope:
        parts: list[str] = []
        params: list = []
        whole = sorted(scope.get("whole_states") or ())
        if whole:
            parts.append(f"state IN ({','.join('?' * len(whole))})")
            params.extend(whole)
        for st, co in sorted(scope.get("pairs") or ()):
            parts.append("(state = ? AND county = ?)")
            params.extend([st, co])
        if parts:
            return "(" + " OR ".join(parts) + ")", tuple(params)
        return "1=1", ()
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
