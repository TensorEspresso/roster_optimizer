"""SQLite schema for the roster optimizer.

One canonical store for the optimizer inputs: providers, members, cells
(thresholds), weights, roster (live roster), runs and a build fingerprint.
The app reads from it via :mod:`roster_optimizer.database`;
``tools/build_database.py`` builds it from the seeded synthetic dataset
(rebuild-safe, idempotent — tables are dropped and recreated on every build).
"""

from __future__ import annotations

import json

SCHEMA_VERSION = 11

SCHEMA = """
CREATE TABLE IF NOT EXISTS entities (
    id      INTEGER PRIMARY KEY,
    name    TEXT UNIQUE NOT NULL,
    lobs    TEXT NOT NULL DEFAULT '[]',
    kind    TEXT NOT NULL DEFAULT 'synthetic',   -- 'org' | 'solo' | 'synthetic' (schema v3)
    npi_org INTEGER                              -- org NPI for kind='org' (schema v3)
);

CREATE TABLE IF NOT EXISTS providers (
    id             INTEGER PRIMARY KEY,
    entity_id      INTEGER NOT NULL REFERENCES entities(id),
    specialty      TEXT NOT NULL,
    state          TEXT,
    county         TEXT,
    lat            REAL NOT NULL,
    lon            REAL NOT NULL,
    effectiveness  REAL,
    efficiency     REAL,
    npi            INTEGER,                        -- practitioner NPI (schema v3)
    location_confidence TEXT                        -- 'site' | 'zip_centroid' (schema v3)
);

CREATE TABLE IF NOT EXISTS members (
    id      INTEGER PRIMARY KEY,
    state   TEXT NOT NULL,
    county  TEXT NOT NULL,
    lat     REAL NOT NULL,
    lon     REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS cells (
    state     TEXT NOT NULL,
    county    TEXT NOT NULL,
    specialty TEXT NOT NULL,
    radius_mi REAL NOT NULL,
    PRIMARY KEY (state, county, specialty)
);

-- County -> county-type map (v10): 'urban' | 'suburban' | 'rural'. Built from the
-- QHP population sample (county_class: C -> urban, M/I -> suburban, R/L -> rural) —
-- the same mapping the build applies to the cells radii. Spelling matches
-- members/cells (lowercase state + county). tools/import_county_types.py populates
-- an existing database; tools/build_real_database.py populates it on build.
CREATE TABLE IF NOT EXISTS counties (
    state       TEXT NOT NULL,
    county      TEXT NOT NULL,
    county_type TEXT NOT NULL,
    PRIMARY KEY (state, county)
);

CREATE TABLE IF NOT EXISTS weights (
    metric TEXT PRIMARY KEY,
    value  REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS roster (
    entity_id INTEGER NOT NULL REFERENCES entities(id),
    session   TEXT NOT NULL DEFAULT 'default',
    role      TEXT NOT NULL DEFAULT 'member',
    PRIMARY KEY (entity_id, session)
);

CREATE TABLE IF NOT EXISTS runs (
    id         INTEGER PRIMARY KEY,
    config     TEXT,
    score      REAL,
    created_at TEXT
);

CREATE TABLE IF NOT EXISTS networks (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    session      TEXT NOT NULL DEFAULT 'default',
    name         TEXT NOT NULL,
    state        TEXT NOT NULL,                          -- primary state ('mi')
    states       TEXT NOT NULL DEFAULT '[]',             -- AUTHORITATIVE: JSON list of states (v5); [] = just state
    counties     TEXT NOT NULL DEFAULT '[]',             -- AUTHORITATIVE: JSON list of BARE lowercase county names (v9); [] = all in state(s)
    specialties  TEXT NOT NULL DEFAULT '[]',             -- JSON list; [] = all in dataset
    lobs         TEXT NOT NULL DEFAULT '[]',             -- JSON list of target LOBs
    suite_weight REAL NOT NULL DEFAULT 1.0,
    weights      TEXT NOT NULL DEFAULT '{}',             -- JSON {'distance': r, 'columns': {...}}
    radius_mode  TEXT NOT NULL DEFAULT 'global',         -- 'global' | 'county_type' (v10; 'dataset'/'specialty' retired)
    radius_mi    REAL,                                   -- used when radius_mode='global'
    radii        TEXT NOT NULL DEFAULT '{}',             -- JSON {county_type: miles} when radius_mode='county_type' (v10; v6 stored {specialty: miles})
    created_at   TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS build_info (
    key   TEXT PRIMARY KEY,
    value TEXT
);

-- Entities contracted INTO a specific network (v7). Distinct from `roster`,
-- which is the payer's whole contracted set: a network is a slice of it.
CREATE TABLE IF NOT EXISTS network_entities (
    network_id INTEGER NOT NULL REFERENCES networks(id),
    entity_id  INTEGER NOT NULL REFERENCES entities(id),
    added_at   TEXT NOT NULL DEFAULT (datetime('now')),
    PRIMARY KEY (network_id, entity_id)
);

-- Stored per-network score: computed on demand (membership change or an explicit
-- rescore), never on every page load. membership_hash lets the UI flag staleness.
CREATE TABLE IF NOT EXISTS network_scores (
    network_id      INTEGER PRIMARY KEY REFERENCES networks(id),
    scored_at       TEXT NOT NULL,
    membership_hash TEXT NOT NULL,
    entities        INTEGER NOT NULL DEFAULT 0,
    provider_rows   INTEGER NOT NULL DEFAULT 0,
    members         INTEGER NOT NULL DEFAULT 0,
    cells           INTEGER NOT NULL DEFAULT 0,
    adequacy        REAL,
    access          REAL,
    weighted        REAL,
    radius_mode     TEXT,
    radius_text     TEXT,
    detail          TEXT
);

-- Per-entity service facts inside one network, computed during the rescore pass
-- (v8). "Servicing providers" = the entity's provider records inside the
-- network's geography + specialty scope that are within the radius in force of
-- at least one member of the network. "Members served" = distinct network
-- members within that radius of at least one of the entity's records. Both are
-- stored with the id sets so the UI can union across networks without
-- double-counting an entity that belongs to several.
CREATE TABLE IF NOT EXISTS network_entity_service (
    network_id          INTEGER NOT NULL REFERENCES networks(id),
    entity_id           INTEGER NOT NULL REFERENCES entities(id),
    scope_rows          INTEGER NOT NULL DEFAULT 0,
    servicing_providers INTEGER NOT NULL DEFAULT 0,
    members_served      INTEGER NOT NULL DEFAULT 0,
    members_total       INTEGER NOT NULL DEFAULT 0,
    detail              TEXT,
    scored_at           TEXT NOT NULL DEFAULT (datetime('now')),
    membership_hash     TEXT NOT NULL,
    PRIMARY KEY (network_id, entity_id)
);

CREATE INDEX IF NOT EXISTS idx_nes_entity ON network_entity_service(entity_id);
CREATE INDEX IF NOT EXISTS idx_providers_entity_id  ON providers(entity_id);
CREATE INDEX IF NOT EXISTS idx_providers_specialty  ON providers(specialty);
CREATE INDEX IF NOT EXISTS idx_providers_state_county ON providers(state, county);
CREATE INDEX IF NOT EXISTS idx_members_state_county  ON members(state, county);
-- Case-insensitive entity-name lookups (add/remove/set_lobs/membership): the
-- UNIQUE index on name is case-sensitive, so lower(name) = lower(?) full-scanned
-- entities (~67 ms on the national table). This expression index makes it a
-- SEARCH. Build is one-time (~0.3 s on 265k entities).
CREATE INDEX IF NOT EXISTS idx_entities_lower_name ON entities(lower(name));
-- Covering index for the Universe listing: the head query groups providers by
-- entity and reads specialty/state/county for the page detail, so one index
-- scan answers both without touching the table (unfiltered head 1.09 s -> 0.18 s
-- on the national DB; build ~1 s).
CREATE INDEX IF NOT EXISTS idx_providers_entity_cover ON providers(entity_id, specialty, state, county);

-- Durable optimizer proposals (v11). A finished search is recorded here so a
-- page reload OR a server restart re-attaches to the last un-applied plan.
-- `payload` is the JSON proposal the UI renders and the apply writer consumes;
-- `inputs_hash` fingerprints the inputs the plan was computed from (database
-- identity, contracted roster, network definitions, search params) so a plan
-- whose inputs have since changed is flagged stale and refused on apply.
-- Status: proposed -> applied (sole writers) or superseded (a newer proposal
-- for the same kind/network arrived). `params` is the JSON search parameters
-- the hash was computed with, so staleness can be re-evaluated on read/apply.
CREATE TABLE IF NOT EXISTS proposals (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    kind        TEXT NOT NULL,               -- 'suite' | 'network'
    network_id  INTEGER,                     -- network kind only; NULL for suite
    run_id      TEXT,                        -- suite run id (continuation key)
    payload     TEXT NOT NULL,               -- JSON proposal
    inputs_hash TEXT NOT NULL,
    params      TEXT NOT NULL DEFAULT '{}',  -- JSON search parameters
    status      TEXT NOT NULL DEFAULT 'proposed',  -- proposed | applied | superseded
    parent_id   INTEGER,                     -- continuation parent proposal id
    created_at  TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS idx_proposals_kind_status
    ON proposals(kind, status, id);
"""

