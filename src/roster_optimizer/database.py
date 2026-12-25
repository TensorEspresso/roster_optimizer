"""Load optimizer inputs from a SQLite database.

``load_all`` returns the ``(pool, members, thresholds, initial_roster)``
tuple the app consumes. ``tools/build_database.py`` builds the database from
the seeded synthetic dataset — no CSVs anywhere.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pandas as pd


def _connect(db_path: str | Path) -> sqlite3.Connection:
    path = Path(db_path)
    if not path.exists():
        raise FileNotFoundError(
            f"Database not found: {path} — build it first: python tools/build_database.py ..."
        )
    conn = sqlite3.connect(str(path))
    tables = {
        row[0]
        for row in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
        )
    }
    missing = {"entities", "providers", "members", "cells", "weights", "roster"} - tables
    if missing:
        conn.close()
        raise ValueError(
            f"Database {path} is missing required tables: {sorted(missing)} — "
            f"rebuild it with tools/build_database.py"
        )
    return conn


def _scope_where(scope: dict | None):
    """Return (where_clause, params) filtering on state/county columns.

    Pair-preserving scopes ("pairs" / "whole_states") match exactly the
    (state, county) combinations the networks pin, plus whole states. The
    legacy states+counties form re-joins with AND and must only be used for
    single-state scopes, where the cross-product is exact.
    """
    if scope is None:
        return "", ()
    if "pairs" in scope or "whole_states" in scope:
        parts, params = [], []
        whole = sorted(scope.get("whole_states") or ())
        if whole:
            parts.append(f"state IN ({','.join('?' * len(whole))})")
            params.extend(whole)
        for st, co in sorted(scope.get("pairs") or ()):
            parts.append("(state = ? AND county = ?)")
            params.extend([st, co])
        if not parts:
            return "", ()
        return "WHERE (" + " OR ".join(parts) + ")", tuple(params)
    clauses, params = [], []
    states = scope.get("states")
    counties = scope.get("counties")
    if states:
        clauses.append(f"state IN ({','.join('?' * len(states))})")
        params.extend(sorted(states))
    if counties:
        clauses.append(f"county IN ({','.join('?' * len(counties))})")
        params.extend(sorted(counties))
    if not clauses:
        return "", ()
    return "WHERE " + " AND ".join(clauses), tuple(params)


def load_pool(conn: sqlite3.Connection) -> pd.DataFrame:
    """Load provider rows (canonical columns), ordered by provider id.

    S5: providers are never stripped geographically. Cells and members stay
    scoped by geography; the engine scopes providers by reach through the
    build-time reach index (4.2 scoping rule).
    """
    return pd.read_sql_query(
        """
        SELECT p.id AS id, e.name AS entity, p.specialty AS specialty, p.lat AS lat, p.lon AS lon,
               p.state AS state, p.county AS county, p.effectiveness AS effectiveness,
               p.efficiency AS efficiency
        FROM providers p
        JOIN entities e ON e.id = p.entity_id
        ORDER BY p.id
        """,
        conn,
    )


def load_members(conn: sqlite3.Connection, scope: dict | None = None) -> pd.DataFrame:
    """Load member rows, ordered by member id."""
    where, params = _scope_where(scope)
    return pd.read_sql_query(
        "SELECT id AS id, state AS state, county AS county, lat AS lat, lon AS lon FROM members " + where + " ORDER BY id",
        conn,
        params=params,
    )


def load_thresholds(conn: sqlite3.Connection, scope: dict | None = None) -> dict:
    """Rebuild the nested {state: {county: {specialty: radius_mi}}} mapping."""
    where, params = _scope_where(scope)
    rows = conn.execute(
        "SELECT state, county, specialty, radius_mi FROM cells " + where + " ORDER BY state, county, specialty",
        params,
    ).fetchall()
    thresholds: dict = {}
    for state, county, specialty, radius in rows:
        thresholds.setdefault(state, {}).setdefault(county, {})[specialty] = float(radius)
    return thresholds


def load_weights(conn: sqlite3.Connection) -> dict:
    """Load metric weights from the weights table."""
    rows = conn.execute("SELECT metric, value FROM weights").fetchall()
    return {metric: float(value) for metric, value in rows}


def load_roster(conn: sqlite3.Connection, session: str = "default") -> pd.DataFrame:
    """Load the live roster rows (default session) as provider rows."""
    return pd.read_sql_query(
        """
        SELECT p.id AS id, e.name AS entity, p.specialty AS specialty, p.lat AS lat, p.lon AS lon,
               p.state AS state, p.county AS county, p.effectiveness AS effectiveness,
               p.efficiency AS efficiency
        FROM providers p
        JOIN entities e ON e.id = p.entity_id
        WHERE p.entity_id IN (SELECT entity_id FROM roster WHERE session = ?)
        ORDER BY p.id
        """,
        conn,
        params=(session,),
    )


def load_all(db_path: str | Path, scope: dict | None = None):
    """Load everything the CLI/UI consume, mirroring data.load_all.

    ``scope`` optionally restricts the load to a geography (see geography.py).
    Returns (pool, members, thresholds, initial_roster). Members and
    thresholds are scope-filtered; pool is national (S5: providers are scoped
    by reach inside the engine, not by geography).
    """
    conn = _connect(db_path)
    try:
        pool = load_pool(conn)
        members = load_members(conn, scope)
        thresholds = load_thresholds(conn, scope)
        initial_roster = load_roster(conn)
    finally:
        conn.close()

    # Filter the initial roster to the scope (drop seeded entities outside it)
    if scope is not None and len(initial_roster) > 0:
        if "pairs" in scope or "whole_states" in scope:
            whole = set(scope.get("whole_states") or ())
            pairs = set(scope.get("pairs") or ())
            mask = initial_roster["state"].astype(str).str.lower().isin(whole)
            if pairs:
                pair_mask = pd.Series(False, index=initial_roster.index)
                for st, co in pairs:
                    pair_mask |= ((initial_roster["state"].astype(str).str.lower() == st)
                                  & (initial_roster["county"].astype(str).str.lower() == co))
                mask = mask | pair_mask
            initial_roster = initial_roster[mask].reset_index(drop=True)
        else:
            states = scope.get("states")
            counties = scope.get("counties")
            mask = pd.Series(True, index=initial_roster.index)
            if states:
                mask &= initial_roster["state"].isin(sorted(states))
            if counties:
                mask &= initial_roster["county"].isin(sorted(counties))
            initial_roster = initial_roster[mask].reset_index(drop=True)

    # Filter members to the service area defined by thresholds (same rule as data.load_all)
    if scope is None and len(members) > 0:
        service_area = {
            (state.lower(), county.lower())
            for state, counties in thresholds.items()
            for county in counties
        }
        mask = pd.Series(False, index=members.index)
        for state, county in service_area:
            mask |= (members["state"] == state) & (members["county"] == county)
        before = len(members)
        members = members[mask].reset_index(drop=True)
        if before - len(members) > 0:
            print(f"  Filtered members: {before} -> {len(members)} (dropped {before - len(members)} outside service area)")

    pool_counties = pool["county"].nunique() if "county" in pool.columns else 0
    print(f"  Pool: {len(pool)} providers, {pool['entity'].nunique()} entities, "
          f"{pool['specialty'].nunique()} specialties, {pool_counties} counties")
    print(f"  Members: {len(members)} across {members['county'].nunique()} counties")
    print(f"  Initial roster: {len(initial_roster)} providers, {initial_roster['entity'].nunique()} entities")
    total_cells = sum(len(specs) for counties in thresholds.values() for specs in counties.values())
    print(f"  Cells: {total_cells} across {len(thresholds)} states")

    return pool, members, thresholds, initial_roster


def load_weights_from(db_path: str | Path) -> dict:
    """Load metric weights from the database."""
    conn = _connect(db_path)
    try:
        return load_weights(conn)
    finally:
        conn.close()


def load_payer_roster(db_path: str | Path, session: str = "default") -> pd.DataFrame:
    """Load the payer-level roster: the contracted entities + their LOB tags.

    Returns one row per roster entity (from the roster table), with:
      entity_id, name, lobs (parsed list), state, counties (sorted unique),
      specialties (sorted unique), providers
    """
    import json

    conn = _connect(db_path)
    try:
        rows = conn.execute(
            """
            SELECT e.id AS entity_id, e.name AS name, e.lobs AS lobs,
                   p.state AS state, p.county AS county, p.specialty AS specialty
            FROM entities e
            JOIN roster r ON r.entity_id = e.id AND r.session = ?
            JOIN providers p ON p.entity_id = e.id
            ORDER BY e.name
            """,
            (session,),
        ).fetchall()
    finally:
        conn.close()

    by_id: dict = {}
    for entity_id, name, lobs_json, state, county, specialty in rows:
        try:
            lobs = json.loads(lobs_json or "[]")
        except json.JSONDecodeError:
            lobs = []
        rec = by_id.setdefault((entity_id, name), {
            "entity_id": entity_id, "name": name, "lobs": lobs,
            "state": state, "counties": set(), "specialties": set(),
            "providers": 0,
        })
        rec["counties"].add(county)
        rec["specialties"].add(specialty)
        rec["providers"] += 1

    data = [{
        "entity_id": v["entity_id"], "name": v["name"], "lobs": v["lobs"],
        "state": v["state"], "counties": sorted(v["counties"]),
        "specialties": sorted(v["specialties"]), "providers": v["providers"],
    } for (_, _), v in sorted(by_id.items(), key=lambda item: item[1]["name"])]

    return pd.DataFrame(data, columns=["entity_id", "name", "lobs", "state", "counties", "specialties", "providers"])