TABLES = (
    "entities",
    "providers",
    "members",
    "cells",
    "counties",
    "weights",
    "roster",
    "networks",
    "network_entities",
    "network_scores",
    "network_entity_service",
    "runs",
    "proposals",
    "build_info",
)


def normalize_network_scopes(conn) -> int:
    """v9 (D2): one authoritative spelling per network scope field.

    `counties` moves from 'state:county' to the BARE lowercase county name, which
    is how cells.county and members.county are spelled — so the reach SQL and any
    scope hash compare like-for-like instead of depending on a prefix convention.
    The state part of a prefixed value is folded into `states` (authoritative).
    `state` is kept only as a derived convenience (first sorted state) so older
    readers keep working; it must never be the source of truth.

    Radius storage is canonical per mode (D2): 'global' keeps the value in
    `radius_mi` and an empty `radii` map; 'county_type' keeps the map in `radii`
    and a NULL `radius_mi`. Exactly one column carries the radius, so the scope
    hash never sees two spellings of the same rule. Legacy modes are left alone.

    Idempotent: rows already canonical are not rewritten. Returns rows changed.
    """
    try:
        rows = conn.execute(
            "SELECT id, state, states, counties, radius_mode, radius_mi, radii FROM networks"
        ).fetchall()
    except Exception:                        # table absent on a partial database
        return 0
    changed = 0
    for rid, legacy_state, states_json, counties_json, mode, radius_mi, radii_json in rows:
        try:
            states = [str(s).strip().lower() for s in json.loads(states_json or "[]") if str(s).strip()]
        except ValueError:
            states = []
        if legacy_state:
            states.append(str(legacy_state).strip().lower())
        if not states:
            continue
        try:
            raw_counties = json.loads(counties_json or "[]")
        except ValueError:
            raw_counties = []
        parsed: list[tuple[str | None, str]] = []
        for c in raw_counties:
            text = str(c).strip().lower()
            if not text:
                continue
            if ":" in text:                  # fold the prefix into states
                st, name = text.split(":", 1)
                if st and st not in states:
                    states.append(st)
                parsed.append((st or None, name))
            else:
                parsed.append((None, text))
        states_sorted = sorted(set(states))
        # Single state: bare names (D2). Multi-state: keep 'state:county'
        # prefixes — bare names lose the pairing and re-attach to the
        # primary state on read.
        if len(states_sorted) <= 1:
            counties_sorted = sorted({name for _, name in parsed if name})
        else:
            counties_sorted = sorted({f"{st or states_sorted[0]}:{name}"
                                      for st, name in parsed if name})
        # Radius canonicalization (D2): one column per mode carries the rule.
        mode_text = str(mode or "global").strip().lower()
        new_radius_mi = radius_mi
        new_radii_json = radii_json
        if mode_text == "county_type":
            if radius_mi is not None:
                new_radius_mi = None
        elif mode_text == "global":
            try:
                stale_radii = json.loads(radii_json or "{}")
            except ValueError:
                stale_radii = None
            if stale_radii:
                new_radii_json = "{}"
        # Idempotence test on parsed values, not raw strings: a row already in
        # canonical form (bare counties, states populated, state == first state,
        # one radius column per mode) must not be rewritten on every startup.
        try:
            raw_states = sorted({str(s).strip().lower() for s in json.loads(states_json or "[]") if str(s).strip()})
        except ValueError:
            raw_states = []
        try:
            raw_counties = sorted({str(c).strip().lower() for c in json.loads(counties_json or "[]") if str(c).strip()})
        except ValueError:
            raw_counties = []
        if (raw_states != states_sorted or raw_counties != counties_sorted
                or states_sorted[0] != (legacy_state or "")
                or new_radius_mi != radius_mi or new_radii_json != radii_json):
            conn.execute(
                "UPDATE networks SET state = ?, states = ?, counties = ?, radius_mi = ?, radii = ? WHERE id = ?",
                (states_sorted[0], json.dumps(states_sorted), json.dumps(counties_sorted),
                 new_radius_mi, new_radii_json, rid))
            changed += 1
    conn.commit()
    return changed


def create_schema(conn) -> None:
    """Create every table and index (idempotent)."""
    conn.executescript(SCHEMA)
    # v5 additive migration: multi-state networks on pre-v5 databases.
    cols = {r[1] for r in conn.execute("PRAGMA table_info(networks)")}
    if "states" not in cols:
        conn.execute("ALTER TABLE networks ADD COLUMN states TEXT NOT NULL DEFAULT '[]'")
    # v6 additive migration: per-specialty network radii on pre-v6 databases.
    if "radii" not in cols:
        conn.execute("ALTER TABLE networks ADD COLUMN radii TEXT NOT NULL DEFAULT '{}'")
    # v9: normalize network scope fields to one authoritative spelling (D2).
    normalize_network_scopes(conn)


def drop_schema(conn) -> None:
    """Drop every table. Used by the ingestion tool for rebuild-safety."""
    for table in TABLES:
        conn.execute(f"DROP TABLE IF EXISTS {table}")
