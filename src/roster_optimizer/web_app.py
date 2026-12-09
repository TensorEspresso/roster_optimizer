"""Local single-page web UI for the roster optimizer.

Stdlib http.server + vanilla JS. Requests are serialized through one lock.

State sources: the database. Every listing, contract and LOB edit is a SQLite
read or write answered at request time. A network score builds its
NativeEngine from the network's own rows and stores the result
(`_score_network`); repeated rescores reuse a small fingerprint-keyed engine
cache — derived state, invalidated by any database write. Nothing else is
held in memory: no working roster, no candidate list, no scoring window
sitting between the app and the tables.
"""

from __future__ import annotations

from collections import OrderedDict

import contextlib
import hashlib
import json
import os
import pickle
import shutil
import threading
import time
import sqlite3
from pathlib import Path
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

import pandas as pd

from .fast_engine import NativeEngine
from .database import (load_members, load_payer_roster as _load_payer_roster,
                       load_pool, load_thresholds, _scope_where)
from .schema import SCHEMA_VERSION, create_schema
from .scope import derive_scope_from_networks, empty_scope


# A Documentation figure draws two county maps from a content asset: one fixed
# file in the repo, read once and served from memory. Its name is never taken
# from the request, so the route cannot be pointed at anything else.
DOCS_ASSETS = Path(__file__).resolve().parents[2] / "docs" / "assets"
_geo_figure: bytes | None = None
_geo_figure_read = False


def geo_figure_bytes() -> bytes | None:
    """docs/assets/geo_figure.json, or None when the file is not installed."""
    global _geo_figure, _geo_figure_read
    if not _geo_figure_read:
        _geo_figure_read = True
        try:
            _geo_figure = (DOCS_ASSETS / "geo_figure.json").read_bytes()
        except OSError:
            _geo_figure = None
    return _geo_figure


# The architecture diagram is a second fixed-name docs asset. Like the geo
# figure, its name is never taken from the request, so the route cannot be
# pointed at anything else.
_architecture_html: bytes | None = None
_architecture_html_read = False


def architecture_html_bytes() -> bytes | None:
    """docs/assets/architecture_diagram.html, or None when the file is not installed."""
    global _architecture_html, _architecture_html_read
    if not _architecture_html_read:
        _architecture_html_read = True
        try:
            _architecture_html = (DOCS_ASSETS / "architecture_diagram.html").read_bytes()
        except OSError:
            _architecture_html = None
    return _architecture_html


def _parse_network_row(row) -> dict:
    net = {
        "id": row[0], "name": row[1], "state": row[2],
        "counties": json.loads(row[3] or "[]"),
        "specialties": json.loads(row[4] or "[]"),
        "lobs": json.loads(row[5] or "[]"),
        "suite_weight": row[6],
        "weights": _normalize_weights(json.loads(row[7] or "{}")),
        "radius_mode": row[8], "radius_mi": row[9], "created_at": row[10],
        "states": json.loads(row[11] or "[]") if len(row) > 11 and row[11] else [],
        "radii": json.loads(row[12] or "{}") if len(row) > 12 and row[12] else {},
    }
    if not net["states"] and net["state"]:
        net["states"] = [str(net["state"]).strip().lower()]
    return net


_NET_COLS = ("id, name, state, counties, specialties, lobs, suite_weight, "
             "weights, radius_mode, radius_mi, created_at, states, radii")

# Networks were first stored with the objective weights under the legacy keys
# "distance" (what the UI calls access) plus a dead "columns" map. Read both
# spellings, present one vocabulary, and never re-emit the legacy keys.
def _normalize_weights(raw: dict) -> dict:
    access = raw.get("access", raw.get("distance", 0.0))
    out = {"adequacy": float(raw.get("adequacy") or 0.0), "access": float(access or 0.0)}
    if raw.get("columns"):
        out["columns"] = raw["columns"]
    return out

# County types (counties.county_type, schema v10) and the network editor's default
# radius per type: the mean of that tier's 8 CMS benchmark radii (the RADII table
# tools/build_real_database.py applies to cells), rounded to the nearest 5 mi —
# urban 15.9 -> 15, suburban 28.1 -> 30, rural 39.4 -> 40.
COUNTY_TYPES = ("urban", "suburban", "rural")
COUNTY_TYPE_RADII = {"urban": 15.0, "suburban": 30.0, "rural": 40.0}


def _net_geo(net: dict) -> dict[str, list[str]]:
    """Map state -> county-name list (empty list = whole state) for a network.

    Counties are stored 'state:county'; bare names attach to the primary state.
    """
    states = [str(s).strip().lower() for s in (net.get("states") or [])] or \
             ([str(net.get("state") or "").strip().lower()] if net.get("state") else [])
    per: dict[str, list[str]] = {s: [] for s in states}
    primary = states[0] if states else ""
    for c in net.get("counties") or []:
        c = str(c).strip().lower()
        if not c:
            continue
        if ":" in c:
            st, name = c.split(":", 1)
            per.setdefault(st, []).append(name)
        elif primary:
            per.setdefault(primary, []).append(c)
    return {s: sorted(set(v)) for s, v in per.items() if s}


def _net_geo_where(geo: dict[str, list[str]]) -> tuple[str, list]:
    """SQL WHERE fragment matching providers inside a network's geography."""
    clauses: list[str] = []
    params: list = []
    for st, counties in geo.items():
        sub = ["lower(p.state) = ?"]
        pp: list = [st]
        if counties:
            sub.append(f"lower(p.county) IN ({','.join('?' * len(counties))})")
            pp += counties
        clauses.append("(" + " AND ".join(sub) + ")")
        params += pp
    return ("(" + " OR ".join(clauses) + ")" if clauses else "0"), params


def _networks_list(db_path, payer_roster: pd.DataFrame) -> dict:
    """Stored network definitions + roster overlap per network.

    Overlap = roster entities whose LOB tags intersect the network's target LOBs
    (all entities when the network targets no LOB yet) that have providers inside
    the network geography (state · counties · specialties).
    """
    if db_path is None:
        return {"networks": []}
    conn = sqlite3.connect(str(db_path))
    try:
        rows = conn.execute(
            f"SELECT {_NET_COLS} FROM networks WHERE session = 'default' ORDER BY id").fetchall()
        nets = [_parse_network_row(r) for r in rows]
        for net in nets:
            cand: list[int] = []
            if len(payer_roster):
                targets = set(net["lobs"])
                for _, r in payer_roster.iterrows():
                    if not targets or (set(r["lobs"]) & targets):
                        cand.append(int(float(r["entity_id"])))  # type: ignore[reportArgumentType]
            overlap = {"entities": 0, "providers_here": 0, "providers_total": 0}
            net["geo"] = _net_geo(net)
            if cand:
                marks = ",".join("?" * len(cand))
                geo_where, geo_params = _net_geo_where(net["geo"])
                where = [f"entity_id IN ({marks})", geo_where]
                params: list = cand + geo_params
                if net["specialties"]:
                    where.append(f"specialty IN ({','.join('?' * len(net['specialties']))})")
                    params += list(net["specialties"])
                n_providers, n_entities = conn.execute(
                    f"SELECT COUNT(*), COUNT(DISTINCT entity_id) FROM providers p "
                    f"WHERE {' AND '.join(where)}", params).fetchone()
                overlap = {
                    "entities": int(n_entities),
                    "providers_here": int(n_providers),
                    "providers_total": int(float(  # type: ignore[reportArgumentType]
                        payer_roster[payer_roster["entity_id"].isin(cand)]["providers"].sum())),
                }
            net["overlap"] = overlap
        counts = {int(r[0]): int(r[1]) for r in conn.execute(
            "SELECT network_id, COUNT(*) FROM network_entities GROUP BY network_id")}
        hashes = {int(r[0]): _membership_hash(r[1]) for r in conn.execute(
            "SELECT network_id, group_concat(entity_id, ',') FROM network_entities "
            "GROUP BY network_id")}
        scores = {}
        for r in conn.execute("SELECT network_id, scored_at, membership_hash, entities, adequacy, "
                              "access, weighted, radius_text, detail FROM network_scores"):
            try:
                objective = _stored_objective(json.loads(r[8] or "{}"))
            except (ValueError, TypeError):
                objective = None
            scores[int(r[0])] = {"scored_at": r[1], "membership_hash": r[2], "entities": r[3],
                                 "adequacy": r[4], "access": r[5], "weighted": r[6],
                                 "radius_text": r[7], "objective": objective}
        for net in nets:
            nid = int(net["id"])
            net["entity_count"] = counts.get(nid, 0)
            net["membership_hash"] = hashes.get(nid, _membership_hash(""))
            net["radius"] = _radius_in_force(net)
            sc = scores.get(nid)
            if sc:
                sc["stale_reasons"] = _score_staleness(
                    sc["membership_hash"], net["membership_hash"],
                    sc.get("radius_text"), net["radius"]["text"],
                    sc.pop("objective"), _objective_sig(net.get("weights")))
                sc["stale"] = bool(sc["stale_reasons"])
            net["score"] = sc
    finally:
        conn.close()
    return {"networks": nets}


def _net_rec(out: dict, eid: int) -> dict:
    return out.setdefault(eid, {"in_networks": [], "scope_networks": []})


def _roster_network_counts(db_path, entity_ids: list[int]) -> dict[int, dict]:
    """Per payer-roster entity, two different claims kept apart:
      in_networks    -- networks the entity is a MEMBER of (network_entities), with
                        the servicing counts stored by the rescore (schema v8)
      scope_networks -- networks whose geography + specialty set merely reaches it

    The reach count uses the same filter the score uses (_net_geo_where + specialty
    IN), so it is the number that *could* move that network's score if the entity
    were added — not the count against the demo geography scope.
    """
    out: dict[int, dict] = {}
    if db_path is None or not entity_ids:
        return out
    conn = sqlite3.connect(str(db_path))
    try:
        rows = conn.execute(f"SELECT {_NET_COLS} FROM networks "
                            "WHERE session = 'default' ORDER BY id").fetchall()
        marks = ",".join("?" * len(entity_ids))
        for r in rows:
            net = _parse_network_row(r)
            geo_where, geo_params = _net_geo_where(_net_geo(net))
            where = [f"entity_id IN ({marks})", geo_where]
            params: list = list(entity_ids) + geo_params
            if net["specialties"]:
                where.append(f"specialty IN ({','.join('?' * len(net['specialties']))})")
                params += list(net["specialties"])
            for eid, cnt in conn.execute(
                    f"SELECT entity_id, COUNT(*) FROM providers p "
                    f"WHERE {' AND '.join(where)} GROUP BY entity_id", params):
                _net_rec(out, int(eid))["scope_networks"].append(
                    {"id": int(net["id"]), "name": str(net["name"]), "rows": int(cnt)})
        try:
            for eid, nid, name, srows, servicing, served, mtot, detail in conn.execute(
                    "SELECT ne.entity_id, ne.network_id, n.name, nes.scope_rows, "
                    "nes.servicing_providers, nes.members_served, nes.members_total, nes.detail "
                    "FROM network_entities ne JOIN networks n ON n.id = ne.network_id "
                    "LEFT JOIN network_entity_service nes ON nes.network_id = ne.network_id "
                    "AND nes.entity_id = ne.entity_id "
                    f"WHERE ne.entity_id IN ({marks})", list(entity_ids)).fetchall():
                d = json.loads(detail or "{}")
                _net_rec(out, int(eid))["in_networks"].append({
                    "id": int(nid), "name": str(name), "rows": int(srows or 0),
                    "servicing": servicing, "served": served, "members_total": mtot,
                    "scored": servicing is not None, "cells": d.get("cells") or {},
                    "provider_ids": d.get("provider_ids"), "member_ids": d.get("member_ids"),
                    "truncated": bool(d.get("truncated"))})
        except sqlite3.OperationalError:
            pass  # pre-v8 database: no service table yet
    finally:
        conn.close()
    for rec in out.values():
        ins = rec["in_networks"]
        exact = all(i["provider_ids"] is not None and i["member_ids"] is not None for i in ins)
        rec["union_exact"] = exact
        if exact:
            prows: set = set()
            mrows: set = set()
            for i in ins:
                prows.update(i["provider_ids"])
                mrows.update(i["member_ids"])
            rec["servicing_providers"], rec["members_served"] = len(prows), len(mrows)
        else:
            rec["servicing_providers"] = sum(i["servicing"] or 0 for i in ins)
            rec["members_served"] = sum(i["served"] or 0 for i in ins)
        rec["members_total"] = max((i["members_total"] or 0) for i in ins) if ins else 0
    return out


# ---------------------------------------------------------------------------
# Network membership: entities contracted INTO one network, and the stored score
# for that network. The payer roster is the whole contracted set; a network is a
# slice of it, and what the network scores on is exactly its own entity set.
# ---------------------------------------------------------------------------

_RADIUS_LABEL = {
    "global": "Global radius — one value for every cell in the network",
    "county_type": "County-type radii — one editable value per county type (urban / suburban / rural)",
}

# Short form for compact display (the panel line, chips); _RADIUS_LABEL is the
# editor wording where the explanation belongs.
_RADIUS_SHORT = {
    "global": "Global radius",
    "county_type": "County-type radii",
}


def _membership_hash(concat: str | None) -> str:
    """Stable fingerprint of a network's entity set (staleness flag)."""
    ids = sorted(int(x) for x in str(concat or "").split(",") if x.strip().isdigit())
    return hashlib.sha1(",".join(str(i) for i in ids).encode()).hexdigest()[:12]


def _objective_sig(weights: dict | None) -> dict:
    """The objective a stored score was computed under, in comparable form
    (same derivation _score_network uses)."""
    nw = dict(weights or {})
    return {"objective": {k: float(v) for k, v in sorted(nw.items())
                          if k not in ("distance", "access", "columns")},
            "access_weight": float(nw.get("access") or nw.get("distance") or 0.0)}


def _objective_same(a: dict | None, b: dict | None) -> bool:
    if not isinstance(a, dict) or not isinstance(b, dict):
        return False
    try:
        oa, ob = a["objective"], b["objective"]
        if oa.keys() != ob.keys():
            return False
        if any(abs(oa[k] - ob[k]) > 1e-9 for k in oa):
            return False
        return abs(a["access_weight"] - b["access_weight"]) <= 1e-9
    except (KeyError, AttributeError, TypeError):
        return False


def _stored_objective(detail: dict | None) -> dict | None:
    """Read the objective out of a stored score's detail JSON.

    _score_network writes the objective under the key "adequacy" (a legacy name:
    adequacy is the weight the network never sets directly). Normalise it here so
    the staleness check compares like with like instead of failing on a key name.
    """
    if not isinstance(detail, dict):
        return None
    w = detail.get("weights")
    if not isinstance(w, dict):
        return None
    inner = w.get("objective", w.get("adequacy"))
    if not isinstance(inner, dict):
        inner = {}
    try:
        return {"objective": {str(k): float(v) for k, v in inner.items()},
                "access_weight": float(w.get("access_weight") or 0.0)}
    except (TypeError, ValueError):
        return None


def _score_staleness(stored_hash: str, current_hash: str, stored_radius: str | None,
                     current_radius: str, stored_objective: dict | None,
                     current_objective: dict | None) -> list[str]:
    """Why a STORED network score no longer describes the network.

    Membership was the only trigger checked originally, but an edited radius or
    objective invalidates the stored numbers just as completely — the score is a
    function of all three.
    """
    reasons = []
    if stored_hash != current_hash:
        reasons.append("entities in this network changed")
    if stored_radius and stored_radius != current_radius:
        reasons.append("the radius rule changed")
    if stored_objective is not None and not _objective_same(stored_objective, current_objective):
        reasons.append("the objective changed")
    return reasons


def _load_network(conn, network_id: int) -> dict | None:
    row = conn.execute(f"SELECT {_NET_COLS} FROM networks WHERE id = ?",
                       (int(network_id),)).fetchone()
    return _parse_network_row(row) if row else None


def _radius_in_force(net: dict) -> dict:
    """The ONE radius rule this network scores with. Only one can be in force.

    'global': one value for every cell. 'county_type': one editable value per
    county type; every cell takes its county's type radius. Legacy modes
    ('dataset'/'specialty', pre-v10) fall back to the county-type defaults.
    """
    mode = str(net.get("radius_mode") or "global")
    if mode == "global":
        mi = float(net.get("radius_mi") or 15.0)
        return {"mode": mode, "label": _RADIUS_LABEL[mode], "short": _RADIUS_SHORT[mode], "miles": mi, "per_type": {},
                "text": f"{mi:g} mi — every cell"}
    stored = net.get("radii") or {}
    radii = {t: float(stored.get(t) or COUNTY_TYPE_RADII[t]) for t in COUNTY_TYPES}
    return {"mode": "county_type", "label": _RADIUS_LABEL["county_type"], "short": _RADIUS_SHORT["county_type"],
            "miles": None, "per_type": radii,
            "text": " · ".join(f"{t} {radii[t]:g} mi" for t in COUNTY_TYPES)}


def _network_detail(db_path, network_id: int, payer_roster: pd.DataFrame) -> dict:
    """Definition + entities in the network + pickable roster candidates + stored score."""
    if db_path is None:
        return {"error": "no database"}
    conn = sqlite3.connect(str(db_path))
    try:
        net = _load_network(conn, network_id)
        if not net:
            return {"error": f"no network {network_id}"}
        net["geo"] = _net_geo(net)
        geo_where, geo_params = _net_geo_where(net["geo"])
        spec_where, spec_params = "", []
        if net["specialties"]:
            spec_where = f" AND specialty IN ({','.join('?' * len(net['specialties']))})"
            spec_params = list(net["specialties"])

        def in_scope(entity_ids: list[int]) -> dict[int, tuple[int, int]]:
            if not entity_ids:
                return {}
            marks = ",".join("?" * len(entity_ids))
            rows = conn.execute(
                f"SELECT entity_id, COUNT(*), COUNT(DISTINCT specialty) FROM providers p "
                f"WHERE entity_id IN ({marks}) AND {geo_where}{spec_where} GROUP BY entity_id",
                list(entity_ids) + geo_params + spec_params).fetchall()
            return {int(r[0]): (int(r[1]), int(r[2])) for r in rows}

        mine = conn.execute(
            "SELECT ne.entity_id, e.name, e.lobs, e.kind, e.npi_org, ne.added_at "
            "FROM network_entities ne LEFT JOIN entities e ON e.id = ne.entity_id "
            "WHERE ne.network_id = ? ORDER BY e.name", (int(network_id),)).fetchall()
        mine_ids = [int(r[0]) for r in mine]
        mine_scope = in_scope(mine_ids)
        entities = [{"entity_id": int(r[0]), "name": r[1] or f"entity {r[0]}",
                     "lobs": json.loads(r[2] or "[]"), "kind": r[3], "npi_org": r[4],
                     "added_at": r[5],
                     "rows_in_scope": mine_scope.get(int(r[0]), (0, 0))[0],
                     "specialties_in_scope": mine_scope.get(int(r[0]), (0, 0))[1]}
                    for r in mine]

        targets = {str(x).lower() for x in net["lobs"]}
        cand_ids: list[int] = []
        if len(payer_roster):
            for _, r in payer_roster.iterrows():
                elobs = {str(x).lower() for x in (r["lobs"] or [])}
                eid = int(float(r["entity_id"]))  # type: ignore[reportArgumentType]
                if eid in mine_ids:
                    continue
                if not targets or (elobs & targets):
                    cand_ids.append(eid)
        cand_scope = in_scope(cand_ids)
        candidates = []
        for eid in cand_ids:
            nm = conn.execute("SELECT name, lobs FROM entities WHERE id = ?", (eid,)).fetchone()
            if not nm:
                continue
            candidates.append({"entity_id": eid, "name": nm[0], "lobs": json.loads(nm[1] or "[]"),
                               "rows_in_scope": cand_scope.get(eid, (0, 0))[0]})
        candidates.sort(key=lambda c: (-c["rows_in_scope"], c["name"]))

        cells = conn.execute(
            f"SELECT COUNT(*) FROM cells p WHERE {geo_where}{spec_where}",
            geo_params + spec_params).fetchone()[0]
        members = conn.execute(
            f"SELECT COUNT(*) FROM members p WHERE {geo_where}", geo_params).fetchone()[0]
        radius_now = _radius_in_force(net)
        stored = conn.execute(
            "SELECT scored_at, membership_hash, entities, provider_rows, members, cells, "
            "adequacy, access, weighted, radius_mode, radius_text, detail "
            "FROM network_scores WHERE network_id = ?", (int(network_id),)).fetchone()
        score: dict | None = None
        if stored:
            keys = ("scored_at", "membership_hash", "entities", "provider_rows", "members", "cells",
                    "adequacy", "access", "weighted", "radius_mode", "radius_text", "detail")
            score = dict(zip(keys, stored))   # widened: staleness keys added below
            try:
                stored_objective = _stored_objective(json.loads(stored[11] or "{}"))
            except (ValueError, TypeError):
                stored_objective = None
            score["stale_reasons"] = _score_staleness(
                stored[1], _membership_hash(",".join(str(i) for i in mine_ids)),
                stored[10], radius_now["text"], stored_objective,
                _objective_sig(net.get("weights")))
            score["stale"] = bool(score["stale_reasons"])
        return {"network": net, "radius": radius_now, "entities": entities,
                "candidates": candidates, "score": score,
                "scope_counts": {"cells": int(cells), "members": int(members)}}
    finally:
        conn.close()


def _network_detail_safe(db_path, network_id: int, payer_roster: pd.DataFrame) -> dict:
    try:
        return _network_detail(db_path, network_id, payer_roster)
    except Exception as e:  # never kill the response over a detail query
        return {"error": f"network_detail failed: {e}"}


def _contract_entity(db_path: Path, entity: str) -> tuple[int, str]:
    """Contract one entity on the payer roster (the add_roster data layer).

    Returns (http_code, message). An entity with no LOB tags is tagged
    commercial at contract time; tags already on the entity are never
    overwritten, so pre-contract tagging survives.
    """
    try:
        conn = sqlite3.connect(str(db_path))
        try:
            row = conn.execute(
                "SELECT id, lobs FROM entities WHERE lower(name) = lower(?)",
                (entity,),
            ).fetchone()
            if not row:
                return 404, f"unknown entity '{entity}'"
            entity_id, lobs_json = row
            try:
                lobs_list = json.loads(lobs_json or "[]")
            except json.JSONDecodeError:
                lobs_list = []
            tag_commercial = not lobs_list
            if tag_commercial:
                conn.execute("UPDATE entities SET lobs = ? WHERE id = ?",
                             (json.dumps(["commercial"]), entity_id))
            already_in = conn.execute(
                "SELECT 1 FROM roster WHERE entity_id = ? AND session = 'default'",
                (entity_id,),
            ).fetchone()
            if not already_in:
                conn.execute(
                    "INSERT INTO roster (entity_id, session, role) VALUES (?, 'default', 'member')",
                    (entity_id,),
                )
            conn.commit()
        finally:
            conn.close()
    except Exception as e:
        return 500, f"could not update the roster: {e}"
    tagged = " (commercial)" if tag_commercial else ""
    return 200, (f"'{entity}' already on roster" if already_in
                 else f"Added '{entity}'{tagged} to roster")


def _set_entity_lobs(db_path: Path, entity, raw_lobs) -> tuple[int, str]:
    """Set an entity's contract-level LOB tags (the set_lobs data layer).

    Tags live on the entity row, so they can be set before contracting.
    Returns (http_code, message).
    """
    if not entity or not isinstance(raw_lobs, list):
        return 400, "missing entity or lobs"
    lobs: list[str] = []
    for lob in raw_lobs:
        if not isinstance(lob, str):
            continue
        lob = lob.strip().lower()[:48]
        if lob and lob not in lobs:
            lobs.append(lob)
    try:
        conn = sqlite3.connect(str(db_path))
        try:
            row = conn.execute(
                "SELECT id FROM entities WHERE lower(name) = lower(?)",
                (entity,),
            ).fetchone()
            if not row:
                return 404, f"unknown entity '{entity}'"
            conn.execute("UPDATE entities SET lobs = ? WHERE id = ?",
                         (json.dumps(lobs), row[0]))
            conn.commit()
        finally:
            conn.close()
    except Exception as e:
        return 500, f"could not update LOBs: {e}"
    return 200, (f"'{entity}' LOBs → {' · '.join(sorted(lobs))}" if lobs
                 else f"'{entity}' LOBs cleared")


def _network_membership_edit(db_path, network_id: int, entity: str, add: bool) -> tuple[bool, str]:
    """Add/remove one entity to a network's own membership. Returns (ok, message).

    Adding requires the entity to be contracted on the payer roster first: the
    roster is the master set, and networks pick members from it.
    """
    conn = sqlite3.connect(str(db_path))
    try:
        net = _load_network(conn, network_id)
        if not net:
            return False, f"no network {network_id}"
        row = conn.execute("SELECT id, name FROM entities WHERE lower(name) = lower(?) OR id = ?",
                           (entity, entity if str(entity).isdigit() else -1)).fetchone()
        if not row:
            return False, f"unknown entity '{entity}'"
        entity_id, name = int(row[0]), row[1]
        if add:
            on_roster = conn.execute("SELECT 1 FROM roster WHERE entity_id = ? AND session = 'default'",
                                     (entity_id,)).fetchone()
            if not on_roster:
                return False, f"'{name}' is not on the payer roster — contract it first"
            ins = conn.execute("INSERT OR IGNORE INTO network_entities (network_id, entity_id) "
                               "VALUES (?, ?)", (int(network_id), entity_id)).rowcount
            conn.commit()
            if ins:
                return True, f"Added '{name}' to network {net['name']}"
            return True, f"'{name}' already in {net['name']}"
        deleted = conn.execute("DELETE FROM network_entities WHERE network_id = ? AND entity_id = ?",
                              (int(network_id), entity_id)).rowcount
        conn.commit()
        return True, (f"Removed '{name}' from {net['name']}" if deleted
                      else f"'{name}' was not in {net['name']}")
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# Servicing counts (schema v8), computed inside the rescore pass:
#   servicing providers = the entity's records inside this network's geography +
#       specialty scope that sit within the radius in force of >=1 network member
#   members served      = distinct network members within that radius of >=1 of
#       the entity's records
# The provider-side count is nearly saturated on dense member samples (measured:
# REGENTS 139/139 at every radius 1-25 mi), so both are stored: the member-side
# count is the one that discriminates. Id sets are stored too, so an entity in
# several networks can be shown as a union without double-counting records or
# members. Pair budget keeps a rescore bounded; over budget the run is flagged
# truncated in `detail` rather than reporting a partial number as final.
# ---------------------------------------------------------------------------

_SERVICE_PAIR_BUDGET = 250_000_000
_SERVICE_ID_CAP = 20_000
_EARTH_R_MI = 3958.8


def _haversine_mi(lat1, lon1, lat2, lon2):
    import numpy as np
    p1, p2 = np.radians(lat1), np.radians(lat2)
    dp, dl = np.radians(lat2 - lat1), np.radians(lon2 - lon1)
    a = np.sin(dp / 2) ** 2 + np.cos(p1) * np.cos(p2) * np.sin(dl / 2) ** 2
    return 2 * _EARTH_R_MI * np.arcsin(np.sqrt(np.clip(a, 0, 1)))


def _entity_service(pool, members, thresholds, memberships, budget=_SERVICE_PAIR_BUDGET,
                    cap=_SERVICE_ID_CAP):
    """Per-entity {scope_rows, servicing_providers, members_served, detail} for one network."""
    import numpy as np
    th = {(str(st).lower(), str(co).lower(), str(sp)): float(r)
          for st, cos in thresholds.items() for co, inner in cos.items() for sp, r in inner.items()}
    mcty = members["county"].astype(str).str.lower().to_numpy()
    mlat = members["lat"].astype(float).to_numpy()
    mlon = members["lon"].astype(float).to_numpy()
    mid = members["id"].to_numpy()
    by_county = {co: np.flatnonzero(mcty == co) for co in np.unique(mcty)}
    p_state = pool["state"].astype(str).str.lower().to_numpy()
    p_cty = pool["county"].astype(str).str.lower().to_numpy()
    p_spec = pool["specialty"].astype(str).to_numpy()
    p_ent = pool["entity"].astype(str).str.lower().to_numpy()
    p_lat = pool["lat"].astype(float).to_numpy()
    p_lon = pool["lon"].astype(float).to_numpy()
    p_id = pool["id"].to_numpy()
    used, truncated, rows = 0, False, []
    for eid, name in memberships:
        if not name:
            continue
        sel = np.flatnonzero(p_ent == str(name).lower())
        groups: dict[tuple, list] = {}
        for i in sel:
            groups.setdefault((p_state[i], p_cty[i], p_spec[i]), []).append(int(i))
        scope_rows, serviced, pids = 0, 0, []
        served, cells = set(), {}
        for (st, co, sp), idxs in groups.items():
            rad = th.get((st, co, sp))
            if rad is None:
                continue  # record sits outside this network's cells
            scope_rows += len(idxs)
            msel = by_county.get(co)
            if msel is None or not len(msel):
                continue  # no members in that county: it services nobody
            used += len(idxs) * len(msel)
            cov = np.zeros(len(msel), dtype=bool)
            step = max(1, 4_000_000 // len(msel))
            for start in range(0, len(idxs), step):
                blk = idxs[start:start + step]
                d = _haversine_mi(p_lat[blk][:, None], p_lon[blk][:, None],
                                  mlat[msel][None, :], mlon[msel][None, :])
                hits = d <= rad
                row_hit = hits.any(axis=1)
                serviced += int(row_hit.sum())
                pids.extend(int(p_id[b]) for b, h in zip(blk, row_hit) if h)
                cov |= hits.any(axis=0)
            cells[f"{co}|{sp}"] = [int(cov.sum()), int(len(msel))]
            served.update(int(mid[m]) for m in msel[cov])
            if used > budget:
                truncated = True
        if len(th) <= 32:
            # small networks: also report the cells the entity has NO record in, so a
            # hole (0 of 8,762 members for a specialty it never staffs in a county)
            # is visible instead of merely absent from the tooltip
            for (st, co, sp) in th:
                if (st, co, sp) in groups:
                    continue
                msel = by_county.get(co)
                if msel is not None and len(msel):
                    cells[f"{co}|{sp}"] = [0, int(len(msel))]
        rows.append((int(eid), scope_rows, serviced, len(served), len(members), json.dumps({
            "cells": cells,
            "provider_ids": sorted(pids) if len(pids) <= cap else None,
            "member_ids": sorted(served) if len(served) <= cap else None,
            "truncated": truncated,
        })))
    return {"rows": rows, "truncated": truncated}


# ── warm-engine cache ─────────────────────────────────────────────────
# A small LRU of built engines so a repeated rescore of a network whose
# scope, database file, county types, specialty filter and radius rule are
# unchanged skips the load (SQL → DataFrame) and build phases.
# Invalidation, by signal:
#   * database rebuild — tools/build_real_database.py unlinks the file, so
#     the birthtime in the key changes and every entry misses;
#   * county types — import_county_types.py rewrites the counties table in
#     place, so the county-type map is read fresh per request and hashed
#     into the key (a county's type decides its radius);
#   * membership, weights and network edits — read fresh per request; the
#     cached engine applies roster deltas and set_objective in place.
# The score outputs (network_scores, network_entity_service) are written
# after scoring and do NOT invalidate: they are results, not inputs.
# Known limit: an in-place manual edit of providers/members/cells/entities
# (outside the app's workflow) is not detected — restarting the app clears
# the cache. SQLite stays the only source of truth: entries are derived
# state, dropped on invalidation or LRU eviction, never written back.
# Requests are serialized through app_lock; the engine lock guards entries
# and roster deltas for any caller.
_ENGINE_CACHE_MAX = 3
_engine_cache: OrderedDict = OrderedDict()
_engine_cache_lock = threading.Lock()
# Per-network service-row validity record: the inputs key at the last service
# compute (the same components as the engine cache key) plus the roster it
# covered ({name: entity_id}). An entity's service row depends only on that
# entity's providers, the members and the radius rule — never on the rest of
# the roster — so when the key is unchanged a rescore recomputes only the row
# of each entity that joined and drops the rows of the entities that left.
# Derived state: in memory, cleared on restart, serialized by app_lock.
_service_state: dict[int, dict] = {}


def _db_fingerprint(db_path) -> tuple | None:
    """Database-file identity for the cache key: birthtime, which a rebuild
    changes (the tool unlinks the file) but score writes do not. Falls back
    to (mtime_ns, size) where birthtime is unavailable — stricter, so it may
    false-invalidate on writes, but never serves stale data."""
    try:
        st = Path(db_path).stat()
    except OSError:
        return None
    birth = getattr(st, "st_birthtime", None)
    if birth is None:
        return (st.st_mtime_ns, st.st_size)
    return (birth,)


_DISK_CACHE_DIR = Path(__file__).resolve().parents[2] / "engine" / "cache"


def _disk_key(cache_key: tuple) -> str:
    """Stable hash of the build key for the on-disk engine cache (S6)."""
    db_path, fingerprint, states, counties, specs, radius_key, typed_hash = cache_key
    parts = [str(db_path), repr(fingerprint), ",".join(sorted(states)),
             ",".join(sorted(counties)), ",".join(sorted(specs)),
             repr(radius_key), str(typed_hash)]
    return hashlib.sha1("|".join(parts).encode()).hexdigest()[:16]


_POOL_CACHE: dict = {}


def _pool_key(db_path, fingerprint) -> str:
    return hashlib.sha1(f"{db_path}|{repr(fingerprint)}".encode()).hexdigest()[:16]


def _pool_for(conn, db_path, fingerprint):
    """National provider pool, shared by every scope bundle (S7a). The pool is
    scope-independent, so one pickle per database replaces one per network."""
    key = _pool_key(db_path, fingerprint)
    hit = _POOL_CACHE.get(key)
    if hit is not None:
        return hit
    path = _DISK_CACHE_DIR / "pool" / key
    if path.exists():
        try:
            with open(path, "rb") as f:
                pool = pickle.load(f)
            _POOL_CACHE[key] = pool
            return pool
        except Exception:
            pass
    pool = load_pool(conn)
    pool["entity"] = pool["entity"].astype(str).str.lower()
    tmp = path.with_name(path.name + f".tmp{os.getpid()}")
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(tmp, "wb") as f:
            pickle.dump(pool, f)
        os.replace(tmp, path)
    except Exception:
        pass
    finally:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
    _POOL_CACHE[key] = pool
    return pool


def _load_disk_bundle(bundle: Path, pool):
    """Return (engine, members, thresholds, radius_text), or None."""
    try:
        with open(bundle / "meta.pkl", "rb") as f:
            meta = pickle.load(f)
        engine = NativeEngine.load(bundle / "engine.bin", meta, pool)
        return (engine, meta["members"], meta["thresholds"], meta["radius_text"])
    except Exception:
        return None


def _save_disk_bundle(bundle: Path, engine, members, thresholds,
                      radius_text) -> None:
    """Write meta.pkl + engine.bin atomically. The bundle is derived state:
    a failed write never breaks scoring and never leaves a half bundle —
    everything lands in a temp dir that is renamed into place only when
    complete, and removed on any failure."""
    tmp = bundle.with_name(bundle.name + f".tmp{os.getpid()}")
    try:
        if bundle.exists():
            return
        bundle.parent.mkdir(parents=True, exist_ok=True)
        tmp.mkdir(parents=True, exist_ok=True)
        engine.save(tmp / "engine.bin")
        with open(tmp / "meta.pkl", "wb") as f:
            pickle.dump({"members": members,
                         "thresholds": thresholds,
                         "metrics": engine._requested_metrics,
                         "radius_text": radius_text}, f)
        os.replace(tmp, bundle)
    except Exception:
        pass
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def _score_network(db_path, network_id: int) -> dict:
    """Score one network on its own entity set and STORE the result.

    One radius rule is applied (never two), cells are restricted to the network's
    specialty scope, and members/cells are scoped by geography while the provider
    pool is scoped by state + specialty only — provider county is never a filter.

    The build is reused from the warm-engine cache when the database file
    (birthtime), county types, scope, specialty filter and radius rule all
    match; membership deltas since the previous score are applied to the
    cached engine in place.
    """
    t0 = time.time()
    conn = sqlite3.connect(str(db_path))
    try:
        net = _load_network(conn, network_id)
    finally:
        conn.close()
    if not net:
        return {"error": f"no network {network_id}"}
    geo = _net_geo(net)
    scope: dict = {"states": {str(s).lower() for s in geo}}
    counties = sorted({c for cs in geo.values() for c in cs})
    if counties:
        scope["counties"] = set(counties)
    specs = [str(s) for s in (net["specialties"] or [])]
    radius = _radius_in_force(net)
    # Membership and county types are read fresh per request: they are data,
    # not cache. County types matter because import_county_types.py rewrites
    # the counties table in place and a county's type decides its radius.
    conn = sqlite3.connect(str(db_path))
    try:
        mine = conn.execute(
            "SELECT ne.entity_id, e.name FROM network_entities ne "
            "LEFT JOIN entities e ON e.id = ne.entity_id WHERE ne.network_id = ?",
            (int(network_id),)).fetchall()
        typed: dict[tuple[str, str], str] = {}
        try:
            for st, co, t in conn.execute("SELECT state, county, county_type FROM counties"):
                typed[(str(st).lower(), str(co).lower())] = str(t).lower()
        except sqlite3.OperationalError:
            typed = {}                       # pre-v10 database without the counties table
    finally:
        conn.close()
    names = [str(r[1]).lower() for r in mine if r[1]]
    net_weights = dict(net["weights"] or {})
    weights = {k: float(v) for k, v in net_weights.items()
               if k not in ("distance", "access", "columns")}
    access_weight = float(net_weights.get("access") or net_weights.get("distance") or 0.0)

    fingerprint = _db_fingerprint(db_path)
    radius_key = (radius["mode"], radius.get("miles"),
                  tuple(sorted((radius.get("per_type") or {}).items())))
    typed_hash = hashlib.sha1(repr(sorted(typed.items())).encode()).hexdigest()[:16]
    cache_key = (str(db_path), fingerprint,
                 frozenset(scope["states"]), frozenset(scope.get("counties") or ()),
                 tuple(sorted(specs)), radius_key, typed_hash)

    warm: dict | None = None
    if fingerprint is not None:
        with _engine_cache_lock:
            hit = _engine_cache.get(cache_key)
            if hit is not None:
                _engine_cache.move_to_end(cache_key)
                engine, roster, pool, members, thresholds, radius_text = hit
                current = set(names)
                for nm in sorted(roster - current):
                    engine.remove(nm)
                roster &= current
                for nm in sorted(current - roster):
                    if engine.add(nm):
                        roster.add(nm)
                engine.set_objective(weights, access_weight)
                warm = {
                    "engine": engine, "pool": pool, "members": members,
                    "thresholds": thresholds, "radius_text": radius_text,
                    "adequacy": round(float(engine.score()), 2),
                    "access": round(float(engine.distance_score()), 2),
                    "weighted": round(float(engine.weighted_score()), 2),
                }
                _engine_cache[cache_key] = (engine, roster, pool, members,
                                            thresholds, radius_text)

    if warm is not None:
        engine = warm["engine"]
        pool = warm["pool"]
        members = warm["members"]
        thresholds = warm["thresholds"]
        radius_text = warm["radius_text"]
        added = sum(1 for nm in names if engine.is_in_roster(nm))
        adequacy = warm["adequacy"]
        access = warm["access"]
        weighted = warm["weighted"]
    else:
        bundle = _DISK_CACHE_DIR / _disk_key(cache_key)
        conn = sqlite3.connect(str(db_path))
        try:
            pool = _pool_for(conn, db_path, fingerprint)
            members = load_members(conn, scope)
            thresholds = load_thresholds(conn, scope)
        finally:
            conn.close()
        if specs:
            pool = pool[pool["specialty"].isin(specs)].reset_index(drop=True)
        loaded = _load_disk_bundle(bundle, pool)
        if loaded is not None:
            engine, members, thresholds, radius_text = loaded
        else:
            if specs:
                thresholds = {st: {co: {sp: r for sp, r in inner.items() if sp in specs}
                                   for co, inner in cos.items() if any(sp in specs for sp in inner)}
                              for st, cos in thresholds.items()}
                thresholds = {st: cos for st, cos in thresholds.items() if cos}
            untyped_cells = 0
            if radius["mode"] == "global":
                for cos in thresholds.values():
                    for inner in cos.values():
                        for sp in list(inner):
                            inner[sp] = radius["miles"]
            elif radius["mode"] == "county_type":
                # Every cell takes its county's type radius. A county with no type in the
                # counties table keeps its build radius; the count goes into the stored
                # text so a score never misreports the rule it ran under.
                for st, cos in thresholds.items():
                    for co, inner in cos.items():
                        t = typed.get((st, co))
                        if t is None:
                            untyped_cells += len(inner)
                            continue
                        for sp in list(inner):
                            inner[sp] = radius["per_type"][t]
            radius_text = radius["text"]
            if untyped_cells:
                radius_text += f" · {untyped_cells} cells untyped — build radii kept"
            try:
                engine = NativeEngine(members, pool, thresholds)
            except Exception as e:
                return {"error": f"engine build failed: {e}"}
            _save_disk_bundle(bundle, engine, members, thresholds, radius_text)
        engine.set_objective(weights, access_weight)
        added = sum(1 for nm in names if engine.add(nm))
        roster = {nm for nm in names if engine.is_in_roster(nm)}
        if fingerprint is not None:
            with _engine_cache_lock:
                _engine_cache[cache_key] = (engine, roster, pool, members,
                                            thresholds, radius_text)
                while len(_engine_cache) > _ENGINE_CACHE_MAX:
                    _engine_cache.popitem(last=False)
        adequacy = round(float(engine.score()), 2)
        access = round(float(engine.distance_score()), 2)
        weighted = round(float(engine.weighted_score()), 2)

    n_cells = sum(len(inner) for cos in thresholds.values() for inner in cos.values())
    out = {
        "network_id": int(network_id), "name": net["name"],
        "entities_on_roster": added, "entities_requested": len(names),
        "provider_rows": int(len(pool)), "members": int(len(members)), "cells": int(n_cells),
        "adequacy": adequacy, "access": access, "weighted": weighted,
        "weights": {"adequacy": weights, "access_weight": access_weight},
        "radius_mode": radius["mode"], "radius_text": radius_text,
        "elapsed": round(time.time() - t0, 1),
    }
    if warm is None:
        del engine
    conn = sqlite3.connect(str(db_path))
    try:
        ids = sorted(int(r[0]) for r in mine)
        membership_hash = _membership_hash(",".join(str(i) for i in ids))
        if added == 0:
            # nothing in the network: no score to store, so the UI keeps saying
            # "not scored - add entities" instead of showing 0.00 as if it were a result
            conn.execute("DELETE FROM network_scores WHERE network_id = ?", (int(network_id),))
        else:
            conn.execute(
                "INSERT OR REPLACE INTO network_scores (network_id, scored_at, membership_hash, "
                "entities, provider_rows, members, cells, adequacy, access, weighted, radius_mode, "
                "radius_text, detail) VALUES (?, datetime('now'), ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (int(network_id), membership_hash, added,
                 out["provider_rows"], out["members"], out["cells"], out["adequacy"], out["access"],
                 out["weighted"], radius["mode"], radius["text"], json.dumps(out)))
        # Service rows are per entity: recompute only what changed (see
        # _service_state above); a full recompute runs whenever the inputs
        # key differs from the one stored at the last compute.
        roster_now = {str(r[1]).lower(): int(r[0]) for r in mine if r[1]}
        prev = _service_state.get(int(network_id))
        truncated = False
        if fingerprint is not None and prev is not None and prev["key"] == cache_key:
            added_names = set(roster_now) - set(prev["roster"])
            removed_ids = [prev["roster"][n] for n in set(prev["roster"]) - set(roster_now)]
            if removed_ids:
                marks = ",".join("?" * len(removed_ids))
                conn.execute(
                    f"DELETE FROM network_entity_service WHERE network_id = ? "
                    f"AND entity_id IN ({marks})", [int(network_id), *removed_ids])
            subset = [r for r in mine if str(r[1]).lower() in added_names]
            if subset:
                service = _entity_service(pool, members, thresholds, subset)
                truncated = bool(service["truncated"])
                conn.executemany(
                    "INSERT OR REPLACE INTO network_entity_service (network_id, entity_id, scope_rows, "
                    "servicing_providers, members_served, members_total, detail, scored_at, membership_hash) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, datetime('now'), ?)",
                    [(int(network_id), *r, membership_hash) for r in service["rows"]])
            conn.execute("UPDATE network_entity_service SET membership_hash = ? WHERE network_id = ?",
                         (membership_hash, int(network_id)))
        else:
            service = _entity_service(pool, members, thresholds, mine)
            truncated = bool(service["truncated"])
            conn.execute("DELETE FROM network_entity_service WHERE network_id = ?", (int(network_id),))
            conn.executemany(
                "INSERT OR REPLACE INTO network_entity_service (network_id, entity_id, scope_rows, "
                "servicing_providers, members_served, members_total, detail, scored_at, membership_hash) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, datetime('now'), ?)",
                [(int(network_id), *r, membership_hash) for r in service["rows"]])
        _service_state[int(network_id)] = {"key": cache_key, "roster": roster_now}
        conn.commit()
        out["service_entities"] = int(conn.execute(
            "SELECT COUNT(*) FROM network_entity_service WHERE network_id = ?",
            (int(network_id),)).fetchone()[0])
        out["service_truncated"] = truncated
    finally:
        conn.close()
    return out


def _save_network(db_path, body: dict) -> tuple[int, str | None]:
    """Insert (or update when body['id'] present) a network definition.

    Returns (network_id, error).
    """
    name = str(body.get("name") or "").strip()
    states = sorted({str(s).strip().lower() for s in (body.get("states") or []) if str(s).strip()})
    if not states and body.get("state"):
        states = [str(body["state"]).strip().lower()]
    if not name or not states:
        return 0, "name and state are required"
    primary = states[0]

    # D2: counties are stored BARE lowercase — the same spelling as cells.county
    # and members.county. A 'mi:wayne' input is accepted, but the state part folds
    # into `states` (authoritative) and the prefix is never stored.
    def _county(c: str) -> str:
        text = str(c).strip().lower()
        if ":" in text:
            st, name = text.split(":", 1)
            if st and st not in states:
                states.append(st)
            return name
        return text

    counties = sorted({_county(c) for c in (body.get("counties") or []) if str(c).strip()})
    states = sorted(set(states))
    primary = states[0]
    specialties = sorted({str(s).strip() for s in (body.get("specialties") or []) if str(s).strip()})
    lobs = sorted({str(lob).strip() for lob in (body.get("lobs") or []) if str(lob).strip()})
    try:
        suite = float(body.get("suite_weight", 1.0))
    except (TypeError, ValueError):
        suite = 1.0
    weights = body.get("weights") if isinstance(body.get("weights"), dict) else {}
    mode = str(body.get("radius_mode") or "global")
    radius_mode = mode if mode in ("global", "county_type") else "global"
    radius_raw = body.get("radius_mi")
    radius_mi = None
    if radius_raw not in (None, ""):
        try:
            radius_mi = float(radius_raw)
        except (TypeError, ValueError):
            radius_mi = None
    raw = body.get("radii")
    radii: dict[str, float] = {}
    raw_radii = raw if isinstance(raw, dict) else {}
    for t, v in raw_radii.items():
        t = str(t).strip().lower()
        if t not in COUNTY_TYPES:
            continue
        try:
            f = float(v)
        except (TypeError, ValueError):
            continue
        if f > 0:
            radii[t] = f
    if radius_mode == "county_type":
        for t in COUNTY_TYPES:            # every type gets a value; defaults fill gaps
            radii.setdefault(t, COUNTY_TYPE_RADII[t])
        radius_mi = None                  # one authoritative column per mode (D2)
    else:
        radii = {}                        # one authoritative column per mode (D2)
        if radius_mi is None:
            radius_mi = 15.0
    conn = sqlite3.connect(str(db_path))
    try:
        if body.get("id"):
            conn.execute(
                "UPDATE networks SET name = ?, state = ?, states = ?, counties = ?, specialties = ?, "
                "lobs = ?, suite_weight = ?, weights = ?, radius_mode = ?, radius_mi = ?, radii = ? "
                "WHERE id = ? AND session = 'default'",
                (name, primary, json.dumps(states), json.dumps(counties), json.dumps(specialties), json.dumps(lobs),
                 suite, json.dumps(weights), radius_mode, radius_mi, json.dumps(radii), int(body["id"])))
            nid = int(body["id"])
        else:
            cur = conn.execute(
                "INSERT INTO networks (session, name, state, states, counties, specialties, lobs, "
                "suite_weight, weights, radius_mode, radius_mi, radii) "
                "VALUES ('default', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (name, primary, json.dumps(states), json.dumps(counties), json.dumps(specialties), json.dumps(lobs),
                 suite, json.dumps(weights), radius_mode, radius_mi, json.dumps(radii)))
            nid = int(cur.lastrowid or 0)
        conn.commit()
    finally:
        conn.close()
    return nid, None

HTML = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<title>Roster Optimizer</title>
<meta name="viewport" content="width=device-width, initial-scale=1">
<style>
  :root { color-scheme: light; }
  * { box-sizing: border-box; }
  body { font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif;
         margin: 0; background: #fafaf8; color: #1a1a1a; display: flex; min-height: 100vh; }
  h1 { font-size: 20px; margin: 0 0 4px; letter-spacing: -0.2px; }
  .sub { color: #666; font-size: 13px; margin-bottom: 20px; }
  .sidebar { width: 244px; flex-shrink: 0; background: #0f1c2e; color: #b8c3d8;
             position: sticky; top: 0; height: 100vh; overflow-y: auto;
             display: flex; flex-direction: column; }
  .sidebar .brand { padding: 22px 20px 16px; border-bottom: 1px solid #22304d; }
  .sidebar .brand h1 { color: #fff; font-size: 17px; letter-spacing: -0.3px; margin: 0 0 3px; }
  .sidebar .brand .brand-sub { color: #7f8fa8; font-size: 11px; letter-spacing: 0.4px; text-transform: uppercase; }
  .sidebar .nav { padding: 12px 0; display: flex; flex-direction: column; gap: 2px; }
  .sidebar .nav-item { display: flex; align-items: center; gap: 11px; padding: 11px 20px;
                       color: #b8c3d8; cursor: pointer; text-decoration: none; font-size: 14px;
                       border-left: 3px solid transparent; user-select: none; }
  .sidebar .nav-item:hover { background: #1a2a44; color: #fff; }
  .sidebar .nav-item.active { background: #1e2a4a; color: #5eead4; border-left-color: #5eead4; }
  .sidebar .nav-item .icon { width: 18px; text-align: center; font-size: 15px; opacity: 0.9; }
  .sidebar .nav-item .badge { margin-left: auto; font-size: 9.5px; font-weight: 700; letter-spacing: 0.6px;
                              text-transform: uppercase; color: #8d99ae; background: #2a3a58;
                              padding: 2px 6px; border-radius: 4px; }
  .sidebar .nav-item.active .badge { color: #0f1c2e; background: #5eead4; }
  .sidebar .side-foot { margin-top: auto; padding: 16px 20px; border-top: 1px solid #22304d; font-size: 11px; color: #6d7c96; line-height: 1.5; }
  .main { flex: 1; min-width: 0; padding: 22px 28px; }
  .main-head { display: flex; align-items: baseline; gap: 14px; margin-bottom: 16px; }
  .main-head h1 { font-size: 22px; margin: 0; }
  .main-head .sub { color: #777; font-size: 13px; margin: 0; }
  .view { display: none; }
  .view.active { display: block; }
  .soon { background: #fff; border: 1px dashed #d8d8d0; border-radius: 10px; padding: 28px 26px; max-width: 760px; }
  .soon h2 { font-size: 17px; margin: 0 0 10px; color: #1e2a4a; }
  .soon p { color: #4a5568; font-size: 13.5px; line-height: 1.65; margin: 0 0 8px; }
  .soon .hint { display: inline-block; font-size: 11px; font-weight: 700; letter-spacing: 0.9px; text-transform: uppercase;
                color: #b45309; background: #fff6ea; border-radius: 5px; padding: 4px 10px; margin-bottom: 12px; }
  .soon a { color: #0e7a6f; font-weight: 600; text-decoration: none; }
  .soon a:hover { text-decoration: underline; }
  @media (max-width: 900px) {
    body { flex-direction: column; }
    .sidebar { width: 100%; height: auto; position: static; }
    .sidebar .nav { flex-direction: row; flex-wrap: wrap; gap: 4px; }
    .sidebar .nav-item { border-left: none; border-bottom: 3px solid transparent; padding: 10px 12px; }
    .sidebar .nav-item.active { border-bottom-color: #5eead4; border-left-color: transparent; }
    .sidebar .side-foot { display: none; }
    .main { padding: 16px; }
  }
  .docs-link { color: #0e7a6f; font-weight: 700; text-decoration: none; }
  .docs-link:hover { text-decoration: underline; }
  .doc-tabs { display: flex; gap: 8px; flex-wrap: wrap; }
  .doc-tab { border: 1px solid #cfdcd9; padding: 6px 14px; border-radius: 16px;
             cursor: pointer; font-size: 13px; background: #f2f7f6; color: #31423f; }
  .doc-tab.on { background: #0e7a6f; color: #fff; border-color: #0e7a6f; }
  .doc-fig { border: 1px solid #dfe7e5; border-radius: 10px; padding: 12px 14px;
             margin-bottom: 14px; background: #fbfdfd; }
  .doc-fig h3 { margin: 0 0 8px; font-size: 12px; color: #0b5d54;
                text-transform: uppercase; letter-spacing: 0.06em; }
  .doc-fig svg { width: 100%; height: auto; display: block; }
  .hw-grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(250px, 1fr)); gap: 12px; }
  .hw-card { border: 1px solid #dfe7e5; border-radius: 10px; padding: 12px 14px; background: #fff; }
  .hw-card h4 { margin: 0 0 2px; font-size: 14px; }
  .hw-card .role { font-size: 11.5px; color: #0e7a6f; font-weight: 700; text-transform: uppercase; letter-spacing: 0.05em; }
  .hw-card .row { font-size: 12.5px; margin: 3px 0; color: #31423f; }
  .doc-chip { display: inline-block; background: #eef5f4; border: 1px solid #d5e2df;
              border-radius: 10px; padding: 2px 9px; font-size: 11.5px; margin: 3px 3px 0 0; }
  .doc-note { font-size: 12px; color: #5c6b6a; margin-top: 8px; }
  .doc-prose { font-size: 12.5px; color: #31423f; margin: 8px 0 0; line-height: 1.55; max-width: 880px; }
  .doc-part { margin: 26px 0 10px; font-size: 13px; font-weight: 700; color: #0b5d54; letter-spacing: 0.04em; text-transform: uppercase; border-bottom: 1px solid #dfe7e5; padding-bottom: 6px; }
  .doc-body table.payer-table { margin-top: 6px; }
  .cards { display: grid; grid-template-columns: repeat(4, 1fr); gap: 12px; margin-bottom: 20px; }
  .geo-bar { display: flex; align-items: center; gap: 10px; background: #fff; border: 1px solid #e5e5e0;
             border-radius: 10px; padding: 10px 14px; margin-bottom: 16px; font-size: 13px; }
  .geo-bar label { font-size: 11px; color: #777; text-transform: uppercase; letter-spacing: 0.8px; font-weight: 700; }
  .geo-bar select { font-size: 13px; font-weight: 600; padding: 5px 8px; border-radius: 6px; border: 1px solid #ddd; background: #fafaf8; color: #1e2a4a; cursor: pointer; }
  .geo-bar select:disabled { opacity: 0.55; cursor: default; }
  .geo-bar .muted { font-size: 11.5px; }
  .sel-bar { display: grid; grid-template-columns: 1.35fr 1fr 0.9fr auto; gap: 14px; align-items: start;
             background: #fff; border: 1px solid #e5e5e0; border-radius: 10px; padding: 12px 14px; margin-bottom: 16px; }
  .sel-group > label { display: block; font-size: 11px; color: #777; text-transform: uppercase; letter-spacing: 0.8px; font-weight: 700; margin-bottom: 7px; }
  .sel-checkgrid { display: grid; grid-template-columns: repeat(3, 1fr); gap: 3px 12px; max-height: 150px; overflow-y: auto; padding-right: 4px; }
  .sel-check { display: flex; align-items: center; gap: 6px; font-size: 12px; color: #1e2a4a; padding: 2px 0; cursor: pointer; }
  .sel-check input { margin: 0; accent-color: #0f1c2e; }
  .sel-check .muted { font-size: 10.5px; color: #999; font-variant-numeric: tabular-nums; }
  .sel-pills { display: flex; flex-wrap: wrap; gap: 5px; }
  .sel-pill { display: inline-flex; align-items: center; gap: 5px; font-size: 11.5px; padding: 3px 9px; border-radius: 99px;
              border: 1px solid #e0e0da; background: #fafaf8; color: #4a5568; cursor: pointer; user-select: none; }
  .sel-pill input { margin: 0; accent-color: #0f1c2e; }
  .sel-pill.on { border-color: #0f1c2e; background: #0f1c2e; color: #fff; }
  .sel-pill.on input { accent-color: #5eead4; }
  .sel-pill.on .muted { color: #b8c3d8; }
  .sel-radius .radio-row { display: flex; align-items: center; gap: 7px; font-size: 12px; color: #1e2a4a; padding: 2px 0; cursor: pointer; }
  .sel-radius .radio-row input[type=number] { width: 62px; padding: 4px 6px; border: 1px solid #ddd; border-radius: 6px; font-size: 12px; }
  .sel-radius .radio-row input[type=number]:disabled { opacity: 0.45; }
  .sel-radius .radio-row input[type=radio] { accent-color: #0f1c2e; }
  .sel-actions { display: flex; flex-direction: column; gap: 6px; justify-content: center; }
  .sel-actions .btn { padding: 9px 18px; border-radius: 8px; border: none; background: #0f1c2e; color: #fff; font-size: 12.5px; font-weight: 600; cursor: pointer; white-space: nowrap; }
  .sel-actions .btn:disabled { opacity: 0.5; cursor: default; }
  .sel-actions .btn.ghost { background: #f1f1ed; color: #333; }
  @media (max-width: 1000px) { .sel-bar { grid-template-columns: 1fr 1fr; } }
  @media (max-width: 640px) { .sel-bar { grid-template-columns: 1fr; } }
  .card { background: #fff; border: 1px solid #e5e5e0; border-radius: 10px; padding: 14px; }
  .card .n { font-size: 26px; font-weight: 700; letter-spacing: -0.5px; }
  .card .l { font-size: 11px; color: #777; text-transform: uppercase; letter-spacing: 0.8px; }
  .panel { background: #fff; border: 1px solid #e5e5e0; border-radius: 10px; padding: 16px; margin-bottom: 16px; }
  .panel-title { font-size: 13px; text-transform: uppercase; letter-spacing: 0.8px; color: #555; margin: 0 0 12px; }
  .panel-head { display: flex; gap: 10px; align-items: center; margin: 0 0 14px; flex-wrap: wrap; padding-bottom: 12px; border-bottom: 1px solid #f0f0ec; }
  button { background: #1e2a4a; color: #fff; border: none; border-radius: 6px; padding: 8px 14px;
           font-size: 12.5px; font-weight: 600; cursor: pointer; }
  button:hover { background: #2a3760; }
  button:disabled { opacity: 0.55; cursor: default; }
  button.small { padding: 4px 9px; font-size: 11.5px; border-radius: 5px; }
  button.aside-btn { background: #d97706; }
  button.aside-btn:hover { background: #b45309; }
  button.ghost { background: #fff; color: #333; border: 1px solid #ddd; box-shadow: none; }
  button.ghost:hover { background: #f4f4f1; }
  table { width: 100%; border-collapse: collapse; font-size: 12.5px; }
  th { text-align: left; font-size: 11px; text-transform: uppercase; color: #777; letter-spacing: 0.6px;
       padding: 0 8px 8px 0; border-bottom: 1px solid #e5e5e0; }
  td { padding: 7px 8px 7px 0; border-bottom: 1px solid #f0f0ec; vertical-align: middle; }
  tr:last-child td { border-bottom: none; }
  .badge { display: inline-block; padding: 2px 8px; background: #eef7f6; color: #0e7a6f; border-radius: 999px;
           font-size: 11px; font-weight: 600; margin-right: 4px; }
  .aside-tag { display: inline-block; padding: 2px 8px; background: #fff6ea; color: #d97706; border-radius: 999px;
               font-size: 11px; font-weight: 600; margin-right: 4px; }
  .delta.pos { color: #0e7a6f; font-weight: 600; white-space: nowrap; }
  .delta.zero { color: #999; }
  .muted { color: #777; font-size: 11.5px; }
  .sec-h { font-size: 12px; font-weight: 700; color: #333; text-transform: uppercase; letter-spacing: 0.5px; }
  .sec-h .muted { font-weight: 400; text-transform: none; letter-spacing: 0; font-size: 11.5px; }
  .obj-row { display: grid; grid-template-columns: minmax(104px, 1fr) minmax(64px, 1.15fr) 44px 20px; gap: 8px; align-items: center; padding: 7px 0; border-bottom: 1px solid #f0f0ec; }
  .obj-row:last-child { border-bottom: none; }
  .obj-row.readonly { grid-template-columns: minmax(104px, 1fr) 44px; justify-content: space-between; }
  .obj-row .obj-label { font-size: 13px; font-weight: 600; display: flex; align-items: center; gap: 7px; }
  .obj-row .obj-label input[type=checkbox] { width: 15px; height: 15px; accent-color: #0e7a6f; }
  .obj-row .obj-val { font-family: ui-monospace, SFMono-Regular, Menlo, monospace; font-size: 12.5px; color: #0e7a6f; font-weight: 700; text-align: right; }
  .obj-row.readonly .obj-val { color: #0f1c2e; }
  .obj-row input[type=range] { width: 100%; accent-color: #1e2a4a; }
  .obj-row.off input[type=range], .obj-row.off .obj-val, .obj-row.off .obj-label { opacity: 0.4; }
  .payer-roster { background: #fbf9f2; border: 1px solid #ece5d3; border-radius: 12px; padding: 14px 16px; margin-bottom: 16px; }
  .payer-roster .panel-title { margin-bottom: 10px; }
  .payer-rollup { display: flex; flex-wrap: wrap; gap: 10px; margin-bottom: 12px; }
  .payer-rollup .card { flex: 1 1 130px; background: #fff; border-radius: 10px; }
  .payer-rollup .n { color: #0e7a6f; }
  .payer-table { width: 100%; border-collapse: collapse; font-size: 12.5px; }
  .payer-table th { text-align: left; color: #999; font-size: 10.5px; text-transform: uppercase; letter-spacing: 0.06em; padding: 6px 8px 6px 0; border-bottom: 1px solid #e8e0cd; }
  .payer-table td { padding: 7px 8px 7px 0; border-bottom: 1px solid #f2ecdf; vertical-align: middle; }
  .payer-table tr:last-child td { border-bottom: none; }
  .universe-toolbar { display: flex; gap: 8px; align-items: center; flex-wrap: wrap; margin: 10px 0; }
  .universe-toolbar input, .universe-toolbar select {
    padding: 7px 9px; border: 1px solid #d8d0bd; border-radius: 8px; background: #fff;
    color: inherit; font: inherit; font-size: 12.5px; min-width: 150px; flex: 1;
  }
  .universe-toolbar input[type="search"] { flex: 2; min-width: 200px; }
  .universe-toolbar .pager-info { font-size: 11.5px; color: #777; white-space: nowrap; }
  .lob-badge { display: inline-block; background: #eef7f6; color: #0e7a6f; border: 1px solid #b8e2dc; border-radius: 999px; padding: 2px 9px; font-size: 10.5px; font-weight: 600; margin-right: 4px; margin-bottom: 2px; }
  .lob-badge.no-lob { background: #f5f5f3; color: #999; border-color: #e2e2de; font-weight: 400; }
  .lob-edit-btn { border: 1px solid transparent; background: none; color: #0e7a6f; font-size: 10.5px; cursor: pointer; padding: 2px 7px; border-radius: 999px; vertical-align: middle; }
  .lob-edit-btn:hover { border-color: #b8e2dc; background: #eef7f6; }
  .lob-edit { display: flex; flex-wrap: wrap; gap: 4px; align-items: center; }
  .lob-pill { border: 1px solid #d5d0c4; background: #faf8f3; color: #8a8577; border-radius: 999px; padding: 2px 9px; font-size: 10.5px; font-weight: 600; cursor: pointer; }
  .lob-pill.on { background: #0e7a6f; border-color: #0e7a6f; color: #fff; }
  .net-card { border: 1px solid #e5e5e0; border-radius: 10px; padding: 12px 14px; margin: 10px 0; background: #fcfbf8; }
  .net-card-head { display: flex; justify-content: space-between; align-items: center; gap: 10px; margin-bottom: 2px; }
  .lob-new { border: 1px solid #d5d0c4; border-radius: 6px; padding: 3px 7px; font-size: 11px; width: 110px; }
  .muted.in-scope-note { color: #0e7a6f; font-weight: 600; }
  .muted.out-scope-note { color: #c2410c; font-weight: 600; }
  .view-intro { background: #fbf9f2; border: 1px solid #ece5d3; border-radius: 10px; padding: 12px 16px; font-size: 12.5px; line-height: 1.55; color: #4a5568; margin-bottom: 14px; }
  .obj-total { display: flex; gap: 16px; align-items: center; font-size: 11.5px; color: #777; margin-top: 10px; padding-top: 10px; border-top: 1px dashed #e5e5e0; }
  .obj-total b { color: #0e7a6f; }
  .rail .obj-total { display: block; line-height: 1.6; }
  .obj-off-line { font-size: 11.5px; color: #8a939c; margin-top: 7px; }
  .obj-off-line button { margin: 0 3px 0 0; }
  details.sec { border-bottom: 1px solid #f0f0ec; padding-bottom: 12px; margin-bottom: 12px; }
  details.sec:last-of-type { border-bottom: none; padding-bottom: 0; margin-bottom: 0; }
  details.sec summary { list-style: none; cursor: pointer; display: flex; align-items: center; justify-content: space-between; gap: 12px; padding: 2px 0 8px; user-select: none; }
  details.sec summary::-webkit-details-marker { display: none; }
  details.sec .caret { color: #999; font-size: 11px; transition: transform 0.15s; }
  details.sec:not([open]) .caret { transform: rotate(-90deg); }
  #roster-empty { padding: 2px 0 6px; }
  td.num, th.num { width: 34px; min-width: 34px; text-align: center; color: #0e7a6f; font-weight: 700; font-family: ui-monospace, SFMono-Regular, Menlo, monospace; font-size: 11px; white-space: nowrap; }
  td.run { color: #55606e; font-size: 11px; font-family: ui-monospace, SFMono-Regular, Menlo, monospace; white-space: nowrap; }
  .swap-out { background: #fff6ea; color: #b45309; padding: 2px 8px; border-radius: 6px; font-size: 11px; font-weight: 600; }
  .swap-in  { background: #eef7f6; color: #0e7a6f; padding: 2px 8px; border-radius: 6px; font-size: 11px; font-weight: 600; }
  .swap-arrow { color: #999; margin: 0 6px; font-weight: 700; }
  #plan-section { border-bottom: 1px solid #f0f0ec; padding-bottom: 12px; margin-bottom: 12px; }
  #plan-section .sec-h { margin-bottom: 8px; }
  .final-line { background: #0f1c2e; color: #fff; border-radius: 8px; padding: 10px 14px; font-size: 12px; margin-top: 10px; }
  .final-line .muted { color: #8d99ae; }
  .final-line strong { color: #5eead4; }
  .row-actions button { margin-right: 6px; }
  #log { background: #0f1c2e; color: #b8c3d8; border-radius: 8px; padding: 12px 16px; font-size: 11.5px;
        font-family: ui-monospace, SFMono-Regular, Menlo, monospace; white-space: pre-wrap;
        max-height: 180px; overflow: auto; }

  /* U3 design tokens: one metric strip per view, a right rail, compact tables.
     Lists never sit inline in a table cell again — counts carry the list in title. */
  .strip { display: flex; flex-wrap: wrap; background: #fff; border: 1px solid #e5e5e0;
           border-radius: 10px; margin-bottom: 14px; overflow: hidden; }
  .strip .s { flex: 1 1 0; min-width: 132px; padding: 11px 14px; border-right: 1px solid #eceae4; }
  .strip .s:last-child { border-right: none; }
  .strip .v { font-size: 19px; font-weight: 700; letter-spacing: -0.4px; color: #0e7a6f; }
  .strip .v small { font-size: 11.5px; font-weight: 600; color: #8a939c; }
  .strip .k { font-size: 11px; color: #55606b; margin-top: 1px; }
  .split { display: grid; grid-template-columns: minmax(0,1fr) 262px; gap: 14px; align-items: start; }
  @media (max-width: 1180px) { .split { grid-template-columns: 1fr; } }
  .rail { display: flex; flex-direction: column; gap: 12px; }
  .rail .panel { margin-bottom: 0; }
  .rail .panel h3 { font-size: 11.5px; text-transform: uppercase; letter-spacing: .7px;
                    color: #555; margin: 0 0 8px; }
  .lines { display: flex; flex-direction: column; gap: 7px; }
  .line { display: flex; justify-content: space-between; gap: 10px; font-size: 12.5px; }
  .line b { font-variant-numeric: tabular-nums; }
  .hint { font-size: 11.5px; color: #8a939c; margin: 9px 0 0; line-height: 1.5; }
  .compact td { height: 32px; padding: 7px 8px 7px 0; }
  .compact th.num, .compact td.num { text-align: right; font-variant-numeric: tabular-nums;
                                     white-space: nowrap; }
  .compact td.nm { max-width: 250px; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
  .compact th { white-space: nowrap; }
  .compact th.num { white-space: normal; }
  .compact td.num .muted { font-size: 11px; }
  .compact td.num { padding: 6px 8px; }
  .compact td .lob-badge { white-space: nowrap; display: inline-block; margin: 0 3px 2px 0; }
  .lob-badge.reach { border-style: dashed; color: #8a939c; background: #f4f4f2; }
  .cnt { border-bottom: 1px dotted #c8ccd0; cursor: help; white-space: nowrap; padding-left: 5px; }
  .tabs { display: flex; gap: 2px; border-bottom: 1px solid #eceae4; margin-bottom: 12px; }
  .tabs button { background: none; color: #666; border: none; border-bottom: 2px solid transparent;
                 padding: 7px 12px; font-size: 12px; font-weight: 600; }
  .tabs button:hover { background: none; color: #0e7a6f; }
  .tabs button.on { color: #0e7a6f; border-bottom-color: #0e7a6f; }
  .status { margin-left: auto; font-size: 11.5px; color: #8a939c; display: flex; gap: 8px;
            align-items: center; white-space: nowrap; }
  .status .dot { width: 7px; height: 7px; border-radius: 99px; background: #16a34a; display: inline-block; }
  .status b { font-size: 12px; font-weight: 700; letter-spacing: 0.2px; color: #0e7a6f; }
  .status .logline { max-width: 340px; overflow: hidden; text-overflow: ellipsis; }
  .status.busy .dot { background: #d97706; animation: statusPulse 1.1s ease-in-out infinite; }
  .status.busy b { color: #b45309; }
  .status.err .dot { background: #dc2626; }
  .status.err b { color: #b91c1c; }
  @keyframes statusPulse { 0%, 100% { opacity: 1; } 50% { opacity: 0.3; } }
  .infobtn { border: 1px solid #e5e5e0; background: #fff; color: #8a939c; border-radius: 99px;
             width: 19px; height: 19px; padding: 0; font-size: 11px; line-height: 1; cursor: pointer; }
  .infobtn:hover { background: #fff; color: #0e7a6f; }
  .defline { font-size: 12.5px; color: #55606b; margin: 2px 0 6px; }
  .scoreline { display: flex; gap: 16px; align-items: baseline; font-size: 12px; margin-top: 8px;
               padding-top: 8px; border-top: 1px dashed #eceae4; color: #55606b; flex-wrap: wrap; }
  .scoreline b { font-size: 15px; font-variant-numeric: tabular-nums; color: #1a1a1a; }
  .planbar { background: #0f1c2e; color: #dfe6f0; border-radius: 8px; padding: 9px 13px;
             font-size: 12px; margin-top: 10px; }
  .planbar b { color: #5eead4; }
  .tgl { display: inline-flex; align-items: center; gap: 6px; font-size: 12px; color: #55606b;
         border: 1px solid #e5e5e0; border-radius: 7px; padding: 5px 9px; background: #fff;
         cursor: pointer; }
  .tgl input { margin: 0; }
  .net-card { border-left: 3px solid #0e7a6f; }
  .net-card.unscored { border-left-color: #d9b98c; }
</style>
</head>
<body>
  <aside class="sidebar">
    <div class="brand">
      <h1>Roster Optimizer</h1>
      <div class="brand-sub">Native C++ · coverage engine</div>
    </div>
    <nav class="nav">
      <a class="nav-item active" data-view="roster" href="#"><span class="icon">◐</span>Roster</a>
      <a class="nav-item" data-view="networks" href="#"><span class="icon">◎</span>Networks</a>
      <a class="nav-item" data-view="optimization" href="#"><span class="icon">⚙</span>Optimization<span class="badge">soon</span></a>
      <a class="nav-item" data-view="universe" href="#"><span class="icon">⚕</span>Healthcare Universe</a>
      <a class="nav-item" data-view="docs" href="#"><span class="icon">▤</span>Documentation</a>
    </nav>
    <div class="side-foot">Real CMS data — 264,731 entities · 2.17M members<br>Native C++ bitset engine · no cloud dependency</div>
  </aside>

  <main class="main">
  <div class="main-head">
    <h1 id="view-title">Roster</h1>
    <p class="sub" id="view-subtitle">Payer-level master roster · contracted entities × LOBs</p>
    <div class="status" id="app-status"></div>
  </div>

  <div class="view active" data-view="roster">
  <div class="strip" id="payer-strip"></div>
  <div class="split">
    <div class="payer-roster" id="payer-roster" style="margin-bottom:0">
      <h2 class="panel-title">Payer roster <span class="muted" id="payer-count"></span>
        <button class="infobtn" title="Every contracted entity across the payer, tagged with line of business. Geography and specialty scope live on the network, not here.">i</button>
      </h2>
      <table class="payer-table compact" id="payer-table">
        <thead><tr><th>Entity</th><th>LOB</th>
          <th class="num" title="records inside a network this entity belongs to that sit within the radius in force of at least one member of that network; union across networks, deduplicated">Servicing</th>
          <th class="num" title="distinct members of those networks within that radius of at least one of this entity's records">Members served</th>
          <th>Specialties</th><th>Counties</th><th>Network</th><th></th></tr></thead>
        <tbody id="payer-rows"></tbody>
      </table>
      <div class="muted" id="payer-empty" style="padding: 8px 0;">— no payer roster contracted yet —</div>
      <p class="hint">Hover a count for the per-network breakdown. <strong>Servicing providers</strong> counts records inside a network the entity belongs to that reach at least one of that network's members within its radius; <strong>Members served</strong> counts the members reached — that is the number that shows a real gap. A network name followed by <em>?</em> reaches the entity but the entity is not in it.</p>
    </div>
    <div class="rail" id="roster-rail"></div>
  </div>
  </div><!-- /view[roster] -->

  <div class="view" data-view="networks">
    <div class="panel">
      <h2 class="panel-title" style="display:flex;align-items:center;gap:10px">Networks
        <button class="small" id="net-new">+ New network</button>
        <button class="infobtn" title="A network is a stored definition — geography, specialties, LOBs, the radius rule in force, objective weights, network weight. Its score is computed once and stored; it is re-computed when the entities in the network change, not on every page load.">i</button></h2>
      <div id="net-suite-summary" style="margin-bottom:12px"></div>
      <div id="net-empty" class="muted">No networks yet — create the first one.</div>
      <div id="net-list"></div>
    </div>

    <div class="panel" id="net-editor-panel" style="display:none">
      <h2 class="panel-title" id="net-editor-title">New network</h2>
      <div class="net-form">
        <div class="sel-group" style="margin-bottom:10px">
          <label>Name</label>
          <input type="text" id="net-name" placeholder="e.g. SE Michigan — Commercial" size="34">
        </div>
        <div class="sel-group" style="margin-bottom:10px">
          <label>States <span class="muted">type + Enter to add · click a chip to remove</span></label>
          <input type="text" id="net-state-input" list="net-state-list" placeholder="add state…" autocomplete="off" size="14">
          <datalist id="net-state-list"></datalist>
          <div id="net-state-chips" style="margin-top:5px"></div>
        </div>
        <div class="sel-group" style="margin-bottom:10px">
          <label>Counties <span class="muted">type + Enter to add · click a chip to remove · none selected = all in state</span></label>
          <input type="text" id="net-county-input" list="net-county-list" placeholder="add county…" autocomplete="off" size="22">
          <datalist id="net-county-list"></datalist>
          <div id="net-county-chips" style="margin-top:5px"></div>
        </div>
        <div class="sel-group" style="margin-bottom:10px">
          <label>Specialties <span class="muted">none selected = all</span></label>
          <div id="net-specialties" class="sel-pills"></div>
        </div>
        <div class="sel-group" style="margin-bottom:10px">
          <label>Target LOBs <span class="muted">none selected = all LOBs</span></label>
          <div id="net-lobs" class="sel-pills"></div>
        </div>
        <div class="sel-group" style="margin-bottom:10px">
          <label>Radius</label>
          <label class="radio-row"><input type="radio" name="net-radius-mode" value="global" checked> Global radius — one value for every cell in the network
            <input type="number" id="net-radius-miles" min="1" max="100" step="1" value="15"> mi</label>
          <label class="radio-row"><input type="radio" name="net-radius-mode" value="county_type"> County-type radii — one editable value per county type</label>
          <div id="net-radii-grid" style="display:none;margin:4px 0 2px 18px"></div>
        </div>
        <div class="sel-group" style="margin-bottom:10px">
          <label>Objective — adequacy + access weights must sum to 1 <span class="muted">(stored, not yet scored)</span></label>
          <div id="net-weights"></div>
        </div>
        <div class="sel-group" style="margin-bottom:10px">
          <label>Network weight <span class="muted" title="How much this network counts in the objective across all your networks — its share of the collective optimization once the roster optimizer scores the whole suite together (Phase 3). Higher weight = more influence; equal weights = all networks matter equally.">ℹ relative importance in the all-networks objective (used by the collective optimizer)</span></label>
          <input type="number" id="net-suite-weight" min="0" max="10" step="0.1" value="1" size="4">
        </div>
        <div class="sel-actions" style="margin-top:12px">
          <button id="net-save" class="btn">Save network</button>
          <button id="net-cancel" class="btn ghost">Cancel</button>
        </div>
      </div>
    </div>

  </div><!-- /view[networks] -->

  <div class="view" data-view="optimization">
    <div class="panel" style="max-width:880px">
      <h2 class="panel-title">Under construction</h2>
      <p class="sub" style="margin:8px 0 16px">The optimization section — a single shared roster,
      its objectives, the candidate lists and the plan — is switched off while the basics are settled.
      Nothing in this section runs, and nothing anywhere runs by itself: no optimization, no
      automatic rescoring.</p>
      <div class="strip">
        <div class="s"><div class="v">Roster</div><div class="k">contract entities and LOBs — working</div></div>
        <div class="s"><div class="v">Networks</div><div class="k">save a definition, score it, stored scores — working</div></div>
        <div class="s"><div class="v">Universe</div><div class="k">browse every entity — working</div></div>
      </div>
      <p class="hint" style="margin-top:16px">Two decisions decide what comes back here:
        <b>one roster</b> — the tab will show and score exactly your contracted list, so Add / Remove
        there change the contracts themselves instead of a throwaway copy; and the
        <b>combined score across networks</b> — one number weighted by each network's weight, which needs
        a rule for an entity that helps more than one network.</p>
      <p class="hint">A network's own score is unaffected: press <i>Score this network now</i> on a
      network, and it is stored and reused until its entities, radius rule or objective change.</p>
    </div>
  </div><!-- /view[optimization] -->

  <div class="view" data-view="universe">
    
    <div class="strip" id="universe-strip"></div>
    <div class="payer-roster" id="universe-panel" style="margin-bottom:0">
      <h2 class="panel-title">Healthcare Universe <span class="muted" id="universe-count"></span>
        <button class="infobtn" title="Every entity nationwide, independent of the geography scope — the scope only drives live scoring. LOB tags are contract-level and live on the roster, so the universe shows none. Add contracts an entity to the payer roster; out-of-scope entities go live in the engine the moment a geography covers them.">i</button>
      </h2>
      <div class="universe-toolbar" id="universe-toolbar">
        <input type="search" id="uni-q" placeholder="Search entity name (filters as you type)…">
        <select id="uni-state"><option value="">All states</option></select>
        <select id="uni-specialty"><option value="">All specialties</option></select>
        <select id="uni-sort" title="Order of the list">
          <option value="providers">Most providers</option>
          <option value="providers_asc">Fewest providers</option>
          <option value="name">Name A–Z</option>
        </select>
        <input type="search" id="uni-county" list="uni-county-list" placeholder="County (e.g. wayne)…">
        <datalist id="uni-county-list"></datalist>
        <button class="small" id="uni-apply">Apply</button>
        <button class="small ghost" id="uni-reset">Reset</button>
        <button class="small ghost" id="uni-prev">‹ Prev</button>
        <button class="small ghost" id="uni-next">Next ›</button>
        <span class="pager-info" id="uni-page-info"></span>
      </div>
      <table class="payer-table compact" id="universe-table">
        <thead><tr><th>Entity</th><th class="num">Providers</th>
          <th>Specialties</th><th>Counties</th><th>States</th><th></th></tr></thead>
        <tbody id="universe-rows"></tbody>
      </table>
      <div class="muted" id="universe-empty" style="padding: 8px 0;">— empty —</div>
    </div>
  </div><!-- /view[universe] -->

  <div class="view" data-view="docs">
    <div class="doc-tabs" id="doc-tabs"></div>
    <div id="doc-body" style="margin-top:14px"></div>
  </div><!-- /view[docs] -->

  </main><!-- /main -->

<script>
const state = { distance_weight: 0, weights: {}, county_type_radii: {}, providers: 0, members: 0, log: '', scope: null, payer_roster: [], payer_rollup: null, universe_rows: [], universe_total: 0, universe_offset: 0, universe_limit: 50, universe_q: '', universe_state: '', universe_specialty: '', universe_county: '', universe_rollup: null, universe_sort: 'providers', networks: [] };
let lobEdit = null;  // { entity, lobs } — inline LOB editor on the Roster page
function pct(x) { return (x === null || x === undefined) ? '—' : Number(x).toFixed(2) + '%'; }
function esc(s) { return String(s).replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;'); }

const VIEW_TITLES = { roster: 'Roster', networks: 'Networks', optimization: 'Optimization · under construction', universe: 'Healthcare Universe', docs: 'Documentation' };
const VIEW_SUBS = {
  roster: 'Payer-level master roster · contracted entities × LOBs',
  networks: 'Network definitions — each with its own geography, specialties, radius rule and objective',
  optimization: 'Under construction — nothing here runs; contract entities on Roster, score networks on Networks',
  universe: 'The full available universe — every entity the payer could contract from',
  docs: 'How this system is built — diagrams first',
};

function showView(name) {
  document.querySelectorAll('.sidebar .nav-item').forEach(el => {
    el.classList.toggle('active', el.dataset.view === name);
  });
  document.querySelectorAll('.view').forEach(el => {
    el.classList.toggle('active', el.dataset.view === name);
  });
  const title = document.getElementById('view-title');
  if (title) title.textContent = VIEW_TITLES[name] || 'Roster';
  const sub = document.getElementById('view-subtitle');
  if (sub) sub.textContent = VIEW_SUBS[name] || '';
}

document.querySelectorAll('.sidebar .nav-item').forEach(el => {
  el.addEventListener('click', (e) => {
    e.preventDefault();
    showView(el.dataset.view);
  });
});

// Deep link: /#docs, /#roster, /#universe … opens that view on load.
// A second segment picks a Documentation sub-tab: /#docs/scoring
(function openLinkedView() {
  const parts = (location.hash || '').replace(/^#/, '').split('/');
  const want = parts[0];
  if (!want) return;
  // The nav click handlers are attached inside DOMContentLoaded — a click fired
  // at parse time lands on nothing, so the deep link has to wait for them.
  const go = () => {
    const nav = document.querySelector('.nav-item[data-view="' + want + '"]');
    if (nav) nav.click();
    // A second segment on #networks opens that network's membership panel, once the
    // async network list has actually rendered (/api/networks takes a couple seconds).
    if (want === 'networks' && parts[1]) {
      let tries = 0;
      const open = () => {
        const btn = document.querySelector('button[data-detail="' + parts[1] + '"]');
        if (btn) { btn.click(); return; }
        if (++tries < 40) setTimeout(open, 250);
      };
      open();
    }
  };
  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', go);
  else go();
})();

// ---- Documentation sub-tabs -------------------------------------------------
// To add a section: append one entry to DOC_TABS and write its render fn.
const DOC_TABS = [
  { id: 'hardware',  label: 'Hardware Stack',  render: renderDocHardware },
  { id: 'datalayer', label: 'Data Layer',      render: renderDocDataLayer },
  { id: 'scoring',   label: 'Scoring Engine',  render: renderDocScoring },
];
// Still the default selection even though it now sits last in the strip.
let docTab = 'scoring';

function renderDocs() {
  const bar = document.getElementById('doc-tabs');
  const body = document.getElementById('doc-body');
  if (!bar || !body) return;
  // Deep link: /#docs/scoring · /#docs/hardware · /#docs/datalayer (one-shot)
  const parts = (location.hash || '').split('/');
  if (parts[0] === '#docs' && parts[1]) {
    docTab = parts[1].replace(/[^a-z]/g, '');
    history.replaceState(null, '', '#docs');
  }
  bar.innerHTML = '';
  for (const t of DOC_TABS) {
    const b = document.createElement('div');
    b.className = 'doc-tab' + (t.id === docTab ? ' on' : '');
    b.textContent = t.label;
    b.addEventListener('click', () => { docTab = t.id; renderDocs(); });
    bar.appendChild(b);
  }
  body.innerHTML = (DOC_TABS.find(t => t.id === docTab) || DOC_TABS[0]).render();
}

function fig(title, svg) { return `<div class="doc-fig"><h3>${title}</h3>${svg}</div>`; }
function svgText(x, y, s, attrs) {
  return `<text x="${x}" y="${y}" ${attrs ? `style="${attrs}"` : ''}>${s}</text>`;
}
function svgCard(x, y, w, h, stroke) {
  return `<rect x="${x}" y="${y}" width="${w}" height="${h}" rx="10" fill="#fff" stroke="${stroke || '#c3d2ce'}" stroke-width="1.4"/>`;
}
function svgArrow(x1, y1, x2, y2, dashed) {
  return `<line x1="${x1}" y1="${y1}" x2="${x2}" y2="${y2}" stroke="#0e7a6f" stroke-width="1.6" ${dashed ? 'stroke-dasharray="5 4"' : ''} marker-end="url(#docArrow)"/>`;
}
const SVG_DEFS = `<defs><marker id="docArrow" viewBox="0 0 10 10" refX="9" refY="5" markerWidth="7" markerHeight="7" orient="auto-start-reverse"><path d="M0,0 L10,5 L0,10 z" fill="#0e7a6f"/></marker></defs>`;
const T_TITLE = 'font-size:14px;font-weight:700;fill:#0b5d54';
const T_SUB = 'font-size:11.5px;fill:#5c6b6a';
const T_BODY = 'font-size:11.5px;fill:#31423f';
const T_LBL = 'font-size:10.5px;fill:#0e7a6f;font-weight:600';

// The two county maps in the Scoring Engine figures draw from a content asset,
// not app state: docs/assets/geo_figure.json (member/provider coordinates for one
// Wayne and one Washtenaw cardiology cell). It is fetched once, on first need.
let GEO = null;
let geoLoading = false;
function loadGeoFigure() {
  if (GEO || geoLoading) return;
  geoLoading = true;
  fetch('/assets/geo-figure.json').then(r => {
    if (!r.ok) throw new Error('HTTP ' + r.status);
    return r.json();
  }).then(d => { GEO = d; geoLoading = false; renderDocs(); })
    .catch(() => { geoLoading = false; });
}
  const N7 = {"network":{"id":7,"name":"Test MI Comm","state":"mi","counties":["washtenaw","wayne"],"specialties":["cardiology","family_medicine"],"lob":["commercial"],"radius_mode":"global","radius":15.0},"one":{"cells":[{"county":"washtenaw","spec":"cardiology","r":15.0,"r_dataset":30.0,"rho":22.7,"reach":37.7,"members":1469,"reach_providers":105,"covering":101,"covered_members":1465,"frac":0.9973,"in_county_providers":138,"entities_covering":1},{"county":"washtenaw","spec":"family_medicine","r":15.0,"r_dataset":15.0,"rho":22.7,"reach":37.7,"members":1469,"reach_providers":54,"covering":51,"covered_members":1465,"frac":0.9973,"in_county_providers":282,"entities_covering":1},{"county":"wayne","spec":"cardiology","r":15.0,"r_dataset":45.0,"rho":21.6,"reach":36.6,"members":8762,"reach_providers":104,"covering":104,"covered_members":4431,"frac":0.5057,"in_county_providers":371,"entities_covering":1},{"county":"wayne","spec":"family_medicine","r":15.0,"r_dataset":30.0,"rho":21.6,"reach":36.6,"members":8762,"reach_providers":53,"covering":52,"covered_members":2804,"frac":0.32,"in_county_providers":964,"entities_covering":1}],"adequacy":70.51,"access_mi":9.57},"universe":{"cells":[{"county":"washtenaw","spec":"cardiology","r":15.0,"r_dataset":30.0,"rho":22.7,"reach":37.7,"members":1469,"reach_providers":605,"covering":358,"covered_members":1465,"frac":0.9973,"in_county_providers":138,"entities_covering":127},{"county":"washtenaw","spec":"family_medicine","r":15.0,"r_dataset":15.0,"rho":22.7,"reach":37.7,"members":1469,"reach_providers":1423,"covering":878,"covered_members":1469,"frac":1.0,"in_county_providers":282,"entities_covering":363},{"county":"wayne","spec":"cardiology","r":15.0,"r_dataset":45.0,"rho":21.6,"reach":36.6,"members":8762,"reach_providers":718,"covering":709,"covered_members":8762,"frac":1.0,"in_county_providers":371,"entities_covering":235},{"county":"wayne","spec":"family_medicine","r":15.0,"r_dataset":30.0,"rho":21.6,"reach":36.6,"members":8762,"reach_providers":1630,"covering":1551,"covered_members":8762,"frac":1.0,"in_county_providers":964,"entities_covering":625}],"adequacy":99.93,"access_mi":1.79,"entities":817,"provider_rows":3165},"stored":{"adequacy":67.35,"access":88.8,"weighted":73.78,"scored_at":"2026-12-02 01:56:21","hash":"3895a2d047f5","entities":1,"provider_rows":1755,"radius_text":"15 mi \u2014 every cell","weights":{"adequacy":0.7,"distance":0.3,"columns":{}}},"members_net":[{"id":2092,"name":"REGENTS OF THE UNIVERSITY OF MICHIGAN (Organization-1003878539)","rows":139,"specs":2}],"rows_by_spec":[{"specialty":"internal_medicine","rows":376},{"specialty":"pediatrics","rows":251},{"specialty":"neurology","rows":100},{"specialty":"cardiology","rows":89},{"specialty":"obstetrics_gynecology","rows":70},{"specialty":"family_medicine","rows":50},{"specialty":"orthopedics","rows":28},{"specialty":"psychiatry","rows":5}]};

function renderDocScoring() {
  if (!GEO) {
    loadGeoFigure();
    return '<div class="soon"><h2>Loading figure data…</h2><p>The county maps in these '
      + 'figures draw from <code>/assets/geo-figure.json</code>. This tab repaints when it '
      + 'arrives.</p></div>';
  }
  // =============================================================== STEP 0 · the journey
  const nodes = [
    ['network', 'Test MI Comm', '2 counties · 2 specialties · r 15'],
    ['cells', '4 cells', 'county × specialty'],
    ['people', '20,462 visits', '10,231 members × 2 specialties'],
    ['reach', '3,165 providers', '718 reach one Wayne cell'],
    ['score', '70.5 → 99.9', 'same cells, different roster'],
    ['hardware', '48.2M → 23.6M', 'pair tests, no trig'],
  ];
  let J = '';
  nodes.forEach(([k, big, sub], i) => {
    const x = 40 + i * 152;
    J += svgCard(x, 54, 138, 92, i === 4 ? '#0e7a6f' : '#c3d2ce');
    J += `<rect x="${x}" y="54" width="138" height="4" rx="2" fill="${['#8fa3a0', '#0e7a6f', '#0e7a6f', '#0e7a6f', '#b45309', '#31423f'][i]}"/>`;
    J += svgText(x + 10, 76, `STEP ${i + 1} · ${k.toUpperCase()}`, 'font-size:8.5px;font-weight:700;fill:#0e7a6f;letter-spacing:0.06em');
    J += svgText(x + 10, 100, big, 'font-size:14px;font-weight:700;fill:#0b5d54');
    J += svgText(x + 10, 128, sub, 'font-size:9px;fill:#5c6b6a');
    if (i < 5) J += svgArrow(x + 141, 100, x + 188, 100);
  });
  J += svgText(40, 178, 'One real network (fixture snapshot, 2026-12-01) from data/roster_real.db, followed all the way down to the cores that run it.', T_SUB);
  const f0 = `<svg viewBox="0 0 960 196" role="img" aria-label="journey">${SVG_DEFS}${J}</svg>`;

  // =============================================================== STEP 1 · network → cells
  const net = N7.network;
  let S1 = svgText(40, 40, 'THE NETWORK DEFINES THE CELLS — AND THE RADIUS', 'font-size:10.5px;font-weight:700;fill:#0e7a6f;letter-spacing:0.08em');
  S1 += svgCard(40, 62, 300, 292);
  S1 += svgText(56, 86, net.name, 'font-size:13px;font-weight:700;fill:#0b5d54');
  const sc = N7.stored, mem = N7.members_net, shortName = n => n.split(' (')[0];
  const specRows = N7.rows_by_spec.filter(r => net.specialties.includes(r.specialty))
    .map(r => r.specialty + ' ' + r.rows).join(' · ');
  const w = sc.weights;
  const defRows = [
    ['state', net.state, 'k'], ['counties', net.counties.join(', '), 'k'],
    ['specialties', net.specialties.join(', '), 'k'], ['LOB', net.lob.join(', '), 'k'],
    ['network radius', net.radius + ' mi — every cell', 'hot'],
    ['', 'one radius, set on the network row; it replaces the per-cell build radii.', 'g'],
    ['', 'exactly one radius rule is ever in force — never both', 'g'],
    ['in this network', mem.length + ' contracted entity', 'hot'],
    ['', mem.map(m => shortName(m.name)).join(', '), 'g'],
    ['providers within scope', mem.reduce((a, m) => a + m.rows, 0).toLocaleString(), 'k'],
    ['', "inside the geography + specialties: " + specRows, 'g'],
    ['stored score', sc.adequacy + ' adequacy · ' + sc.access + ' access', 'k'],
    ['', 'weighted ' + sc.weighted + ' at ' + w.adequacy + ' / ' + w.distance +
     ' · scored on demand from the network page', 'g'],
    ['', 'scored ' + sc.scored_at.slice(0, 16) + ' · hash ' + sc.hash, 'g'],
  ];
  defRows.forEach(([k, v, kind], i) => {
    const y = 106 + i * 16;
    if (kind === 'g') { S1 += svgText(64, y, v, 'font-size:8.5px;fill:#8fa3a0'); return; }
    S1 += svgText(56, y, k, 'font-size:9.5px;fill:#8fa3a0');
    S1 += svgText(164, y, v, kind === 'hot' ? 'font-size:9.5px;font-weight:700;fill:#b45309'
      : kind === 'amb' ? 'font-size:9.5px;font-weight:700;fill:#5c6b6a' : 'font-size:9.5px;fill:#31423f');
  });
  S1 += svgArrow(344, 170, 366, 170);
  const tile = (key, x, y, w) => {
    const g = GEO[key], st = g.stats;
    const hh = g.hh, hw = g.hw, h = w * hh / hw;
    const PX = lon => x + (lon - (g.c[0] - hw)) / (2 * hw) * w, PY = lat => y + ((g.c[1] + hh) - lat) / (2 * hh) * h;
    let o = `<rect x="${x}" y="${y}" width="${w}" height="${h}" rx="8" fill="#f6f9f8" stroke="#d3e0dd" stroke-width="1.1"/>`;
    for (const p of g.members) o += `<circle cx="${PX(p[0]).toFixed(1)}" cy="${PY(p[1]).toFixed(1)}" r="1.5" fill="#7d918e"/>`;
    o += svgText(x + 10, y + 18, st.county, 'font-size:11px;font-weight:700;fill:#0b5d54');
    o += svgText(x + 10, y + h - 10, st.members.toLocaleString() + ' members', 'font-size:9.5px;fill:#5c6b6a');
    return { svg: o, h };
  };
  const tW = tile('wayne', 372, 62, 218), tA = tile('washtenaw', 610, 62, 218);
  S1 += tW.svg + tA.svg;
  S1 += svgText(372, 62 + tW.h + 18, 'each county is scored once per specialty — members are shared, cells are not', 'font-size:9.5px;fill:#5c6b6a');
  S1 += svgText(40, 368, 'the universe — 817 entities / 3,165 providers that COULD be contracted — is the search space,', 'font-size:9.5px;fill:#5c6b6a');
  S1 += svgText(40, 382, 'not this network. steps 2 to 4 sweep it; the score above belongs to the contracted entities only.', 'font-size:9.5px;fill:#5c6b6a');
  const chips = [['wayne', 'cardiology', '8,762'], ['wayne', 'family medicine', '8,762'],
                 ['washtenaw', 'cardiology', '1,469'], ['washtenaw', 'family medicine', '1,469']];
  S1 += svgText(40, 404, 'the four cells this network will score', 'font-size:10.5px;font-weight:700;fill:#0b5d54');
  chips.forEach(([cty, spec, nmem], i) => {
    const x = 40 + i * 224;
    S1 += svgCard(x, 416, 214, 76, '#c3d2ce');
    S1 += `<rect x="${x}" y="416" width="214" height="4" rx="2" fill="#0e7a6f"/>`;
    S1 += svgText(x + 12, 440, `${cty} × ${spec}`, 'font-size:10.5px;font-weight:700;fill:#0b5d54');
    S1 += svgText(x + 12, 458, nmem + ' members', 'font-size:9.5px;fill:#31423f');
    S1 += svgText(x + 12, 476, 'scored at the network radius: 15 mi', 'font-size:9px;fill:#8a5a2b');
    if (i < 3) S1 += svgArrow(x + 216, 454, x + 222, 454);
  });
  S1 += svgText(40, 534, '2 counties × 2 specialties = 4 cells · 20,462 member-visits. Network 8 is the same machinery at 736 cells and 41,059 visits — cell count is the cost driver.', T_BODY);
  const f1 = `<svg viewBox="0 0 960 552" role="img" aria-label="network to cells">${SVG_DEFS}${S1}</svg>`;

  // =============================================================== STEP 2 · inside a cell
  const geoPanel = (g, x, y, w) => {
    const st = g.stats, c = g.c, hw = g.hw, hh = g.hh, h = w * hh / hw;
    const PX = lon => x + (lon - (c[0] - hw)) / (2 * hw) * w;
    const PY = lat => y + ((c[1] + hh) - lat) / (2 * hh) * h;
    const kdeg = h / (2 * hh), rp = (st.r / 69.0) * kdeg, rpr = (st.reach / 69.0) * kdeg;
    const cx = PX(c[0]), cy = PY(c[1]);
    let o = `<rect x="${x}" y="${y}" width="${w}" height="${h}" rx="8" fill="#fbfcfb" stroke="#d3e0dd" stroke-width="1.2"/>`;
    o += `<circle cx="${cx}" cy="${cy}" r="${rpr.toFixed(1)}" fill="none" stroke="#8fa3a0" stroke-width="1.3" stroke-dasharray="6 5"/>`;
    o += `<circle cx="${cx}" cy="${cy}" r="${rp.toFixed(1)}" fill="rgba(14,122,111,0.07)" stroke="#0e7a6f" stroke-width="1.6"/>`;
    for (const p of g.members) o += `<circle cx="${PX(p[0]).toFixed(1)}" cy="${PY(p[1]).toFixed(1)}" r="1.1" fill="#9aa7a5"/>`;
    for (const p of g.noncov) o += `<circle cx="${PX(p[0]).toFixed(1)}" cy="${PY(p[1]).toFixed(1)}" r="2.6" fill="#fff" stroke="#8fa3a0" stroke-width="1.2"/>`;
    for (const p of g.covState) o += `<circle cx="${PX(p[0]).toFixed(1)}" cy="${PY(p[1]).toFixed(1)}" r="2.8" fill="#fff" stroke="#b45309" stroke-width="1.6"/>`;
    for (const p of g.covOut) o += `<circle cx="${PX(p[0]).toFixed(1)}" cy="${PY(p[1]).toFixed(1)}" r="2.8" fill="#fff" stroke="#0e7a6f" stroke-width="1.6"/>`;
    for (const p of g.covIn) o += `<circle cx="${PX(p[0]).toFixed(1)}" cy="${PY(p[1]).toFixed(1)}" r="2.6" fill="#0e7a6f"/>`;
    for (const p of g.roster) o += `<rect x="${(PX(p[0]) - 3).toFixed(1)}" y="${(PY(p[1]) - 3).toFixed(1)}" width="6" height="6" rx="1" fill="#16243d" stroke="#ffffff" stroke-width="1"/>`;
    const sb = 5 / 69.0 * kdeg;
    o += `<line x1="${x + 14}" y1="${y + h - 16}" x2="${(x + 14 + sb).toFixed(1)}" y2="${y + h - 16}" stroke="#31423f" stroke-width="1.6"/>`;
    o += svgText(x + 14, y + h - 22, '5 mi', 'font-size:9px;fill:#31423f');
    o += svgText(cx - 30, cy - rp - 12, 'r 15 · adequacy test', 'font-size:9.5px;font-weight:700;fill:#0b5d54;stroke:#ffffff;stroke-width:4;paint-order:stroke');
    o += svgText(cx + rpr - 116, cy - rpr + 13, `r+ρ ${st.reach} · sweep`, 'font-size:9.5px;font-weight:700;fill:#5c6b6a;stroke:#ffffff;stroke-width:4;paint-order:stroke');
    return { svg: o, h };
  };
  const pW = geoPanel(GEO.wayne, 40, 76, 430), pA = geoPanel(GEO.washtenaw, 500, 76, 420);
  let S2 = svgText(40, 40, 'INSIDE ONE CELL — MEMBERS, PROVIDERS, AND THE RADIUS THAT DECIDES', 'font-size:10.5px;font-weight:700;fill:#0e7a6f;letter-spacing:0.08em');
  S2 += svgText(40, 62, 'scoring runs on the network: cell → its members → providers that service the cell · one sweep feeds both scores · the r test decides coverage', T_SUB);
  S2 += pW.svg + pA.svg;
  const base2 = 76 + Math.max(pW.h, pA.h);
  const stW = GEO.wayne.stats, stA = GEO.washtenaw.stats;
  const cap = (x, lines) => lines.map(([t, style, dy], i) => svgText(x, base2 + 20 + i * dy, t, style)).join('');
  S2 += cap(40, [['wayne × cardiology — pool = the network universe', T_TITLE, 19],
                 [`sweep r+ρ ${stW.reach} mi → ${stW.reach_providers} candidates → ${stW.covering} pass the r 15 test`, T_BODY, 18],
                 ['adequacy reads the pass/fail bit → 8,762 / 8,762 members covered', 'font-size:11.5px;font-weight:700;fill:#0b5d54', 17],
                 ['access reads the nearest distance → mean 1.49 mi, furthest member 6.3 mi', 'font-size:11.5px;font-weight:700;fill:#0b5d54', 16],
                 ['371 in Wayne · 338 in other counties · 56 entities reach Wayne from outside only', 'font-size:11px;fill:#8a5a2b', 16],
                 ['squares = one-entity roster: 104 providers → 4,431 / 8,762, mean 13.93 mi', 'font-size:11px;fill:#b45309', 16],
                 ['the cell is the network’s; coverage depends on which entities you contract', T_SUB, 16]]);
  S2 += cap(500, [['washtenaw × cardiology — pool = the network universe', T_TITLE, 19],
                  [`sweep r+ρ ${stA.reach} mi → ${stA.reach_providers} candidates → ${stA.covering} pass the r 15 test`, T_BODY, 18],
                  ['adequacy → 1,465 / 1,469 members covered', 'font-size:11.5px;font-weight:700;fill:#0b5d54', 17],
                  ['access → mean 3.32 mi; 4 members at 16.6 mi, nobody inside 15', 'font-size:11.5px;font-weight:700;fill:#0b5d54', 16],
                  [`138 filed in Washtenaw · 220 in other counties`, 'font-size:11px;fill:#8a5a2b', 16],
                  ['squares = one-entity roster: 105 providers → 1,465 / 1,469, mean 4.28 mi', 'font-size:11px;fill:#b45309', 16],
                  ['same members, same radius — only the contracted entities differ', T_SUB, 16]]);
  const leg2 = (x, y, kind, label) => {
    const g = { in: '<circle cx="8" cy="-3" r="2.6" fill="#0e7a6f"/>', out: '<circle cx="8" cy="-3" r="2.8" fill="#fff" stroke="#0e7a6f" stroke-width="1.6"/>',
      state: '<circle cx="8" cy="-3" r="2.8" fill="#fff" stroke="#b45309" stroke-width="1.6"/>', mem: '<circle cx="8" cy="-3" r="1.1" fill="#9aa7a5"/>',
      ros: '<rect cx="8" x="4" y="-7" width="8" height="8" rx="1.5" fill="#16243d" stroke="#ffffff" stroke-width="1"/>',
      hol: '<circle cx="8" cy="-3" r="2.6" fill="#fff" stroke="#8fa3a0" stroke-width="1.2"/>' }[kind];
    return `<g transform="translate(${x},${y})">${g}${svgText(18, 0, label, 'font-size:10px;fill:#31423f')}</g>`;
  };
  const ly = base2 + 132;
  const f2 = `<svg viewBox="0 0 960 ${Math.round(ly + 14)}" role="img" aria-label="cell geography">${SVG_DEFS}${S2}
    ${leg2(40, ly, 'in', 'covers, in county')}${leg2(190, ly, 'out', 'covers, other county')}
    ${leg2(340, ly, 'hol', 'in sweep, does not cover')}${leg2(500, ly, 'mem', 'QHP member')}
    ${leg2(596, ly, 'ros', 'provider of a contracted entity (roster)')}${leg2(830, ly, 'state', 'other state (0 at r 15)')}</svg>`;

  // =============================================================== STEP 3 · what "covered" means
  const rnd = (seed => () => (seed = (seed * 1103515245 + 12345) & 0x7fffffff))(7);
  const NB = 30, SQ = 27, x3 = 40, y3 = 106;
  const rc = [], mA = [], mB = [], un = [];
  for (let i = 0; i < NB; i++) { const a = rnd() % 4 === 0 ? 1 : 0, b = rnd() % 3 === 0 ? 1 : 0, c = rnd() % 5 === 0 ? 1 : 0; mA.push(a); mB.push(b); un.push(c); rc.push(a + b + c); }
  let S3 = svgText(40, 40, 'HOW A CELL REMEMBERS COVERAGE — BITS AND REFERENCE COUNTS', 'font-size:10.5px;font-weight:700;fill:#0e7a6f;letter-spacing:0.08em');
  S3 += svgText(40, 62, 'wayne × cardiology holds 8,762 members = 137 uint64 words; the roster keeps one bit per member, not one row per provider', T_SUB);
  S3 += svgText(40, 78, 'a 30-member slice, one row per table:', 'font-size:10.5px;fill:#5c6b6a');
  const row3 = (y, vals, title, colors) => {
    let o = svgText(x3, y - 8, title, 'font-size:10px;font-weight:700;fill:#0b5d54');
    vals.forEach((v, i) => {
      const xx = x3 + i * SQ;
      o += `<rect x="${xx}" y="${y}" width="23" height="23" rx="3" fill="${colors[i]}" stroke="#c3d2ce" stroke-width="0.9"/>`;
      const dark = ['#0e7a6f', '#3ba396', '#8cc7bf', '#d97706'].indexOf(colors[i]) >= 0;
      if (v !== null) o += svgText(xx + 7, y + 16, String(v), `font-size:10px;font-weight:700;fill:${dark ? '#ffffff' : '#0b5d54'}`);
    });
    return o;
  };
  S3 += row3(y3, rc, 'refcount — how many contracted entities reach this member', rc.map(v => (v === 0 ? '#ffffff' : v === 1 ? '#cfe6e2' : v === 2 ? '#8cc7bf' : '#3ba396')));
  S3 += row3(y3 + 58, un, 'union bitset of the roster', un.map(v => v ? '#0e7a6f' : '#ffffff'));
  S3 += row3(y3 + 116, mA, 'candidate entity A — its own coverage mask, built once', mA.map(v => v ? '#0e7a6f' : '#ffffff'));
  S3 += row3(y3 + 174, mB, 'candidate entity B — its own coverage mask, built once', mB.map(v => v ? '#0e7a6f' : '#ffffff'));
  const gain = mA.map((v, i) => v && !un[i] ? 1 : 0);
  S3 += row3(y3 + 232, gain, 'A AND NOT union — the only thing a candidate can change', gain.map(v => v ? '#d97706' : '#f1f5f4'));
  S3 += svgText(x3, y3 + 290, `adequacy counts covered members per cell → cached integer, read in O(1)`, T_BODY);
  S3 += svgText(x3, y3 + 308, `candidate gain = popcount(mask AND NOT union) → ${gain.reduce((a, b) => a + b, 0)} new members here, and POPCNT does 64 at a time`, 'font-size:11.5px;font-weight:700;fill:#0b5d54');
  S3 += svgText(x3, y3 + 326, 'add: OR the mask and refcount++ · remove: refcount--, clear the bit only at 0 — nothing is recomputed', T_SUB);
  const f3 = `<svg viewBox="0 0 960 ${y3 + 344}" role="img" aria-label="bitset">${SVG_DEFS}${S3}</svg>`;

  // =============================================================== STEP 4 · the score
  const one = N7.one.cells, uni2 = N7.universe.cells;
  let S4 = svgText(40, 40, 'THE SCORE IS TWO MEANS OVER THE SAME FOUR CELLS', 'font-size:10.5px;font-weight:700;fill:#0e7a6f;letter-spacing:0.08em');
  S4 += svgText(40, 62, 'same network, same radius, two rosters — this is the gap the optimizer walks', T_SUB);
  const y4 = 100, bw = 300;
  S4 += svgText(210, y4 - 10, 'share of the cell’s members covered', 'font-size:9.5px;fill:#8fa3a0');
  one.forEach((c, i) => {
    const y = y4 + i * 56;
    S4 += svgText(40, y + 12, `${c.county} × ${c.spec === 'family_medicine' ? 'family med' : 'cardiology'}`, 'font-size:10.5px;font-weight:700;fill:#0b5d54');
    S4 += `<rect x="210" y="${y}" width="${(c.frac * bw).toFixed(1)}" height="13" rx="3" fill="#b45309"/>`;
    S4 += svgText(210 + c.frac * bw + 6, y + 11, `${(c.frac * 100).toFixed(2)}%  ·  ${c.covered_members.toLocaleString()}/${c.members.toLocaleString()}`, 'font-size:9.5px;font-weight:700;fill:#8a5a2b');
    const u = uni2[i];
    S4 += `<rect x="210" y="${y + 17}" width="${(u.frac * bw).toFixed(1)}" height="13" rx="3" fill="#0e7a6f"/>`;
    S4 += svgText(210 + u.frac * bw + 6, y + 28, `${(u.frac * 100).toFixed(2)}%  ·  ${u.covered_members.toLocaleString()}/${u.members.toLocaleString()}`, 'font-size:9.5px;font-weight:700;fill:#0b5d54');
    S4 += `<line x1="${210 + bw}" y1="${y - 6}" x2="${210 + bw}" y2="${y + 34}" stroke="#eef2f1" stroke-width="1"/>`;
  });
  S4 += svgText(210, y4 + 4 * 56 + 6, 'amber = roster of one entity (Regents of Michigan: 139 providers within scope)', 'font-size:9.5px;fill:#8a5a2b');
  S4 += svgText(210, y4 + 4 * 56 + 22, 'teal  = roster of all 817 universe entities — the ceiling the search climbs toward', 'font-size:9.5px;fill:#0b5d54');
  const rx = 690, ry = 96;
  const stat = (y, label, v1, v2, note) => {
    let o = svgText(rx, y, label, 'font-size:10.5px;font-weight:700;fill:#0b5d54');
    o += svgText(rx, y + 22, v1, 'font-size:19px;font-weight:700;fill:#b45309');
    o += svgText(rx + 96, y + 22, v2, 'font-size:19px;font-weight:700;fill:#0e7a6f');
    o += svgText(rx, y + 40, note, 'font-size:9px;fill:#5c6b6a');
    return o;
  };
  S4 += svgCard(rx - 18, ry - 24, 268, 344, '#c3d2ce');
  S4 += svgText(rx, ry - 4, net.name + ', scored', 'font-size:10.5px;font-weight:700;fill:#0e7a6f;letter-spacing:0.06em');
  S4 += stat(ry + 24, 'adequacy', '70.51', '99.93', '100 × mean of the four shares above');
  S4 += stat(ry + 100, 'raw access', '9.57 mi', '1.79 mi', 'mean distance to the nearest contracted provider');
  S4 += `<text x="${rx}" y="${ry + 190}" style="font-size:10.5px;font-weight:700;fill:#0b5d54">access, graded 0–100</text>`;
  S4 += svgText(rx, ry + 210, 'each cell grades the mile figures against its own', 'font-size:9px;fill:#5c6b6a');
  S4 += svgText(rx, ry + 224, 'radius r — 100 × (1 − d/r), d capped at r; a member at', 'font-size:9px;fill:#5c6b6a');
  S4 += svgText(rx, ry + 238, 'or beyond r contributes 0. No normalization range.', 'font-size:9px;fill:#8a5a2b');
  S4 += svgText(rx, ry + 262, 'weighted score', 'font-size:10.5px;font-weight:700;fill:#0b5d54');
  S4 += svgText(rx, ry + 284, '0.7 × adequacy + 0.3 × access', 'font-size:12px;font-weight:700;fill:#31423f');
  S4 += svgText(rx, ry + 302, 'weights stored on the network row', 'font-size:9px;fill:#5c6b6a');

  const cl4 = ['Washtenaw is nearly covered by one entity because it is that entity’s home county; Wayne is not.',
               'The only way Wayne moves is a provider set that actually reaches Wayne members —',
               'which is what the reach sweep enumerates, and what the union bitset prices at one instruction per 64 members.'];
  cl4.forEach((s, i) => S4 += svgText(40, y4 + 4 * 56 + 52 + i * 18, s, 'font-size:11.5px;fill:#31423f'));
  const f4 = `<svg viewBox="0 0 960 ${y4 + 4 * 56 + 104}" role="img" aria-label="score">${SVG_DEFS}${S4}</svg>`;

  // =============================================================== STEP 5 · cost
  const LMIN = Math.log10(1e5), LMAX = Math.log10(1e13), BW5 = 520, x5 = 232;
  const lb5 = v => Math.max(4, ((Math.log10(v) - LMIN) / (LMAX - LMIN)) * BW5);
  const scopes = [[net.name + ' · 4 cells', 48210000, 23552308, '2.05×'],
                  ['SE-Michigan · 24 cells', 296808270, 207354444, '1.43×'],
                  ['Michigan · 664 cells', 1965123500, 417796491, '4.70×'],
                  ['national · 25,136 cells', 2381769251160, 24387738430, '97.7×']];
  let S5 = svgText(40, 40, 'WHAT SCORING COSTS — AND WHAT THE PRUNING BUYS', 'font-size:10.5px;font-weight:700;fill:#0e7a6f;letter-spacing:0.08em');
  const y5 = 92;
  [1e5, 1e7, 1e9, 1e11, 1e13].forEach(v => {
    const xx = x5 + lb5(v);
    S5 += `<line x1="${xx.toFixed(1)}" y1="${y5 - 6}" x2="${xx.toFixed(1)}" y2="${y5 + 178}" stroke="#eef2f1" stroke-width="1"/>`;
    S5 += svgText(xx - 9, y5 - 12, v.toExponential(0).replace('e+', 'e'), 'font-size:9px;fill:#8fa3a0');
  });
  scopes.forEach(([name, t, p, ratio], i) => {
    const y = y5 + i * 44;
    S5 += svgText(40, y + 16, name, 'font-size:10.5px;font-weight:700;fill:#0b5d54');
    S5 += `<rect x="${x5}" y="${y}" width="${lb5(t).toFixed(1)}" height="14" rx="3" fill="#b45309"/>`;
    S5 += svgText(x5 + lb5(t) + 6, y + 11, Math.round(t).toLocaleString(), 'font-size:9.5px;fill:#b45309;font-weight:700');
    S5 += `<rect x="${x5}" y="${y + 18}" width="${lb5(p).toFixed(1)}" height="14" rx="3" fill="#0e7a6f"/>`;
    S5 += svgText(x5 + lb5(p) + 6, y + 29, Math.round(p).toLocaleString(), 'font-size:9.5px;fill:#0b5d54;font-weight:700');
    S5 += `<text x="936" y="${y + 24}" text-anchor="end" style="font-size:13px;font-weight:700;fill:#0b5d54">${ratio}</text>`;
  });
  S5 += svgText(x5, y5 + 196, 'amber = the pre-optimization analysis (haversine, trig per pair) · teal = the shipped engine (squared-chord gate, trig-free pair test)', T_SUB);
  S5 += svgText(40, y5 + 222, net.name + ' update: the max_distance sweep is removed — the build seeds thresholds with a fixed 20,000 mi placeholder, not a dataset-wide scan.', T_BODY);
  S5 += svgText(40, y5 + 240, 'the ramp caps every distance at the cell radius, so the placeholder never enters a decision; the bars above date from the pre-removal analysis.', T_BODY);
  const hot = [[net.name, 0.13e6], ['SE-Michigan', 1.64e6], ['Michigan', 4.73e6], ['national', 187e6]];
  const y6 = y5 + 276;
  S5 += svgText(40, y6 - 12, 'hot state after the build, planned layout (bytes)', 'font-size:10.5px;font-weight:700;fill:#0b5d54');
  const bar6 = (y, name, v, col) => {
    let o = svgText(40, y + 12, name, 'font-size:10px;fill:#31423f');
    o += `<rect x="${x5}" y="${y}" width="${lb5(v).toFixed(1)}" height="12" rx="3" fill="${col}"/>`;
    o += svgText(x5 + lb5(v) + 6, y + 11, v >= 1e6 ? (v / 1e6).toFixed(2) + ' MB' : (v / 1e3).toFixed(0) + ' KB', 'font-size:9px;font-weight:700;fill:#0b5d54');
    return o;
  };
  hot.forEach(([n, v], i) => S5 += bar6(y6 + i * 26, n, v, i === 0 ? '#3ba396' : '#0e7a6f'));
  S5 += svgText(x5, y6 + 118, net.name + '’s whole working set is 0.13 MB — it lives in one core’s L2.', 'font-size:11.5px;font-weight:700;fill:#0b5d54');
  S5 += svgText(x5, y6 + 136, 'Michigan needs the shared L3; its working set is the mask cache plus the reach index. The pre-S4 Michigan tables were 4.50 GB and lived in RAM.', 'font-size:11.5px;font-weight:700;fill:#0b5d54');
  const f5 = `<svg viewBox="0 0 960 ${y6 + 152}" role="img" aria-label="cost">${SVG_DEFS}${S5}</svg>`;

  // =============================================================== STEP 6 · hardware
  let S6 = svgText(40, 40, 'HOW THE HARDWARE PAYS FOR IT — CACHE, SIMD, THREADS', 'font-size:10.5px;font-weight:700;fill:#0e7a6f;letter-spacing:0.08em');
  const lm = Math.log10(1e4), lx = Math.log10(1e10), LW6 = 230, ebx = 190;
  const lbw = v => ((Math.log10(v) - lm) / (lx - lm)) * LW6;
  const rows6 = [['L1d  32 KB / core', 32768, '#cfe6e2'], ['L2  256 KB / core', 262144, '#8cc7bf'],
                 ['L3  9 MB shared', 9437184, '#5fb3a8'], [net.name + ' hot state', 0.13e6, '#0e7a6f'],
                 ['Michigan hot state (planned layout)', 4.73e6, '#0e7a6f'], ['pre-S4 Michigan tables (historical)', 4.50e9, '#b45309']];
  S6 += svgText(40, 96, 'the hierarchy, to scale (log bytes)', 'font-size:10.5px;font-weight:700;fill:#0b5d54');
  [[9437184, 'L3 ceiling', '#0e7a6f'], [262144, 'L2', '#5c6b6a']].forEach(([v, lab, col]) => {
    const xx = ebx + lbw(v);
    S6 += `<line x1="${xx.toFixed(1)}" y1="104" x2="${xx.toFixed(1)}" y2="280" stroke="${col}" stroke-width="1.2" stroke-dasharray="4 4"/>`;
    S6 += svgText(xx - 22, 100, lab, `font-size:9px;font-weight:700;fill:${col}`);
  });
  rows6.forEach(([label, v, col], i) => {
    const y = 118 + i * 28;
    S6 += svgText(40, y + 11, label, 'font-size:9.5px;fill:#31423f');
    S6 += `<rect x="${ebx}" y="${y}" width="${lbw(v).toFixed(1)}" height="13" rx="3" fill="${col}"/>`;
    const txt = v >= 1e9 ? (v / 1e9).toFixed(2) + ' GB' : v >= 1e6 ? (v / 1e6).toFixed(2) + ' MB' : Math.round(v / 1e3) + ' KB';
    const near = Math.abs(ebx + lbw(v) - (ebx + lbw(9437184))) < 44 || Math.abs(ebx + lbw(v) - (ebx + lbw(262144))) < 30;
    S6 += near ? `<text x="${(ebx + lbw(v) - 8).toFixed(1)}" y="${y + 10}" text-anchor="end" style="font-size:9px;font-weight:700;fill:#ffffff">${txt}</text>`
               : svgText(ebx + lbw(v) + 6, y + 11, txt, `font-size:9px;font-weight:700;fill:${col === '#b45309' ? '#8a5a2b' : '#0b5d54'}`);
  });
  S6 += svgText(40, 300, net.name + ' fits in one core’s L2;', 'font-size:10px;font-weight:700;fill:#0b5d54');
  S6 += svgText(40, 315, 'Michigan fits in the shared L3;', 'font-size:10px;font-weight:700;fill:#0b5d54');
  S6 += svgText(40, 330, 'the pre-S4 Michigan tables were 477× past L3 and re-read RAM per candidate', 'font-size:10px;font-weight:700;fill:#8a5a2b');
  const sx = 480, sy = 118;
  S6 += svgText(sx, sy - 20, 'AVX2 — 8 lanes: one chord² compare per 8 members', 'font-size:10.5px;font-weight:700;fill:#0b5d54');
  for (let i = 0; i < 8; i++) {
    S6 += `<rect x="${sx + i * 34}" y="${sy}" width="30" height="26" rx="3" fill="#0e7a6f" opacity="${(0.4 + 0.075 * i).toFixed(2)}"/>`;
    S6 += svgText(sx + i * 34 + 11, sy + 18, String(i + 1), 'font-size:9px;font-weight:700;fill:#ffffff');
  }
  S6 += svgText(sx, sy + 46, 'sin/cos precomputed once per provider and member — the pair test is a dot product', 'font-size:9.5px;fill:#31423f');
  S6 += svgText(sx, sy + 84, 'POPCNT — 64 members per instruction', 'font-size:10.5px;font-weight:700;fill:#0b5d54');
  for (let i = 0; i < 32; i++) S6 += `<rect x="${sx + i * 8.4}" y="${sy + 94}" width="7" height="14" rx="1.5" fill="${i % 3 === 0 ? '#0e7a6f' : '#e4ebe9'}" stroke="#c3d2ce" stroke-width="0.5"/>`;
  S6 += svgText(sx, sy + 130, 'union build + candidate gain, one 64-bit word at a time', 'font-size:9.5px;fill:#31423f');
  const gy = sy + 168;
  S6 += svgText(sx, gy, 'rate gates from the measured build', 'font-size:10.5px;font-weight:700;fill:#0b5d54');
  ['7.96M trig calcs/s — today, one thread', '6.96M/s clears Michigan ≤ 60 s — the prune alone is enough',
   '13.8M/s clears SE-Michigan ≤ 15 s — needs chord² + AVX2', 'S9 shipped: parallel reach-index build; Michigan statewide build 3.84 → 3.31 s']
    .forEach((s, i) => S6 += svgText(sx, gy + 20 + i * 18, s, i === 3 ? 'font-size:10px;fill:#8a5a2b' : 'font-size:10px;fill:#31423f'));
  const tx = 40, ty = 380;
  S6 += svgText(tx, ty - 14, 'thread zones — the reach-index build runs in parallel; trig loops stay serial (a parallel attempt broke coverage parity and was reverted)', 'font-size:10.5px;font-weight:700;fill:#0b5d54');
  const zones = [['#0e7a6f', 80, 240], ['#3ba396', 330, 200], ['#8cc7bf', 540, 110]];
  for (let t = 0; t < 12; t++) {
    const y = ty + t * 13;
    S6 += svgText(tx, y + 10, `t${t + 1}`, 'font-size:8px;fill:#8fa3a0');
    zones.forEach(([col, zx, w]) => S6 += `<rect x="${zx}" y="${y}" width="${w - 4}" height="10" rx="2" fill="${col}"/>`);
  }
  zones.forEach(([col, zx], i) => S6 += `<rect x="${zx}" y="${ty + 168}" width="10" height="10" rx="2" fill="${col}"/>`
    + svgText(zx + 16, ty + 177, ['zone 1 · build sweep', 'zone 2 · candidate deltas', 'zone 3 · score reduce'][i], 'font-size:9.5px;font-weight:700;fill:#0b5d54'));
  ['partition providers; per-thread masks', 'merge by OR (adequacy) / min (access)', 'deltas are read-only on the roster',
   'reduce only the winner', '664 cells, one cache line per counter'].forEach((s, i) => S6 += svgText(680, ty + 14 + i * 16, s, 'font-size:9.5px;fill:#5c6b6a'));
  const f6 = `<svg viewBox="0 0 960 ${ty + 200}" role="img" aria-label="hardware">${SVG_DEFS}${S6}</svg>`;

  // ---- Part A box: purpose line, plain prose, one visual ----
  const box = (title, purpose, prose, svg) =>
    `<div class="doc-fig"><h3>${title}</h3>` +
    `<div class="doc-note"><b>Purpose.</b> ${purpose}</div>` +
    (prose ? `<p class="doc-prose">${prose}</p>` : '') + (svg || '') + `</div>`;
  const part = (label) => `<div class="doc-part">${label}</div>`;
  // ---- toy-example figures, native page style (same palette and cards as every other figure) ----
  const TC = { a: '#0e7a6f', b: '#b45309', c: '#8fa3a0', mem: '#7d918e', blob: '#f6f9f8', edge: '#d3e0dd',
               EYE: 'font-size:10.5px;font-weight:700;fill:#0e7a6f;letter-spacing:0.08em' };
  const toySvg1 = () => {
    const K = 4;  // px per mile
    const cosw = Math.cos(42.35 * Math.PI / 180);
    const cent = { wayne: [210, 150, 42.35, cosw], washtenaw: [520, 160, 42.28, Math.cos(42.28 * Math.PI / 180)],
                   oakland: [780, 120, 42.95, Math.cos(42.95 * Math.PI / 180)] };
    const MEM = { wayne: [[-.04,.03],[.02,-.05],[-.06,-.02],[.05,.04],[-.01,.06],[.06,-.06]],
                  washtenaw: [[-.03,.04],[.02,-.03],[-.04,-.04],[.04,.02]],
                  oakland: [[-.04,.02],[.03,-.03],[-.02,.04],[.04,.04],[-.04,-.04]] };
    let s = svgText(40, 34, 'WHO IS IN THIS NETWORK — THREE ENTITIES, THREE COUNTY BUCKETS', TC.EYE);
    s += svgText(40, 52, 'A has 2 providers in wayne · B has 1 in washtenaw · C has 1 far from every county · 15 members, bucketed by county', T_SUB);
    for (const [c, [cx, cy, , cw]] of Object.entries(cent)) {
      s += `<ellipse cx="${cx}" cy="${cy}" rx="95" ry="68" fill="${TC.blob}" stroke="${TC.edge}" stroke-width="1.2"/>`;
      s += svgText(cx, cy - 76, c, 'font-size:10px;font-weight:700;fill:#0b5d54;text-anchor:middle');
      s += `<path d="M${cx} ${cy - 6} l2 4 4 1 -3 3 1 4 -4 -2 -4 2 1 -4 -3 -3 4 -1 z" fill="${TC.mem}"/>`;
      for (const [la, lo] of MEM[c]) {
        const dx = lo * 69 * cw * K, dy = -(la - cent[c][2]) * 69 * K;
        s += `<circle cx="${(cx + dx).toFixed(1)}" cy="${(cy + dy).toFixed(1)}" r="2.4" fill="${TC.mem}"/>`;
      }
    }
    const prov = { A: { pts: [[232, 132], [196, 168]], col: TC.a },
                   B: { pts: [[520, 160]], col: TC.b },
                   C: { pts: [[905, 62]], col: TC.c } };
    for (const [name, { pts, col }] of Object.entries(prov)) {
      pts.forEach(([x, y], i) => {
        s += `<circle cx="${x}" cy="${y}" r="5.5" fill="${col}" stroke="#ffffff" stroke-width="1.2"/>`;
        if (i === 0) s += svgText(x + 9, y - 6, name, 'font-size:10px;font-weight:700;fill:' + col);
      });
    }
    s += `<line x1="897" y1="54" x2="913" y2="70" stroke="#31423f" stroke-width="2"/>`;
    s += `<line x1="897" y1="70" x2="913" y2="54" stroke="#31423f" stroke-width="2"/>`;
    s += svgText(905, 88, '62 mi out', 'font-size:9px;fill:#5c6b6a;text-anchor:middle');
    const chips = [['A · 2 providers · in wayne', TC.a], ['B · 1 provider · in washtenaw', TC.b], ['C · 1 provider · far out', TC.c]];
    chips.forEach(([txt, col], i) => {
      const x = 40 + i * 300, w = 0.10 + 0.062 * 0 + 240;
      s += `<rect x="${x}" y="248" width="272" height="24" rx="6" fill="#ffffff" stroke="${col}" stroke-width="1.3"/>`;
      s += svgText(x + 12, 264, txt, 'font-size:9.5px;font-weight:700;fill:' + col);
    });
    s += svgText(40, 292, 'Grey dots = 15 members, bucketed by county (wayne 6 · washtenaw 4 · oakland 5). Star = county centroid.', T_SUB);
    return `<svg viewBox="0 0 960 300" role="img" aria-label="toy world">${SVG_DEFS}${s}</svg>`;
  };
  const toySvg2 = () => {
    let s = svgText(40, 34, 'ROW → CANONICAL SPEC → HASH', TC.EYE);
    s += svgCard(40, 50, 880, 78);
    s += svgText(56, 72, 'networks row (as stored)', 'font-size:10px;font-weight:700;fill:#b45309');
    s += svgText(56, 94, 'states ["mi"] · counties ["wayne","washtenaw","oakland"] · specialties ["cardiology"]', 'font-size:9.5px;fill:#31423f;font-family:ui-monospace,Menlo,monospace');
    s += svgText(56, 112, 'radius_mode global · radius_mi 15.0 · radii {}', 'font-size:9.5px;fill:#31423f;font-family:ui-monospace,Menlo,monospace');
    s += svgArrow(480, 132, 480, 158);
    s += svgCard(40, 162, 880, 78, '#0e7a6f');
    s += svgText(56, 184, 'NetworkSpec → hash 423bfa8a9fd5221a', 'font-size:10px;font-weight:700;fill:#0e7a6f');
    s += svgText(56, 206, 'states {mi} · counties {oakland, wayne, washtenaw} · specialties {cardiology}', 'font-size:9.5px;fill:#31423f;font-family:ui-monospace,Menlo,monospace');
    s += svgText(56, 224, 'radius_mi 15.0 · radii {} — one spelling, authoritative', 'font-size:9.5px;fill:#31423f;font-family:ui-monospace,Menlo,monospace');
    s += svgText(40, 258, 'scope.network_scope_spec → scope_hash (scope.py). D2 made one spelling authoritative.', T_SUB);
    return `<svg viewBox="0 0 960 268" role="img" aria-label="toy spec card">${SVG_DEFS}${s}</svg>`;
  };
  const toySvg3 = () => {
    const K = 4;
    const cent = { wayne: [230, 170, 5.2], washtenaw: [540, 180, 3.4], oakland: [790, 140, 3.4] };
    let s = svgText(40, 34, 'REACH PRUNE — RINGS r AND r + ρ AROUND EACH CENTROID', TC.EYE);
    s += svgText(40, 52, 'A provider outside r + ρ of a centroid can cover no member there — the triangle inequality makes the discard exact', T_SUB);
    for (const [c, [cx, cy, rho]] of Object.entries(cent)) {
      s += `<circle cx="${cx}" cy="${cy}" r="${(rho * K).toFixed(1)}" fill="none" stroke="${TC.a}" stroke-width="1.4"/>`;
      s += `<circle cx="${cx}" cy="${cy}" r="${(15 * K)}" fill="rgba(14,122,111,0.05)" stroke="${TC.a}" stroke-width="1.6"/>`;
      s += `<circle cx="${cx}" cy="${cy}" r="${((15 + rho) * K).toFixed(1)}" fill="none" stroke="${TC.b}" stroke-width="1.2" stroke-dasharray="6 5"/>`;
      s += `<path d="M${cx} ${cy - 6} l2 4 4 1 -3 3 1 4 -4 -2 -4 2 1 -4 -3 -3 4 -1 z" fill="${TC.mem}"/>`;
      s += svgText(cx, cy - 15 * K - 12, c, 'font-size:10px;font-weight:700;fill:#0b5d54;text-anchor:middle');
    }
    s += svgText(230 + 15 * K + 6, 170 - 6, 'r = 15 mi', 'font-size:9px;font-weight:700;fill:#0e7a6f');
    s += svgText(230 + (15 + 5.2) * K + 6, 170 + 14, 'r + ρ ≈ 20.2 mi', 'font-size:9px;font-weight:700;fill:#b45309');
    s += `<circle cx="252" cy="152" r="5.5" fill="${TC.a}" stroke="#fff" stroke-width="1.2"/>`;
    s += `<circle cx="212" cy="188" r="5.5" fill="${TC.a}" stroke="#fff" stroke-width="1.2"/>`;
    s += `<circle cx="540" cy="180" r="5.5" fill="${TC.b}" stroke="#fff" stroke-width="1.2"/>`;
    s += `<circle cx="905" cy="70" r="5.5" fill="${TC.c}" stroke="#fff" stroke-width="1.2"/>`;
    s += `<line x1="897" y1="62" x2="913" y2="78" stroke="#31423f" stroke-width="2"/>`;
    s += `<line x1="897" y1="78" x2="913" y2="62" stroke="#31423f" stroke-width="2"/>`;
    s += svgText(905, 96, 'C · 62 mi', 'font-size:9px;fill:#5c6b6a;text-anchor:middle');
    const chips = [['A → {wayne}', TC.a], ['B → {washtenaw}', TC.b], ['C → { } · 62 mi > 15 + ρ', TC.c]];
    chips.forEach(([txt, col], i) => {
      const x = 40 + i * 300;
      s += `<rect x="${x}" y="286" width="272" height="24" rx="6" fill="#ffffff" stroke="${col}" stroke-width="1.3"/>`;
      s += svgText(x + 12, 302, txt, 'font-size:9.5px;font-weight:700;fill:' + col);
    });
    s += svgText(40, 330, 'ρ = radius to the farthest member of the county bucket (metric ball), set once per county at build.', T_SUB);
    return `<svg viewBox="0 0 960 340" role="img" aria-label="toy reach prune">${SVG_DEFS}${s}</svg>`;
  };
  const toySvg4 = () => {
    let s = svgText(40, 34, 'THE PAIR TEST, DRAWN — p · m AGAINST THE CONSTANT', TC.EYE);
    s += svgCard(40, 50, 300, 300);
    s += `<circle cx="190" cy="205" r="95" fill="none" stroke="${TC.edge}" stroke-width="1.3"/>`;
    s += svgArrow(190, 205, 237, 123);
    s += svgArrow(190, 205, 263, 144);
    s += `<line x1="237" y1="123" x2="263" y2="144" stroke="${TC.b}" stroke-width="1.4" stroke-dasharray="5 4"/>`;
    s += svgText(243, 112, 'p — provider A1', 'font-size:9.5px;font-weight:700;fill:#0e7a6f');
    s += svgText(268, 152, 'm — farthest covered member', 'font-size:9.5px;font-weight:700;fill:#b45309');
    s += svgText(168, 232, 'θ (exaggerated ×5)', 'font-size:9px;fill:#5c6b6a');
    s += svgText(150, 258, 'chord', 'font-size:9px;fill:#b45309');
    const rows = [
      ['Unit vector p (A1) = (0.088232, −0.733402, 0.674045) — stored at build.', '#31423f'],
      ['Unit vector m = (0.088615, −0.734422, 0.672883) — stored at build.', '#31423f'],
      ['Dot product p·m = 0.999999 → θ = arccos(0.999999).', '#31423f'],
      ['Arc d = R·θ = 6.30 mi; haversine agreed to 0.00 mi.', '#31423f'],
      ['Cover test d ≤ r: 6.30 ≤ 15 → covered.', '#0e7a6f'],
      ['Trig-free form: slack = 1 − p·m = 1.267e-06.', '#0e7a6f'],
      ['Per-cell constant = 1 − cos(r/R) = 7.178e-06.', '#0e7a6f'],
      ['1.267e-06 ≤ 7.178e-06 → covered; both tests agree.', '#0e7a6f'],
    ];
    rows.forEach(([txt, col], i) => s += svgText(380, 78 + i * 26, txt, 'font-size:9.5px;fill:' + col));
    s += svgText(380, 300, 'Unit vector: a point’s direction as an arrow of length 1 from the Earth’s center; length 1 makes p·m exactly cos θ.', T_SUB);
    s += svgText(380, 318, 'Built once per point; each pair test is 3 multiplies + 2 adds + 1 compare on cached vectors — no trig per pair.', T_SUB);
    s += svgText(380, 336, 'Small angles: slack ≈ θ²/2 ≈ (d/R)²/2 and const ≈ (r/R)²/2 — the test is d² ≤ r² on the sphere: exact, no trig.', T_SUB);
    return `<svg viewBox="0 0 960 350" role="img" aria-label="toy pair test">${SVG_DEFS}${s}</svg>`;
  };
  const toySvg5 = () => {
    let s = svgText(40, 34, 'COVERAGE MASKS — COUNTY-LOCAL BITS', TC.EYE);
    const rows = [['wayne', '111111'], ['washtenaw', '001111'], ['oakland', '000000']];
    rows.forEach(([c, bits], r) => {
      const y = 70 + r * 62;
      s += svgText(40, y + 14, c, 'font-size:10px;font-weight:700;fill:#0b5d54');
      for (let i = 0; i < bits.length; i++) {
        const on = bits[i] === '1';
        s += `<rect x="${130 + i * 30}" y="${y}" width="24" height="18" rx="3" fill="${on ? TC.a : '#f1f5f4'}" stroke="${on ? TC.a : TC.edge}" stroke-width="1.1"/>`;
        s += svgText(136 + i * 30, y + 30, 'm' + i, 'font-size:8px;fill:#5c6b6a');
      }
      const n = bits.split('').filter(b => b === '1').length;
      s += svgText(130 + bits.length * 30 + 16, y + 14, `${bits.length} bits · ${n}/${bits.length} covered`, 'font-size:9.5px;fill:#5c6b6a');
    });
    s += svgText(40, 262, 'Green = covered member bit. Each cell’s mask is one bit per member of its own county bucket — no dead bits.', T_SUB);
    s += svgText(40, 278, 'Member ids restart per county bucket: wayne m0–m5 · washtenaw m0–m3 · oakland m0–m4.', T_SUB);
    return `<svg viewBox="0 0 960 288" role="img" aria-label="toy masks">${SVG_DEFS}${s}</svg>`;
  };
  const toySvg6 = () => {
    let s = svgText(40, 34, 'SCORES OUT THE DOOR — ADEQUACY AND ACCESS PER CELL', TC.EYE);
    s += `<rect x="40" y="48" width="120" height="22" rx="6" fill="#ffffff" stroke="${TC.a}" stroke-width="1.3"/>`;
    s += svgText(52, 63, 'adequacy %', 'font-size:9px;font-weight:700;fill:#0e7a6f');
    s += `<rect x="170" y="48" width="130" height="22" rx="6" fill="#ffffff" stroke="#8cc7bf" stroke-width="1.3"/>`;
    s += svgText(182, 63, 'access / 100', 'font-size:9px;font-weight:700;fill:#5fb3a8');
    const rows = [['wayne', 100.0, 84.8], ['washtenaw', 100.0, 75.7], ['oakland', 0.0, 0.0], ['network', 66.7, 53.5]];
    rows.forEach(([name, a, acc], i) => {
      const y = 92 + i * 38;
      const bold = name === 'network';
      s += svgText(40, y + 12, name, 'font-size:10px;font-weight:' + (bold ? '700' : '400') + ';fill:#0b5d54');
      s += `<rect x="200" y="${y}" width="${(420 * a / 100).toFixed(1)}" height="11" rx="3" fill="${TC.a}"/>`;
      s += svgText(200 + 420 * a / 100 + 8, y + 10, a.toFixed(1), 'font-size:9px;font-weight:700;fill:#0e7a6f');
      s += `<rect x="200" y="${y + 15}" width="${(420 * acc / 100).toFixed(1)}" height="11" rx="3" fill="#8cc7bf"/>`;
      s += svgText(200 + 420 * acc / 100 + 8, y + 25, acc.toFixed(1), 'font-size:9px;font-weight:700;fill:#5fb3a8');
    });
    s += svgText(40, 252, 'adequacy(cell) = 100 × covered / total — covered = nearest specialty provider within r', 'font-size:9px;fill:#0e7a6f');
    s += svgText(40, 268, 'access(cell) = 100 × mean over members of max(0, 1 − d/r) · network = mean over cells', 'font-size:9px;fill:#5fb3a8');
    return `<svg viewBox="0 0 960 278" role="img" aria-label="toy scores">${SVG_DEFS}${s}</svg>`;
  };
  const TOYS = { 1: toySvg1, 2: toySvg2, 3: toySvg3, 4: toySvg4, 5: toySvg5, 6: toySvg6 };
  const toy = (n, cap) => TOYS[n]() + `<div class="doc-note">Toy example · ${cap}</div>`;
  const provNote = `<div class="doc-note">The figures on this tab are a fixture snapshot: network 7 "Test MI Comm" (two Michigan counties, two specialties), scored 2026-12-01. The blank slate of 2026-12-08 removed that row from the database; the snapshot keeps the page stable. The map panels plot the real member and provider positions from the same snapshot. Your own networks score live on the Networks page.</div>`;

  // ---- new figure: storage and freshness (step 5) ----
  let S7 = svgText(40, 40, 'HOW THE SCORE IS STORED — AND HOW FRESHNESS IS CHECKED', 'font-size:10.5px;font-weight:700;fill:#0e7a6f;letter-spacing:0.08em');
  S7 += svgCard(40, 62, 330, 210, '#c3d2ce');
  S7 += svgText(56, 86, 'network_scores — one row per network', 'font-size:11px;font-weight:700;fill:#0b5d54');
  ['adequacy · access · weighted', 'cells · members · entities', 'scored_at · membership_hash', 'detail JSON behind the report'].forEach((s, i) =>
    S7 += svgText(56, 112 + i * 20, s, 'font-size:10px;fill:#31423f'));
  S7 += svgArrow(376, 167, 428, 167);
  S7 += svgCard(434, 62, 330, 210, '#0e7a6f');
  S7 += svgText(450, 86, 'the read path', 'font-size:11px;font-weight:700;fill:#0b5d54');
  ['the network page reads the row', 'hash compare against current membership', 'mismatch → stale flag, rescore offered', 'same pass writes network_entity_service'].forEach((s, i) =>
    S7 += svgText(450, 112 + i * 20, s, 'font-size:10px;fill:#31423f'));
  S7 += svgText(40, 300, 'derived tables are rewritten on every rescore; the universe tables never change.', T_SUB);
  const f7 = `<svg viewBox="0 0 960 316" role="img" aria-label="storage">${SVG_DEFS}${S7}</svg>`;

  const partA = part('Part A · The journey of one score')
    + box('Step 0 · The journey, end to end', 'See the whole path a network takes before it has a score.',
          'A network starts as one row in the database. It becomes cells. Cells hold members. Members reach providers. Two means over those cells become the score. The cores below the score run the loops. Six stops, one direction.', f0)
    + box('Step 1 · The network becomes data', 'Show how one network row turns into the three tables the engine reads.',
          'The app reads the network row, then reads SQLite once: the provider pool inside the geography and specialties, the members inside the cells, and the radius table. The radius rule lives on the row. Exactly one radius rule is in force. Nothing else is held in memory.', f1 + toy(1, 'the world as saved — who A, B, C are') + toy(2, 'row → canonical spec → hash'))
    + box('Step 2 · Inside one cell', 'Show who is in scope for one cell, and the sweep that finds them.',
          'One cell is one county times one specialty. Its members live inside it. The engine sweeps a wider radius, r plus rho, to find every provider that could reach the cell. Providers inside the sweep are candidates. Providers inside the radius r are the ones that can cover.', f2 + toy(3, 'reach prune — rings r and r + ρ') + toy(4, 'the pair test — p · m against the constant'))
    + box('Step 3 · What covered means', 'Show the data structure that remembers coverage without storing rows.',
          'The cell keeps one bit per member, not one row per provider. Each contracted entity keeps its own coverage mask, built once. The union mask is the OR of all member masks. A candidate changes the union only where its mask is set and the union is not. That gain is one popcount per 64 members. Add ORs the mask and raises a reference count. Remove lowers the count and clears the bit at zero. Nothing is recomputed.', f3 + toy(5, 'coverage masks — county-local bits'))
    + box('Step 4 · How the score is calculated', 'Show the two means and the one weighted number.',
          'Adequacy is the mean share of covered members across the cells. Access grades each member against its own cell radius: a member at distance d contributes 100 × (1 − d / r), capped at zero beyond r. The cell value is 100 × the mean contribution. The scalar is the mean over scored cells. The weighted score is the network weights times the two means. The weights live on the network row.', f4 + toy(6, 'scores out the door — unchanged by S2'))
    + box('Step 5 · How the score is stored', 'Show where the score lives and how the app knows it is fresh.',
          'The rescore writes one row per network: adequacy, access, weighted, cell count, member count, entity count, and the detail JSON behind the report. The row also carries a membership hash. The app compares the hash to the current membership on every read. A mismatch marks the row stale and the network page offers a rescore. Derived counts per entity are written in the same pass.', f7)
    + provNote;

  const dsRows = [
    ['County-local bitset masks', 'One bit per member, one mask per (entity, specialty), cached per cell', 'Coverage is OR plus popcount, not a row scan', 'Warm score in microseconds; 4.58 MB of masks on network 32'],
    ['Squared-chord gate', 'Unit vectors per provider and member; the pair test is a dot product', 'No trig per pair; AVX2 compares 8 lanes at a time', '23.6M pair tests on 4 cells, down from 48.2M'],
    ['Reach index', 'Providers that can reach each (entity, specialty)', 'Out-of-reach work is pruned before the pair test', '76.95M prunes on network 32'],
    ['Clamped uint16 distance cache', 'Distance × 100, clamped to the cache range', 'Re-score without recomputing distances', 'Remove-one in 0.002 s'],
    ['Parallel reach-index build', 'Per-thread buffers, lock-free merge, per-key order kept', 'Build scales with cores', 'Michigan statewide build 3.84 → 3.31 s'],
    ['Disk bundle cache', 'Serialized engine on disk, atomic write', 'Skip the rebuild after a restart', 'Warm switch 0.01–0.02 s'],
    ['Warm engine LRU', 'Built engines keyed by scope, radius and county type', 'Instant scope switch', 'Warm score 0.01 s'],
  ];
  const dsTable = `<div class="doc-fig"><h3>Data structures that buy the speed</h3>` +
    `<div class="doc-note"><b>Purpose.</b> One table: structure, what it holds, what it buys, measured effect.</div>` +
    `<table class="payer-table"><thead><tr><th>Structure</th><th>What it holds</th><th>What it buys</th><th>Measured effect</th></tr></thead><tbody>` +
    dsRows.map(r => `<tr><td style="font-family:ui-monospace,Menlo,monospace;color:#0b5d54;">${r[0]}</td><td>${r[1]}</td><td>${r[2]}</td><td>${r[3]}</td></tr>`).join('') +
    `</tbody></table></div>`;

  const benchRows = [
    ['Load: SQL → pool, members, thresholds', '3.81 s', 'bench, network 32, today'],
    ['Engine build: vectors, reach index, parallel', '3.51 s', 'bench, network 32, today'],
    ['Score, distance, weighted', '0.000 s each', 'bench, network 32, today'],
    ['Candidate delta', '2.025 ms per candidate', 'bench, network 32, today'],
    ['Add one / remove one entity', '0.001 s / 0.002 s', 'bench, network 32, today'],
    ['SE-Michigan build', '2.99 s', 'S8 gate, 2026-12-08'],
    ['Michigan statewide build', '3.31 s', 'S9 gate, 2026-12-08'],
    ['Warm score on an LRU hit', '0.01–0.02 s', 'S8 gate, 2026-12-08'],
  ];
  const benchTable = `<div class="doc-fig"><h3>Measured numbers</h3>` +
    `<div class="doc-note"><b>Purpose.</b> Every number on this page, with its source and date.</div>` +
    `<table class="payer-table"><thead><tr><th>Measure</th><th>Value</th><th>Source</th></tr></thead><tbody>` +
    benchRows.map(r => `<tr><td>${r[0]}</td><td style="font-weight:700;color:#0b5d54;white-space:nowrap;">${r[1]}</td><td style="color:#999;">${r[2]}</td></tr>`).join('') +
    `</tbody></table></div>`;

  const partB = part('Part B · Why it is fast')
    + box('One compiled engine, one Python load', 'Show where the C++ starts and where the Python stops.',
          'Python reads SQLite once and hands the engine three arrays: the provider pool, the member table, and the radius table. From that point every loop is C++ inside libengine.dylib. The ctypes bridge carries one call. No Python runs per request. The pandas view build costs about 2.5 s on the national pool and sits outside the engine; the engine does not shrink it.', null)
    + dsTable + benchTable
    + box('What the pruning buys', 'Show the pair-test counts before and after the optimizations.',
          'The amber bars are the pre-optimization analysis: haversine with trig per pair. The teal bars are the shipped engine: squared-chord gate, trig-free pair test, reach index. The ratio grows with the cell count because the pruning skips whole regions, not just pairs.', f5)
    + box('How the hardware pays for it', 'Show cache, SIMD and threads as measured facts.',
          'The small network hot state fits one core’s L2. The Michigan working set needs the shared L3. AVX2 compares 8 member lanes per instruction. POPCNT counts 64 members per instruction. The reach-index build runs in parallel across cores; the trig loops stay serial because a parallel attempt broke coverage parity and was reverted.', f6);

  const partC = part('Part C · What guards correctness')
    + box('The gates that remain', 'Show what still watches the engine after the reference retirement.',
          'The S3 gate folds an entity in and out and requires the same score as a from-scratch roster. The S8 gates score networks 27 and 28 and require monotonic reach. The S6 gates round-trip the disk bundle and reject corrupt files. The membership, roster and LOB gates guard the contract rules. The suite holds 50 tests. The numpy reference and its parity gates were retired 2026-12-08; the native engine is the only scoring implementation.', null);

  return partA + partB + partC;
}
function renderDocHardware() {
  const cardS = (x, y, w, h, stroke) =>
    `<rect x="${x}" y="${y}" width="${w}" height="${h}" rx="12" fill="#fff" stroke="${stroke || '#c3d2ce'}" stroke-width="1.4" filter="url(#docShadow)"/>`;
  const rule = (x1, x2, y) => `<line x1="${x1}" y1="${y}" x2="${x2}" y2="${y}" stroke="#e0e9e6" stroke-width="1"/>`;
  const T_EYE = 'font-size:10.5px;font-weight:700;fill:#0e7a6f;letter-spacing:0.08em';
  const svg = `<svg viewBox="0 0 960 440" role="img" aria-label="hardware topology">${SVG_DEFS}
    <defs><filter id="docShadow" x="-20%" y="-20%" width="140%" height="140%"><feDropShadow dx="0" dy="1.5" stdDeviation="2.5" flood-color="#31423f" flood-opacity="0.13"/></filter></defs>
    ${cardS(24, 170, 190, 100)}
    ${svgText(42, 194, 'CLIENTS', T_EYE)}
    ${svgText(42, 215, 'Browser clients', T_TITLE)}
    ${svgText(42, 234, 'iPad · laptop · workstation', T_BODY)}
    ${svgText(42, 251, 'LAN + Tailscale mesh', T_SUB)}
    ${cardS(268, 62, 300, 290, '#9db8b2')}
    <rect x="268" y="74" width="5" height="266" rx="2.5" fill="#0e7a6f"/>
    ${svgText(290, 92, 'OPTIMIZER RUNTIME', T_EYE)}
    ${svgText(290, 116, 'MacBook Pro 15" (2017)', T_TITLE)}
    ${svgText(290, 138, 'macOS 15.8.1 · Intel Core i7-8750H', T_BODY)}
    ${svgText(290, 156, '6C/12T @ 2.20 GHz · 16 GB DDR4-2400', T_BODY)}
    ${svgText(290, 174, '250 GB SSD · Radeon Pro 555X 4 GB', T_BODY)}
    ${svgText(290, 192, 'the GPU is unused — CPU bitset scoring', T_SUB)}
    ${rule(290, 546, 206)}
    ${svgText(290, 228, 'web app (stdlib http server)', T_BODY)}
    ${svgText(290, 246, 'native C++ engine via ctypes', T_BODY)}
    ${svgText(290, 264, 'roster_real.db · SQLite · 243 MB', T_BODY)}
    ${rule(290, 546, 278)}
    ${svgText(290, 300, 'build → load → score → search', T_LBL)}
    ${svgText(290, 320, 'measured 2026-12-08 · SE-Michigan:', T_SUB)}
    ${svgText(290, 337, 'build 2.99 s · Michigan 3.31 s · warm 0.01–0.02 s', T_SUB)}
    ${cardS(660, 20, 272, 176)}
    ${svgText(678, 44, 'MODEL INFERENCE · ASSISTANT', T_EYE)}
    ${svgText(678, 66, 'Windows · Ryzen 7 9800X3D', T_TITLE)}
    ${svgText(678, 88, 'RTX 5090 32 GB · 64 GB DDR5-6000', T_BODY)}
    ${rule(678, 914, 102)}
    ${svgText(678, 124, 'Engine — Strata 0.2.29 · Control 0.1.77', T_BODY)}
    ${svgText(678, 142, 'Model — qwen4-35b-a3b-gsq-rco-iq3_s · IQ3_S', T_BODY)}
    ${svgText(678, 160, '256K ctx · int8 KV · dflash2 · vision', T_SUB)}
    ${svgText(678, 178, 'model resident in VRAM', T_SUB)}
    ${cardS(660, 240, 272, 166)}
    ${svgText(678, 264, 'GPU R&D TARGET', T_EYE)}
    ${svgText(678, 286, 'Windows · Ryzen 7 9800X3D', T_TITLE)}
    ${svgText(678, 308, 'RTX 4080 Super 16 GB · sm_89 pinned', T_BODY)}
    ${rule(678, 914, 322)}
    ${svgText(678, 344, 'engine/phase1 CPU reference — built', T_BODY)}
    ${svgText(678, 362, 'benched 2026-11-25 · 1K → 100K×100K', T_SUB)}
    ${svgText(678, 380, 'Phase 0 bring-up on this box pending', T_SUB)}
    ${svgArrow(214, 214, 268, 214)}
    ${svgText(222, 204, 'browser', T_LBL)}
    ${svgArrow(568, 108, 660, 92)}
    ${svgText(580, 78, 'model API', T_LBL)}
    <path d="M470,352 C545,392 600,388 660,368" fill="none" stroke="#0e7a6f" stroke-width="1.5" stroke-dasharray="5 4" marker-end="url(#docArrow)"/>
    ${svgText(470, 410, 'git + ssh → builds', T_LBL)}
    ${svgText(24, 424, 'as of 2026-12-08 · roster_real.db built 2026-11-30 · fingerprint 970c6aa1…', T_SUB)}
  </svg>`;
  const note = `<div class="doc-note">The optimizer itself is CPU bitset scoring (native C++ via ctypes) — the two Windows boxes are the R&amp;D track for the next engine generation, not a runtime dependency of this app.</div>`;
  return fig('System topology — where everything runs', svg) + note;
}

function renderDocDataLayer() {
  // Purpose: where the data lives and what each table is. One table, three groups.
  const groups = [
    ['The universe — reference data, read-only', [
      ['entities', 'Every organization and solo practice in the country. This is what you contract.', '264,731'],
      ['providers', 'Work locations under an entity, each with a specialty and coordinates. The searchable universe.', '837,621'],
      ['members', 'People in the sample population, with county and home location.', '2,166,060'],
      ['cells', 'Member county × specialty. The unit every score averages over, and where the build radius lives.', '25,136'],
      ['counties', 'County metadata, including county type (urban / suburban / rural). Drives the county-type radius rule.', '—'],
      ['weights', 'Default metric weights, metric → value.', '—'],
    ]],
    ['Your contracts — the data you edit', [
      ['roster', 'The payer master set of contracted entities. A network can only seat entities that are on it.', '—'],
      ['networks', 'Saved network definitions: geography, lines of business, weights, and the radius rule.', '—'],
      ['network_entities', 'Which roster entities sit in which network.', '—'],
    ]],
    ['Derived results — the app writes these', [
      ['network_scores', 'One score row per network: adequacy, access, weighted, plus the detail JSON behind the report.', '—'],
      ['network_entity_service', 'Members served per entity, computed inside the rescore.', '—'],
      ['runs', 'Optimizer run history.', '—'],
      ['build_info', 'Database fingerprint and schema version.', '—'],
    ]],
  ];
  const body = groups.map(([label, rows]) =>
    `<tr><td colspan="3" style="padding-top:14px;color:#0b5d54;font-weight:700;font-size:11px;` +
    `text-transform:uppercase;letter-spacing:0.06em;border-bottom:1px solid #e8e0cd;">${label}</td></tr>` +
    rows.map(([t, what, n]) =>
      `<tr><td style="font-family:ui-monospace,Menlo,monospace;color:#0b5d54;white-space:nowrap;">${t}</td>` +
      `<td>${what}</td><td style="white-space:nowrap;color:#999;">${n}</td></tr>`).join('')).join('');
  const table = `<table class="payer-table"><thead><tr><th>Table</th><th>What it holds</th><th>Rows</th></tr></thead>` +
    `<tbody>${body}</tbody></table>`;
  return `<div class="doc-fig"><h3>The data layer — one SQLite file</h3>` +
    `<div class="doc-note">Purpose: where the data lives and what each table is, in plain terms.</div>` +
    table +
    `<div class="doc-note">Everything lives in a single SQLite file, <b>data/roster_real.db</b> (schema v10). ` +
    `The app reads and writes it with plain SQL — no database server, no ORM. The universe tables come from ` +
    `pinned public sources and never change; the contract tables are what you edit; the derived tables are ` +
    `written by the app and rebuilt on every rescore. Engine caches under engine/cache/ are derived files, ` +
    `not part of the database, and are safe to delete at any time.</div></div>`;
}
renderDocs();

// Topbar status: what the app is doing right now (was a scope badge).
const ACTION_LABELS = {
  '/api/save_network': 'saving network',
  '/api/delete_network': 'deleting network',
  '/api/network_membership': 'updating network membership',
  '/api/network_rescore': 'scoring network',
  '/api/add_roster': 'contracting entity',
  '/api/remove_roster': 'un-contracting entity',
  '/api/set_lobs': 'saving LOBs',
};
let pendingAction = null;

async function api(path, body) {
  pendingAction = ACTION_LABELS[path] || null;
  if (pendingAction) paintStatus('');
  try {
    const res = await fetch(path, { method: 'POST', headers: {'Content-Type': 'application/json'}, body: body ? JSON.stringify(body) : '{}' });
    return res.json();
  } finally {
    pendingAction = null;
    paintStatus(state.log || '');
  }
}

function statusText() {
  if (pendingAction) return ['busy', pendingAction, ''];
  return ['ok', 'ready', ''];
}

function paintStatus(log) {
  const el = document.getElementById('app-status');
  if (!el) return;
  const [cls, head, sub] = statusText();
  el.className = 'status ' + cls;
  el.innerHTML = `<span class="dot"></span><b>${esc(head)}</b>`
    + (sub ? `<span class="muted">${esc(sub)}</span>` : '')
    + (log ? `<span class="muted logline" title="${esc(log)}">${esc(log)}</span>` : '');
}

function loadNetworkSummary() {
  return fetch('/api/networks').then(r => r.json()).then(data => {
    state.networks = data.networks || [];
    paintStatus(state.log);
  }).catch(() => {});
}

function render() {
  renderPayerRoster();
  renderUniverse();
  paintStatus(state.log);
  fetchUniverse(false);
}

function renderPayerRoster() {
  const rollup = state.payer_rollup || { entities: 0, providers: 0, lob_counts: {}, networks: {} };
  const rows = state.payer_roster || [];

  const count = document.getElementById('payer-count');
  if (count) count.textContent = `(${rows.length})`;

  const strip = document.getElementById('payer-strip');
  if (strip) {
    const nets = rollup.networks || { networks: 0, counties: 0, members: 0, states: [] };
    const inNet = rows.filter(r => (r.networks_here || []).length).length;
    const cells = [
      [rows.length, 'entities contracted'],
      [(rollup.providers || 0).toLocaleString(), 'providers contracted'],
      [inNet, 'of them inside a network'],
      [(nets.members || 0).toLocaleString(), 'members in network geographies'],
      [`${(rollup.networks || {}).counties || 0} <small>${((rollup.networks || {}).states || []).join(', ')}</small>`,
       'counties · states in scope'],
    ];
    strip.innerHTML = cells.map(([v, k]) =>
      `<div class="s"><div class="v">${v}</div><div class="k">${esc(k)}</div></div>`).join('');
  }

  const rail = document.getElementById('roster-rail');
  if (rail) {
    const byNet = {};
    for (const r of rows) {
      for (const h of (r.networks_here || [])) {
        const b = byNet[h.name] || { entities: 0, serv: 0, served: 0, tot: 0, scored: true };
        b.entities += 1;
        b.serv += (h.servicing || 0); b.served += (h.served || 0);
        b.tot = Math.max(b.tot, h.members_total || 0);
        if (!h.scored) b.scored = false;
        byNet[h.name] = b;
      }
    }
    const names = Object.keys(byNet).sort();
    const lines = names.map(nm => `<div class="line"><span class="muted">${esc(nm)}</span>` +
      `<b>${byNet[nm].serv.toLocaleString()} <span class="muted">servicing · ` +
      `${byNet[nm].served.toLocaleString()} of ${byNet[nm].tot.toLocaleString()} members` +
      `${byNet[nm].scored ? '' : ' · not scored'}</span></b></div>`).join('');
    rail.innerHTML = `<div class="panel"><h3>Servicing by network</h3>` +
      (lines || '<p class="hint">No contracted entity belongs to a network yet.</p>') +
      `<p class="hint"><strong>Servicing</strong> = records inside that network's geography and specialties ` +
      `within its radius of at least one member. <strong>Members</strong> = distinct members reached, the ` +
      `number that exposes a gap. <button class="small ghost" id="rail-open-networks">Open Networks</button></p></div>` +
      `<div class="panel"><h3>LOB mix</h3><div class="lines">` +
      (Object.entries(rollup.lob_counts || {}).map(([k, v]) =>
        `<div class="line"><span class="muted">${esc(k)}</span><b>${v}</b></div>`).join('') ||
        '<p class="hint">no LOB tags</p>') + '</div></div>';
    const openNet = document.getElementById('rail-open-networks');
    if (openNet) openNet.addEventListener('click', () => {
      const nav = document.querySelector('.nav-item[data-view="networks"]');
      if (nav) nav.click();
    });
  }

  const table = document.getElementById('payer-table');
  const empty = document.getElementById('payer-empty');
  const tbody = document.getElementById('payer-rows');
  table.style.display = rows.length ? 'table' : 'none';
  empty.style.display = rows.length ? 'none' : 'block';
  tbody.innerHTML = '';
  for (const r of rows) {
    const editing = lobEdit && lobEdit.entity === r.entity;
    const lobCell = editing ? lobEditorHtml(r) : lobBadgesHtml(r);
    const tr = document.createElement('tr');
    const shortName = String(r.entity).split(' (Organization-')[0];
    const netsHere = r.networks_here || [];
    const scopeNets = (r.scope_networks || []).filter(s => !netsHere.some(h => h.id === s.id));
    const badges = netsHere.map(h =>
      `<span class="lob-badge" title="${esc(h.name)}: this entity is a member">${esc(h.name)}</span>`);
    badges.push(...scopeNets.map(s =>
      `<span class="lob-badge reach" title="${esc(s.name)}: its geography and specialties reach ${s.rows} of this entity's records, but the entity is not in this network">${esc(s.name)}?</span>`));
    const netCell = badges.length ? badges.join(' ') : '<span class="muted">no network</span>';
    const servTip = netsHere.map(h => `${h.name}: ` + (h.scored
      ? `${h.servicing} servicing providers` : 'in this network but not scored yet')).join(' · ')
      || 'not a member of any network';
    const servCell = netsHere.length
      ? `${(r.servicing_providers || 0).toLocaleString()}<span class="muted"> of ${r.providers.toLocaleString()}</span>`
      : '<span class="muted">—</span>';
    const memCell = netsHere.length
      ? `${(r.members_served || 0).toLocaleString()}${r.union_exact ? '' : '<span class="muted"> ~</span>'}`
      : '<span class="muted">—</span>';
    const memTip = (netsHere.length
      ? `${(r.members_served || 0).toLocaleString()} of ${(r.members_total || 0).toLocaleString()} network members — `
        + netsHere.map(h => `${h.name}: ` + (Object.entries(h.cells || {})
      .map(([k, v]) => `${k.replace('|', ' ')} ${v[0]}/${v[1]}`).join(' · ') || 'no cells scored')).join(' | ')
      : 'not a member of any network');
    tr.innerHTML = `
      <td class="nm" title="${esc(r.entity)}"><strong>${esc(shortName)}</strong></td>
      <td>${lobCell}</td>
      <td class="num" title="${esc(servTip)}">${servCell}</td>
      <td class="num" title="${esc(memTip)}">${memCell}</td>
      <td><span class="cnt" title="${esc((r.specialties || []).join(' · '))}">${(r.specialties || []).length}</span></td>
      <td><span class="cnt" title="${esc((r.counties || []).map(c => c.charAt(0).toUpperCase() + c.slice(1)).join(' · '))}">${(r.counties || []).length}</span></td>
      <td>${netCell}</td>
      <td class="row-actions"><button class="small ghost rm-btn" data-e="${esc(r.entity)}" title="Un-contract from the payer roster">Remove</button></td>`;
    if (editing) wireLobEditor(tr, r);
    else {
      const eb = tr.querySelector('.lob-edit-btn');
      if (eb) eb.addEventListener('click', () => {
        lobEdit = { entity: r.entity, lobs: [...(r.lobs || [])] };
        renderPayerRoster();
      });
    }
    const rm = tr.querySelector('.rm-btn');
    if (rm) rm.addEventListener('click', async () => {
      if (!confirm(`Un-contract '${rm.dataset.e}' from the payer roster?`)) return;
      lobEdit = null;
      const data = await api('/api/remove_roster', { entity: rm.dataset.e });
      state.log = data.log || '';
      applyState(data);
    });
    tbody.appendChild(tr);
  }
}

function lobBadgesHtml(r) {
  const badges = r.lobs && r.lobs.length
    ? r.lobs.map(lob => `<span class="lob-badge">${esc(lob)}</span>`).join('')
    : `<span class="lob-badge no-lob">no LOB tag</span>`;
  return `${badges}<button class="lob-edit-btn" title="Change this entity's LOBs">edit</button>`;
}

const LOB_DEFAULTS = ['commercial', 'medicare', 'regional commercial'];
function lobVocab() {
  const v = new Set(LOB_DEFAULTS);
  for (const r of (state.payer_roster || [])) for (const l of (r.lobs || [])) v.add(l);
  return [...v].sort();
}

function rerenderAfterLobEdit() {
  // The editor lives on two views; re-render whichever one is on screen.
  const active = document.querySelector('.view.active');
  if (active && active.dataset.view === 'universe') fetchUniverse(false);
  else renderPayerRoster();
}

function lobEditorHtml(r) {
  const sel = lobEdit.lobs;
  const vocab = [...new Set([...lobVocab(), ...sel])].sort();
  const pills = vocab.map(lob =>
    `<button class="lob-pill${sel.includes(lob) ? ' on' : ''}" data-lob="${esc(lob)}">${esc(lob)}</button>`).join('');
  return `<div class="lob-edit">${pills}` +
    `<input class="lob-new" placeholder="add LOB…" maxlength="48` +
    `" title="Type a new LOB and press Enter"><button class="small lob-save">Save</button>` +
    `<button class="small ghost lob-cancel">Cancel</button></div>`;
}

function wireLobEditor(tr, r) {
  tr.querySelectorAll('.lob-pill').forEach(b => b.addEventListener('click', () => {
    const lob = b.dataset.lob;
    const i = lobEdit.lobs.indexOf(lob);
    if (i >= 0) lobEdit.lobs.splice(i, 1); else lobEdit.lobs.push(lob);
    b.classList.toggle('on');
  }));
  const input = tr.querySelector('.lob-new');
  const addNew = () => {
    const lob = input.value.trim().toLowerCase();
    if (!lob) return;
    if (!lobEdit.lobs.includes(lob)) lobEdit.lobs.push(lob);
    renderPayerRoster();
    const ni = document.querySelector('#payer-rows .lob-new');
    if (ni) ni.focus();
  };
  input.addEventListener('keydown', e => { if (e.key === 'Enter') { e.preventDefault(); addNew(); } });
  tr.querySelector('.lob-save').addEventListener('click', async () => {
    const data = await api('/api/set_lobs', { entity: r.entity, lobs: lobEdit.lobs });
    lobEdit = null;
    state.log = data.log || '';
    await refresh();
    rerenderAfterLobEdit();
  });
  tr.querySelector('.lob-cancel').addEventListener('click', () => { lobEdit = null; rerenderAfterLobEdit(); });
  input.focus();
}

function renderUniverse() {
  const rows = state.universe_rows || [];
  const total = state.universe_total || 0;
  const rollup = state.universe_rollup || { entities: 0, providers: 0, counties: [], specialties: [], members: 0 };

  const count = document.getElementById('universe-count');
  if (count) count.textContent = `(${total.toLocaleString()} entities)`;

  const strip = document.getElementById('universe-strip');
  if (strip) {
    const off = state.universe_offset || 0;
    const cells = [
      [(rollup.entities || 0).toLocaleString(), 'entities available nationwide'],
      [(rollup.providers || 0).toLocaleString(), 'provider records nationwide'],
      [`<span class="cnt" title="${esc((rollup.specialties || []).join(' · '))}">${(rollup.specialties || []).length}</span>`, 'specialties in the data'],
      [total ? `${(off + 1).toLocaleString()}–${(off + rows.length).toLocaleString()}` : '—',
       `of ${total.toLocaleString()} · any geography`],
    ];
    strip.innerHTML = cells.map(([v, k]) =>
      `<div class="s"><div class="v">${v}</div><div class="k">${esc(k)}</div></div>`).join('');
  }

  // filter selects, rebuilt only when the option set changes (scope/selection changed)
  const spSel = document.getElementById('uni-specialty');
  if (spSel && spSel.dataset.opts !== (rollup.specialties || []).join('|')) {
    spSel.dataset.opts = (rollup.specialties || []).join('|');
    spSel.innerHTML = '<option value="">All specialties</option>' +
      (rollup.specialties || []).map(s => `<option value="${esc(s)}">${esc(s)}</option>`).join('');
  }
  if (spSel) spSel.value = state.universe_specialty || '';
  const stSel = document.getElementById('uni-state');
  if (stSel && stSel.dataset.opts !== (rollup.states || []).join('|')) {
    stSel.dataset.opts = (rollup.states || []).join('|');
    stSel.innerHTML = '<option value="">All states</option>' +
      (rollup.states || []).map(s => `<option value="${esc(s)}">${esc(String(s).toUpperCase())}</option>`).join('');
  }
  if (stSel) stSel.value = state.universe_state || '';
  const coIn = document.getElementById('uni-county');
  const coList = document.getElementById('uni-county-list');
  const counties = (state.universe_state && (rollup.counties_by_state || {})[state.universe_state]) || rollup.counties || [];
  if (coList && coList.dataset.opts !== counties.join('|')) {
    coList.dataset.opts = counties.join('|');
    coList.innerHTML = counties.map(c => `<option value="${esc(c)}">`).join('');
  }
  if (coIn && document.activeElement !== coIn) coIn.value = state.universe_county || '';
  const qIn = document.getElementById('uni-q');
  if (qIn && document.activeElement !== qIn) qIn.value = state.universe_q || '';

  const table = document.getElementById('universe-table');
  const empty = document.getElementById('universe-empty');
  const tbody = document.getElementById('universe-rows');
  table.style.display = rows.length ? 'table' : 'none';
  empty.style.display = rows.length ? 'none' : 'block';
  tbody.innerHTML = '';
  for (const r of rows) {
    const tr = document.createElement('tr');
    const editing = lobEdit && lobEdit.entity === r.entity;
    const action = r.in_roster
      ? `<button class="small ghost rm-btn" data-e="${esc(r.entity)}" title="Un-contract from the payer roster">Remove</button>`
      : `<button class="small add-btn" data-e="${esc(r.entity)}" title="Add to payer roster">Add</button>`;
    const lobBtn = `<button class="small ghost lob-edit-btn" data-e="${esc(r.entity)}" title="Set line of business before contracting">LOB</button>`;
    const shortName = String(r.entity).split(' (Organization-')[0];
    const coList = (r.counties || []).map(c => c.charAt(0).toUpperCase() + c.slice(1));
    const more = (r.county_total || 0) > coList.length ? ` (+${r.county_total - coList.length} more)` : '';
    tr.innerHTML = `
      <td class="nm" title="${esc(r.entity)}"><strong>${esc(shortName)}</strong></td>
      <td class="num">${r.providers.toLocaleString()}</td>
      <td><span class="cnt" title="${esc((r.specialties || []).join(' · '))}">${(r.specialties || []).length}</span></td>
      <td><span class="cnt" title="${esc(coList.join(' · '))}${more}">${(r.county_total || coList.length)}</span></td>
      <td><span class="cnt" title="${esc((r.states || []).join(' · '))}">${(r.states || []).length}</span></td>
      <td class="row-actions">${editing ? lobEditorHtml(r) : action + ' ' + lobBtn}</td>`;
    if (editing) {
      wireLobEditor(tr, r);
      tbody.appendChild(tr);
      continue;
    }
    const lb = tr.querySelector('.lob-edit-btn');
    if (lb) lb.addEventListener('click', () => {
      lobEdit = { entity: r.entity, lobs: [...(r.lobs || [])] };
      renderUniverse();
    });
    const btn = tr.querySelector('.add-btn');
    if (btn) btn.addEventListener('click', async () => {
      const data = await api('/api/add_roster', { entity: btn.dataset.e });
      state.log = data.log || '';
      applyState(data);
      fetchUniverse(false);  // flip the Add/Remove badge on this page
    });
    const rbtn = tr.querySelector('.rm-btn');
    if (rbtn) rbtn.addEventListener('click', async () => {
      if (!confirm(`Un-contract '${rbtn.dataset.e}' from the payer roster?`)) return;
      const data = await api('/api/remove_roster', { entity: rbtn.dataset.e });
      state.log = data.log || '';
      applyState(data);
      fetchUniverse(false);
    });
    tbody.appendChild(tr);
  }

  const info = document.getElementById('uni-page-info');
  const off = state.universe_offset || 0;
  if (info) info.textContent = total ? `${off + 1}–${off + rows.length} of ${total.toLocaleString()}` : '';
  const prev = document.getElementById('uni-prev');
  const next = document.getElementById('uni-next');
  if (prev) prev.disabled = off <= 0;
  if (next) next.disabled = off + rows.length >= total;
}

function fetchUniverse(resetOffset) {
  if (resetOffset) state.universe_offset = 0;
  const p = new URLSearchParams();
  if (state.universe_q) p.set('q', state.universe_q);
  if (state.universe_state) p.set('state', state.universe_state);
  if (state.universe_specialty) p.set('specialty', state.universe_specialty);
  if (state.universe_county) p.set('county', state.universe_county);
  p.set('offset', String(state.universe_offset || 0));
  p.set('limit', String(state.universe_limit || 50));
  p.set('sort', state.universe_sort || 'providers');
  return fetch('/api/universe?' + p.toString()).then(r => r.json()).then(data => {
    state.universe_rows = data.rows || [];
    state.universe_total = data.total || 0;
    state.universe_rollup = data.rollup || state.universe_rollup;
    renderUniverse();
  }).catch(() => {});
}

async function refresh() {
  const res = await fetch('/api/state');
  applyState(await res.json());
}

function applyState(data) {
  // Error payloads carry no state fields — merging them would blank every
  // column, so surface the message and keep the current view.
  if (data && data.error) {
    state.log = data.message || data.error;
    render();
    return;
  }
  state.scope = data.scope || null;
  state.distance_weight = data.distance_weight;
  state.weights = data.weights || {};
  state.county_type_radii = data.county_type_radii || state.county_type_radii;
  state.providers = data.providers;
  state.members = data.members;
  state.payer_roster = data.payer_roster || [];
  state.payer_rollup = data.payer_rollup || null;
  state.universe_rollup = data.universe_rollup || state.universe_rollup;
  render();
}

document.getElementById('uni-apply').addEventListener('click', () => {
  state.universe_q = (document.getElementById('uni-q').value || '').trim();
  state.universe_state = document.getElementById('uni-state').value;
  state.universe_specialty = document.getElementById('uni-specialty').value;
  state.universe_sort = document.getElementById('uni-sort').value;
  state.universe_county = document.getElementById('uni-county').value;
  fetchUniverse(true);
});
document.getElementById('uni-state').addEventListener('change', () => {
  // state propagates to the county typeahead immediately (and clears a county that no longer applies)
  state.universe_state = document.getElementById('uni-state').value;
  state.universe_county = '';
  const coIn = document.getElementById('uni-county'); if (coIn) coIn.value = '';
  renderUniverse();
});
let uniDebounce = null;
document.getElementById('uni-q').addEventListener('input', () => {
  clearTimeout(uniDebounce);
  uniDebounce = setTimeout(() => {
    state.universe_q = (document.getElementById('uni-q').value || '').trim();
    fetchUniverse(true);
  }, 350);
});
document.getElementById('uni-q').addEventListener('keydown', e => { if (e.key === 'Enter') document.getElementById('uni-apply').click(); });
document.getElementById('uni-sort').addEventListener('change', () => {
  state.universe_sort = document.getElementById('uni-sort').value;
  fetchUniverse(true);
});
document.getElementById('uni-county').addEventListener('keydown', e => { if (e.key === 'Enter') document.getElementById('uni-apply').click(); });
document.getElementById('uni-reset').addEventListener('click', () => {
  state.universe_q = ''; state.universe_state = ''; state.universe_specialty = ''; state.universe_county = '';
  const qIn = document.getElementById('uni-q'); if (qIn) qIn.value = '';
  fetchUniverse(true);
});
document.getElementById('uni-prev').addEventListener('click', () => {
  state.universe_offset = Math.max(0, (state.universe_offset || 0) - (state.universe_limit || 50));
  fetchUniverse(false);
});
document.getElementById('uni-next').addEventListener('click', () => {
  const n = (state.universe_offset || 0) + (state.universe_limit || 50);
  if (n < (state.universe_total || 0)) { state.universe_offset = n; fetchUniverse(false); }
});

// ── networks (stored definitions; scoring per-network arrives with Phase 2) ──
let netEdit = null;  // form draft while creating/editing

async function fetchNetworks() {
  const res = await fetch('/api/networks');
  const data = await res.json();
  state.networks = data.networks || [];
  renderNetworks();
}

function netCountyLabel(c, multi) {
  const i = String(c).indexOf(':');
  if (i < 0) return String(c);
  const st = c.slice(0, i), name = c.slice(i + 1);
  return multi ? `${name} (${st})` : name;
}

function renderNetworks() {
  const list = document.getElementById('net-list');
  const empty = document.getElementById('net-empty');
  const summary = document.getElementById('net-suite-summary');
  if (!list) return;
  list.innerHTML = '';
  const nets = state.networks || [];
  if (empty) empty.style.display = nets.length ? 'none' : 'block';
  if (summary) {
    if (!nets.length) { summary.innerHTML = ''; }
    else {
      const states = [...new Set(nets.flatMap(x => (x.states && x.states.length) ? x.states : [x.state]))].sort();
      const scored = nets.filter(x => x.score).length;
      const specs = [...new Set(nets.flatMap(x => x.specialties || []))].sort();
      const anyOpenSpec = nets.some(x => !(x.specialties && x.specialties.length));
      const reach = nets.reduce((t, x) => t + Number((x.overlap || {}).providers_here || 0), 0);
      const cells = [
        [nets.length, 'networks defined'],
        [scored, `scored · ${nets.length - scored} waiting for entities`],
        [`<span class="cnt" title="${esc(states.join(' · '))}">${states.length}</span>`, 'states in the suite'],
        [anyOpenSpec ? 'all' : `<span class="cnt" title="${esc(specs.join(' · '))}">${specs.length}</span>`,
         'specialties across the suite'],
        [reach.toLocaleString(), 'roster providers within their geographies'],
      ];
      summary.innerHTML = `<div class="strip">` + cells.map(([v, k]) =>
        `<div class="s"><div class="v">${v}</div><div class="k">${esc(k)}</div></div>`).join('') +
        `</div><p class="hint">Each card below is the whole definition — geography, specialties, LOBs, the radius rule in force, the objective, and the score stored for it.</p>`;
    }
  }
  paintStatus(state.log);
  for (const n of nets) {
    const card = document.createElement('div');
    card.className = 'net-card';
    card.classList.toggle('unscored', !n.score);
    const geoBits = Object.entries(n.geo || {}).map(([st, cos]) =>
      cos && cos.length ? `${st} · ${cos.length} counties (${cos.map(c => c).join(', ')})` : `${st} · all counties`);
    const r = n.radius || {};
    const w = n.weights || {};
    const adeq = w.adequacy != null ? w.adequacy : '—';
    const acc = w.access != null ? w.access : (w.distance != null ? w.distance : '—');
    const defBits = [
      geoBits.join(' · ') || 'no geography yet',
      (n.specialties && n.specialties.length) ? `${n.specialties.length} specialties` : 'all specialties',
      (n.lobs && n.lobs.length) ? n.lobs.join(', ') : 'all LOBs',
      r.short ? `${r.short} — ${r.text}` : 'radius rule not set',
    ];
    const ov = n.overlap || {};
    card.innerHTML = `
      <div class="net-card-head"><strong>${esc(n.name)}</strong>
        <span class="muted" style="font-size:11px" title="Suite weight — how much this network counts when its score is combined with the other networks. Not the adequacy / access objective.">suite weight ×${n.suite_weight}</span>
        <span class="row-actions">
          <button class="small ghost" data-edit="${n.id}">Edit</button>
          <button class="small ghost" data-del="${n.id}">Delete</button>
        </span></div>
      <div class="defline">${esc(defBits.join(' · '))} · <span class="cnt" title="This network's own objective weights. There is no suite-wide objective: each network carries its own adequacy / access balance.">objective: adequacy ${adeq} / access ${acc}</span></div>
      <div style="display:flex;gap:10px;align-items:center;flex-wrap:wrap;margin-top:4px">
        <button class="small" data-detail="${n.id}" title="Entities contracted into this network. The people they cover are members, counted separately.">Entities in network (${n.entity_count || 0})</button>
        <span class="muted" style="font-size:11.5px">${Number(ov.providers_here || 0).toLocaleString()} providers within scope of the payer roster here · ${ov.entities || 0} ${(ov.entities || 0) === 1 ? 'entity reaches' : 'entities reach'} it (of ${Number(ov.providers_total || 0).toLocaleString()} contracted)</span>
      </div>
      ${n.score
        ? `<div class="scoreline"><span>adequacy <b>${n.score.adequacy}</b></span>` +
          `<span>access <b>${n.score.access}</b></span>` +
          `<span>weighted <b>${n.score.weighted}</b></span>` +
          `<span class="muted">scored ${esc(n.score.scored_at)} · ${esc(n.radius_text || '')}</span>` +
          (n.score && n.score.stale ? '<span class="lob-badge" style="background:#b45309;color:#fff">stored score is out of date — ' + esc((n.score.stale_reasons || ['something scored has since changed']).join(' · ')) + '</span>' : '') +
          `</div>`
        : '<div class="scoreline"><span class="muted">not scored — add entities, then score this network</span></div>'}
      <div class="net-detail" id="net-detail-${n.id}" style="display:none"></div>`;
    const eb = card.querySelector('[data-edit]');
    eb.addEventListener('click', () => openNetEditor(n));
    const dt = card.querySelector('[data-detail]');
    dt.addEventListener('click', () => toggleNetDetail(n.id));
    const db = card.querySelector('[data-del]');
    db.addEventListener('click', async () => {
      if (!confirm(`Delete network '${n.name}'?`)) return;
      const data = await api('/api/delete_network', { id: n.id });
      state.networks = data.networks || [];
      state.log = data.log || '';
      renderNetworks();
    });
    list.appendChild(card);
  }
}

// ---- network membership: entities contracted INTO one network + its stored score ----
function paintNetDetail(id, box, data) {
  const net = data.network, r = data.radius, sc = data.scope_counts || {};
  const lobText = (net.lobs && net.lobs.length) ? ' (LOB: ' + net.lobs.join(', ') + ')' : ' (any LOB)';
  const zero = '<span class="lob-badge" style="background:#b45309;color:#fff">0 providers within scope</span>';
  const inScope = n2 => n2 === 1 ? '1 specialty' : n2 + ' specialties';
  const mine = data.entities.map(e => `<tr>
      <td>${esc(e.name)}</td>
      <td>${(e.lobs && e.lobs.length) ? esc(e.lobs.join(', ')) : '—'}</td>
      <td>${e.rows_in_scope ? '<strong>' + e.rows_in_scope + '</strong> providers within scope · ' + inScope(e.specialties_in_scope) : zero}</td>
      <td><button class="small ghost" data-netrm="${id}|${e.entity_id}">Remove</button></td></tr>`).join('');
  const cand = data.candidates.map(c => `<tr>
      <td>${esc(c.name)}</td>
      <td>${c.rows_in_scope ? '<strong>' + c.rows_in_scope + '</strong> providers within scope' : zero}</td>
      <td><button class="small" data-netadd="${id}|${c.entity_id}">+ Add</button></td></tr>`).join('');
  const score = data.score;
  const scoreHtml = score
    ? `<table class="payer-table" style="font-size:12px;margin-top:10px">
        <thead><tr><th title="stored score: recomputed only when you ask or when membership changes">Scored (stored)</th>
          <th>Adequacy</th><th>Access</th><th>Weighted</th><th>Cells</th>
          <th title="people living in the cells this network covers — the population adequacy and access are computed over">Members (people)</th>
          <th title="provider records inside the geography and specialties this network covers">Providers within scope</th>
          <th title="entities contracted into this network">Entities in network</th></tr></thead>
        <tbody><tr><td>${esc(score.scored_at)}${score.stale ? ' · ' + esc((score.stale_reasons || ['changed since scoring']).join(' · ')) : ''}</td>
          <td><strong>${score.adequacy}</strong></td><td><strong>${score.access}</strong></td>
          <td><strong>${score.weighted}</strong></td><td>${score.cells}</td>
          <td>${Number(score.members).toLocaleString()}</td><td>${Number(score.provider_rows).toLocaleString()}</td>
          <td>${score.entities}</td></tr></tbody></table>`
    : '<div class="muted" style="font-size:11.5px;margin-top:8px">No stored score yet — score this network to compute adequacy / access for exactly these entities.</div>';
  box.innerHTML = `
    <div style="display:flex;gap:18px;flex-wrap:wrap;margin-top:8px">
      <div style="flex:1.25;min-width:330px">
        <div class="panel-title" style="font-size:12px">Contracted into this network
          <span class="muted">(${data.entities.length})</span></div>
        <table class="payer-table" style="font-size:12px"><thead><tr><th>Entity</th><th>LOB</th>
          <th title="provider records this entity has inside the geography and specialties this network covers">Providers within scope <span class="muted">(geography and specialty)</span></th><th></th></tr></thead>
          <tbody>${mine || '<tr><td colspan="4" class="muted">Nothing contracted into this network yet.</td></tr>'}</tbody></table>
      </div>
      <div style="flex:1;min-width:300px">
        <div class="panel-title" style="font-size:12px">Add from the contracted roster${esc(lobText)}</div>
        <table class="payer-table" style="font-size:12px"><thead><tr><th>Roster entity</th><th>Providers within scope</th><th></th></tr></thead>
          <tbody>${cand || '<tr><td colspan="3" class="muted">No roster entity matches these LOBs.</td></tr>'}</tbody></table>
      </div>
    </div>
    <div class="muted" style="font-size:11.5px;margin-top:8px">Radius in force: <strong>${esc(r.short)}</strong> — ${esc(r.text)}
      · scope: ${sc.cells || 0} cells · ${Number(sc.members || 0).toLocaleString()} members (people)</div>
    ${scoreHtml}
    <div style="margin-top:8px"><button class="btn" data-netrescore="${id}">Score this network now</button>
      <span class="muted" id="net-score-state-${id}" style="font-size:11.5px"></span></div>`;
  box.querySelectorAll('[data-netadd]').forEach(b => b.addEventListener(
    'click', () => netMembership(id, b.dataset.netadd.split('|')[1], true)));
  box.querySelectorAll('[data-netrm]').forEach(b => b.addEventListener(
    'click', () => netMembership(id, b.dataset.netrm.split('|')[1], false)));
  const rb = box.querySelector('[data-netrescore]');
  if (rb) rb.addEventListener('click', () => netRescore(id));
}

function openNetDetailPanel(id, detail) {
  const box = document.getElementById('net-detail-' + id);
  if (!box || !detail) return;
  box.style.display = 'block';
  paintNetDetail(id, box, detail);
}

async function renderNetDetail(id) {
  const box = document.getElementById('net-detail-' + id);
  if (!box) return;
  box.innerHTML = '<div class="muted" style="font-size:11.5px">loading network membership…</div>';
  const res = await fetch('/api/network_detail?id=' + encodeURIComponent(id));
  const data = await res.json();
  if (data.error) { box.innerHTML = `<div class="muted">${esc(data.error)}</div>`; return; }
  paintNetDetail(id, box, data);
}

async function toggleNetDetail(id) {
  const box = document.getElementById('net-detail-' + id);
  if (!box) return;
  if (box.style.display === 'none') { box.style.display = 'block'; await renderNetDetail(id); }
  else { box.style.display = 'none'; }
}

async function refreshNetworkList() {
  const res = await fetch('/api/networks');
  const list = await res.json();
  state.networks = list.networks || state.networks;
  renderNetworks();
}

async function netMembership(id, entityId, add) {
  const data = await api('/api/network_membership', { id: id, entity: entityId, add: add });
  if (data.error) { alert(data.error); return; }
  state.log = data.message || state.log;
  await refreshNetworkList();
  openNetDetailPanel(id, data.detail);
}

async function netRescore(id) {
  const st = document.getElementById('net-score-state-' + id);
  if (st) st.textContent = 'scoring this network…';
  const data = await api('/api/network_rescore', { id: id });
  const r = data.result || {};
  if (data.error || r.error) {
    if (st) st.textContent = 'failed: ' + (data.error || r.error);
    return;
  }
  if (st) st.textContent = `scored in ${r.elapsed}s — adequacy ${r.adequacy} · access ${r.access} · weighted ${r.weighted}`;
  await refreshNetworkList();
  openNetDetailPanel(id, data.detail);
}

function openNetEditor(n) {
  const roll = state.universe_rollup || {};
  const base = n ? JSON.parse(JSON.stringify(n)) : {
    id: null, name: '',
    states: [],
    counties: [], specialties: [], lobs: [], suite_weight: 1,
    weights: { adequacy: +(1 - (state.distance_weight || 0.3)).toFixed(2),
               distance: state.distance_weight || 0.3, columns: {} },
    radius_mode: 'global', radius_mi: null, radii: null,
  };
  if (n && !(base.states && base.states.length)) base.states = base.state ? [base.state] : ['mi'];
  if (!base.weights) base.weights = { adequacy: 0.7, distance: 0.3, columns: {} };
  if (!base.weights.columns) base.weights.columns = {};
  if (!base.radii) base.radii = null;
  delete base.overlap;
  netEdit = base;
  document.getElementById('net-editor-panel').style.display = 'block';
  document.getElementById('net-editor-title').textContent = n ? `Edit — ${n.name}` : 'New network';
  document.getElementById('net-name').value = base.name || '';
  document.getElementById('net-suite-weight').value = base.suite_weight;
  document.getElementById('net-radius-miles').value = base.radius_mi || 15;
  document.querySelectorAll('input[name="net-radius-mode"]').forEach(r => { r.checked = (r.value === base.radius_mode); });
  updateNetRadiusUI();
  renderNetStates();
  updateNetCountyList();
  renderNetChips();
  renderNetPills('net-specialties', 'specialties', (roll.specialties || []).slice().sort());
  renderNetPills('net-lobs', 'lobs', lobVocab());
  renderNetWeights();
  document.getElementById('net-editor-panel').scrollIntoView({ behavior: 'smooth', block: 'start' });
}

function renderNetStates() {
  const chips = document.getElementById('net-state-chips');
  chips.innerHTML = netEdit.states.map(s =>
    `<button class="lob-pill on" data-s="${esc(s)}" style="margin:0 4px 3px 0">${esc(s)} ×</button>`).join('');
  chips.querySelectorAll('button').forEach(b => b.addEventListener('click', () => {
    netEdit.states = netEdit.states.filter(s => s !== b.dataset.s);
    netEdit.counties = netEdit.counties.filter(c => !String(c).startsWith(b.dataset.s + ':'));
    renderNetStates(); renderNetChips(); updateNetCountyList();
  }));
  const roll = state.universe_rollup || {};
  const list = document.getElementById('net-state-list');
  list.innerHTML = (roll.states || []).filter(s => !netEdit.states.includes(s))
    .map(s => `<option value="${esc(s)}">`).join('');
}

function updateNetCountyList() {
  const byState = (state.universe_rollup && state.universe_rollup.counties_by_state) || {};
  const list = document.getElementById('net-county-list');
  const multi = netEdit.states.length > 1;
  const sel = new Set(netEdit.counties);
  const opts = [];
  for (const st of netEdit.states) {
    for (const c of (byState[st] || [])) {
      const key = `${st}:${c}`;
      if (!sel.has(key) && !sel.has(c)) opts.push(`<option value="${esc(netCountyLabel(key, multi))}">`);
    }
  }
  list.innerHTML = opts.join('');
}

function renderNetChips() {
  const chips = document.getElementById('net-county-chips');
  const multi = netEdit.states.length > 1;
  chips.innerHTML = netEdit.counties.map(c =>
    `<button class="lob-pill on" data-c="${esc(c)}" style="margin:0 4px 3px 0">${esc(netCountyLabel(c, multi))} ×</button>`).join('');
  chips.querySelectorAll('button').forEach(b => b.addEventListener('click', () => {
    netEdit.counties = netEdit.counties.filter(c => c !== b.dataset.c);
    renderNetChips();
    updateNetCountyList();
  }));
}

function renderNetPills(elId, key, vocab) {
  const el = document.getElementById(elId);
  el.innerHTML = vocab.map(v =>
    `<button class="lob-pill${netEdit[key].includes(v) ? ' on' : ''}" data-v="${esc(v)}" style="margin:0 4px 3px 0">${esc(v)}</button>`).join('');
  el.querySelectorAll('button').forEach(b => b.addEventListener('click', () => {
    const v = b.dataset.v;
    netEdit[key] = netEdit[key].includes(v) ? netEdit[key].filter(x => x !== v) : [...netEdit[key], v];
    renderNetPills(elId, key, vocab);
  }));
}

function renderNetWeights() {
  const el = document.getElementById('net-weights');
  const acc = netEdit.weights.distance != null ? Number(netEdit.weights.distance) : 0.3;
  const adeq = netEdit.weights.adequacy != null ? Number(netEdit.weights.adequacy) : +(1 - acc).toFixed(2);
  el.innerHTML = `<label class="radio-row">adequacy <input type="number" data-w="adequacy" min="0" max="1" step="0.05" value="${adeq}" size="4"></label>` +
    `<label class="radio-row">access <input type="number" data-w="distance" min="0" max="1" step="0.05" value="${acc}" size="4"></label>` +
    `<span class="muted" id="net-w-sum"></span>`;
  const upd = () => {
    const a = Number(el.querySelector('[data-w="adequacy"]').value) || 0;
    const d = Number(el.querySelector('[data-w="distance"]').value) || 0;
    const ok = Math.abs(a + d - 1) <= 0.011;
    el.querySelector('#net-w-sum').textContent = ok ? '✓ sum 1' : `sum ${+(a + d).toFixed(2)} — must be 1`;
    netEdit.weights = { adequacy: a, distance: d, columns: netEdit.weights.columns || {} };
  };
  el.querySelectorAll('input').forEach(inp => inp.addEventListener('input', upd));
  upd();
}

function updateNetRadiusUI() {
  const mode = netEdit.radius_mode;
  document.getElementById('net-radii-grid').style.display = mode === 'county_type' ? 'block' : 'none';
  document.getElementById('net-radius-miles').disabled = mode !== 'global';
  if (mode === 'global') {
    netEdit.radius_mi = Number(document.getElementById('net-radius-miles').value) || 15;
  }
  if (mode === 'county_type' && !(netEdit.radii && Object.keys(netEdit.radii).length)) {
    netEdit.radii = { ...(state.county_type_radii || {}) };  // pre-fill from the data-layer defaults
  }
  renderNetRadii();
}

function renderNetRadii() {
  const el = document.getElementById('net-radii-grid');
  const radii = netEdit.radii || {};
  const defaults = state.county_type_radii || {};
  const types = Object.keys(defaults).length ? Object.keys(defaults) : ['urban', 'suburban', 'rural'];
  el.innerHTML = types.map(t =>
    `<label class="radio-row">${esc(t)} <input type="number" data-r="${esc(t)}" min="1" max="200" step="1" value="${radii[t] != null ? radii[t] : defaults[t] || ''}" size="4"> mi</label>`).join('');
  el.querySelectorAll('input').forEach(inp => inp.addEventListener('input', () => {
    netEdit.radii = netEdit.radii || {};
    const v = Number(inp.value);
    if (v > 0) netEdit.radii[inp.dataset.r] = v; else delete netEdit.radii[inp.dataset.r];
  }));
}

document.getElementById('net-new').addEventListener('click', () => openNetEditor(null));
document.getElementById('net-cancel').addEventListener('click', () => {
  netEdit = null;
  document.getElementById('net-editor-panel').style.display = 'none';
});
const netStateInput = document.getElementById('net-state-input');
netStateInput.addEventListener('keydown', (e) => {
  if (e.key !== 'Enter') return;
  if (!netEdit) return;
  const roll = state.universe_rollup || {};
  const v = netStateInput.value.trim().toLowerCase();
  const opts = roll.states || [];
  const hit = opts.includes(v) ? v : opts.find(s => s.startsWith(v));
  if (hit && !netEdit.states.includes(hit)) {
    netEdit.states = [...netEdit.states, hit].sort();
    renderNetStates(); renderNetChips(); updateNetCountyList();
  }
  netStateInput.value = '';
});
const netCountyInput = document.getElementById('net-county-input');
netCountyInput.addEventListener('keydown', (e) => {
  if (e.key !== 'Enter') return;
  const raw = netCountyInput.value.trim().toLowerCase();
  if (!raw || !netEdit) return;
  const byState = (state.universe_rollup && state.universe_rollup.counties_by_state) || {};
  let key = null;
  const m = raw.match(/^([^(]+)\\((\\w{2})\\)\\s*$/);        // "wayne (mi)" from the datalist
  if (m) key = `${m[2]}:${m[1].trim()}`;
  else if (raw.includes(':')) key = raw;
  else {
    for (const st of netEdit.states) {
      const opts = byState[st] || [];
      const hit = opts.includes(raw) ? raw : opts.find(c => c.startsWith(raw));
      if (hit) { key = `${st}:${hit}`; break; }
    }
  }
  if (key && !netEdit.counties.includes(key)) {
    netEdit.counties = [...netEdit.counties, key].sort();
    renderNetChips();
    updateNetCountyList();
  }
  netCountyInput.value = '';
});
document.querySelectorAll('input[name="net-radius-mode"]').forEach(r =>
  r.addEventListener('change', (e) => { netEdit.radius_mode = e.target.value; updateNetRadiusUI(); }));
document.getElementById('net-radius-miles').addEventListener('input', (e) => {
  if (netEdit) netEdit.radius_mi = Number(e.target.value);
});
document.getElementById('net-save').addEventListener('click', async () => {
  if (!netEdit) return;
  const payload = {
    id: netEdit.id,
    name: document.getElementById('net-name').value.trim(),
    states: netEdit.states,
    counties: netEdit.counties,
    specialties: netEdit.specialties,
    lobs: netEdit.lobs,
    suite_weight: Number(document.getElementById('net-suite-weight').value) || 1,
    weights: netEdit.weights,
    radius_mode: netEdit.radius_mode,
    radius_mi: netEdit.radius_mi,
    radii: netEdit.radii || {},
  };
  if (!payload.name) { state.log = 'Network needs a name'; return; }
  if (!payload.states.length) { state.log = 'Network needs at least one state'; return; }
  const wa = Number(netEdit.weights.adequacy), wd = Number(netEdit.weights.distance);
  if (!(Math.abs(wa + wd - 1) <= 0.011)) { state.log = 'Objective weights must sum to 1'; return; }
  const data = await api('/api/save_network', payload);
  if (data.error) { state.log = data.error; return; }
  state.networks = data.networks || [];
  state.log = data.log || '';
  netEdit = null;
  document.getElementById('net-editor-panel').style.display = 'none';
  renderNetworks();
});

refresh();
fetchNetworks();
loadGeoFigure();
</script>
</body>
</html>
"""


# The Optimization section — live-roster scoring, candidate lists, set-asides and
# the plan — is tabled (owner decision: the roster/network/universe data layer comes
# first). Its view, its wiring and the in-process scoring engine it drove live at
# commit dab823e: git show dab823e:src/roster_optimizer/web_app.py
# Networks scoring (_score_network) builds its own engine per network from SQLite
# (reusing a fingerprint-keyed engine cache between rescores) and is unaffected.
# What remains here is the data layer: SQLite answers every listing.
class _State:
    """In-process app state (single-threaded via a lock)."""

    def __init__(self, pool, members, thresholds, weights=None, distance_weight=0.0, scope=None,
                 payer_roster=None, db_path=None):
        self.scope = scope
        self.db_path = db_path
        self._nat_rollup = None
        self._member_census: dict[tuple[str, str], int] | None = None
        self._payer_roster = payer_roster if payer_roster is not None else pd.DataFrame()
        self.scope_info = None
        if scope:
            self.scope_info = {"id": scope["id"], "label": scope["label"], "description": scope["description"], "enabled": scope["enabled"]}
        # The engine's data window (pool/members/thresholds) is NOT loaded at
        # startup — it is built for a scope when scoring is first triggered.
        # Nothing the UI lists depends on it, so it stays None until then.
        self.pool = pool.copy() if pool is not None else None
        if self.pool is not None:
            self.pool["entity"] = self.pool["entity"].astype(str).str.lower()
        self.members = members
        self.thresholds = thresholds or {}
        self.weights = dict(weights or {})
        self.distance_weight = float(distance_weight)

    @property
    def payer_roster(self) -> pd.DataFrame:
        """The payer's contracted set, read from the roster table on every use.

        The roster is durable data, so the table answers each request. Keeping a
        frame on the state instead let it fall behind a contract action until
        restart — the working-roster list showed 3 entities while the table held
        5. The frame passed at construction is only a fallback for a session with
        no database to read."""
        if self.db_path is None:
            return self._payer_roster
        return _load_payer_roster(self.db_path)

    def _ensure_member_census(self) -> dict[tuple[str, str], int]:
        """(state, county) -> member count over the full national census. One scan, cached."""
        if self._member_census is None:
            census: dict[tuple[str, str], int] = {}
            if self.db_path is not None:
                conn = sqlite3.connect(str(self.db_path))
                try:
                    for st, ct, n in conn.execute(
                            "SELECT lower(state), county, COUNT(*) FROM members GROUP BY 1,2"):
                        census[(str(st), str(ct).lower())] = int(n)
                finally:
                    conn.close()
            self._member_census = census
        return self._member_census

    def _network_coverage(self) -> dict:
        """Distinct counties / members served by the union of stored network geographies."""
        census = self._ensure_member_census()
        coverage: set[tuple[str, str]] = set()
        states: set[str] = set()
        n_nets = 0
        if self.db_path is not None:
            conn = sqlite3.connect(str(self.db_path))
            try:
                rows = conn.execute(
                    "SELECT id, name, state, counties, specialties, lobs, suite_weight, "
                    "weights, radius_mode, radius_mi, created_at, states "
                    "FROM networks WHERE session = 'default'").fetchall()
            finally:
                conn.close()
            for r in rows:
                n_nets += 1
                net = _parse_network_row(r)
                for st, counties in _net_geo(net).items():
                    states.add(st)
                    if counties:
                        coverage.update((st, c) for c in counties)
                    else:  # whole state: every county the census knows for it
                        coverage.update(k for k in census if k[0] == st)
        members = sum(census.get(k, 0) for k in coverage)
        sample = sorted({c for _, c in coverage})
        return {"networks": n_nets, "counties": len(coverage), "members": int(members),
                "states": sorted(states), "county_sample": sample[:6]}

    def _universe_rollup(self) -> dict:
        """Universe roll-up over the FULL national universe (un-scoped by design:
        geography scopes the engine/scoring, not what can be browsed/contracted).
        Members stay scoped — they belong to the scoring side. Computed once per DB."""
        if self._nat_rollup is None:
            if self.db_path is None:  # synthetic/no-db fallback
                self._nat_rollup = {
                    "entities": int(self.pool["entity"].nunique()),
                    "providers": int(len(self.pool)),
                    "specialties": sorted(str(s) for s in self.pool["specialty"].dropna().unique()),
                    "counties": sorted(str(c) for c in self.pool["county"].dropna().unique()),
                    "states": sorted({str(s) for s in self.pool["state"].dropna().unique()}),
                    "counties_by_state": {
                        str(st): sorted({str(c) for c in g["county"].dropna().unique()})
                        for st, g in self.pool.groupby("state")
                    },
                }
            else:
                conn = sqlite3.connect(str(self.db_path))
                try:
                    entities = conn.execute("SELECT COUNT(DISTINCT entity_id) FROM providers").fetchone()[0]
                    providers = conn.execute("SELECT COUNT(*) FROM providers").fetchone()[0]
                    specialties = [r[0] for r in conn.execute(
                        "SELECT DISTINCT specialty FROM providers ORDER BY 1")]
                    sc_rows = conn.execute(
                        "SELECT DISTINCT state, county FROM providers "
                        "WHERE county IS NOT NULL ORDER BY 1, 2").fetchall()
                finally:
                    conn.close()
                counties_by_state: dict = {}
                for st, co in sc_rows:
                    counties_by_state.setdefault(str(st), []).append(str(co))
                self._nat_rollup = {"entities": int(entities), "providers": int(providers),
                                    "specialties": specialties,
                                    "counties": [c for st in sorted(counties_by_state) for c in counties_by_state[st]],
                                    "states": sorted(counties_by_state),
                                    "counties_by_state": counties_by_state}
        return {**self._nat_rollup, "members": self._member_count()}

    UNIVERSE_SORTS = {
        "providers": "n DESC, e.name",
        "providers_asc": "n ASC, e.name",
        "name": "e.name",
    }

    def universe_query(self, q: str = "", specialty: str = "", county: str = "",
                       state: str = "", offset: int = 0, limit: int = 50,
                       sort: str = "providers") -> dict:
        """Server-side search/pagination over the full national universe.

        The universe is deliberately NOT geography-scoped: every entity in the
        database is searchable/contractable from any scope. Nothing here is
        filtered by what a geography happens to cover: a network's own membership
        view is where that distinction is made (/api/network_membership).
        Sorted by national provider count, descending.
        """
        offset = max(0, int(offset or 0))
        limit = max(1, min(int(limit or 50), 200))
        roster_lower = {str(n).lower() for n in self.payer_roster["name"]} \
            if len(self.payer_roster) else set()
        if self.db_path is None:  # synthetic/no-db fallback: query the scoped pool
            pool = self.pool
            names = pool["entity"].astype(str)
            mask = pd.Series(True, index=pool.index)
            if q:
                mask &= names.str.lower().str.contains(q.lower(), na=False)
            if specialty:
                mask &= names.isin(set(pool.loc[pool["specialty"] == specialty, "entity"]))
            if state:
                mask &= pool["state"].astype(str).str.lower() == state.strip().lower()
            if county:
                mask &= names.isin(set(pool.loc[pool["county"] == county, "entity"]))
            agg = pool[mask].groupby("entity").agg(
                providers=("id", "count"),
                specialties=("specialty", lambda s: sorted(set(s))),
                counties=("county", lambda s: sorted(set(s))),
                states=("state", lambda s: sorted(set(str(x) for x in s))),
            )
            reverse = sort != "providers_asc"
            key = (lambda e: str(e)) if sort == "name" else (lambda e: -int(agg.loc[e]["providers"])
                                                             if reverse else int(agg.loc[e]["providers"]))
            ordered = sorted(agg.index.tolist(), key=key)
            total = len(ordered)
            page = []
            for entity in ordered[offset:offset + limit]:
                r = agg.loc[entity]
                in_roster = str(entity).lower() in roster_lower
                page.append({"entity": entity, "providers": int(r["providers"]),
                             "specialties": list(r["specialties"]), "counties": list(r["counties"]),
                             "county_total": len(set(r["counties"])), "states": list(r["states"]),
                             "in_roster": in_roster, "lobs": []})
            return {"rows": page, "total": total, "offset": offset, "limit": limit,
                    "rollup": self._universe_rollup()}

        where = ["1=1"]
        params: list = []
        if q:
            where.append("lower(e.name) LIKE ?")
            params.append(f"%{q.lower()}%")
        if state:
            where.append("lower(p.state) = ?")
            params.append(state.strip().lower())
        if specialty:
            where.append("p.specialty = ?")
            params.append(specialty)
        if county:
            where.append("lower(p.county) = ?")
            params.append(county.strip().lower())
        w = " AND ".join(where)
        order = self.UNIVERSE_SORTS.get(str(sort), self.UNIVERSE_SORTS["providers"])
        # Provider-level conditions reused for the page detail query so that when the
        # user narrows by state/county/specialty, the displayed counts+counties are the
        # matching ones (not the entity's national footprint).
        pcond, pparams = ["1=1"], []
        if state:
            pcond.append("lower(state) = ?")
            pparams.append(state.strip().lower())
        if specialty:
            pcond.append("specialty = ?")
            pparams.append(specialty)
        if county:
            pcond.append("lower(county) = ?")
            pparams.append(county.strip().lower())
        pw = " AND ".join(pcond)

        conn = sqlite3.connect(str(self.db_path))
        try:
            total = conn.execute(
                f"SELECT COUNT(DISTINCT e.id) FROM entities e "
                f"JOIN providers p ON p.entity_id = e.id WHERE {w}", params).fetchone()[0]
            head = conn.execute(
                f"SELECT e.id, e.name, e.lobs, COUNT(*) AS n FROM entities e "
                f"JOIN providers p ON p.entity_id = e.id WHERE {w} "
                f"GROUP BY e.id, e.name, e.lobs ORDER BY {order} LIMIT ? OFFSET ?",
                (*params, limit, offset)).fetchall()
            details: dict = {}
            if head:
                marks = ",".join("?" * len(head))
                for eid, sp, co, st in conn.execute(
                        f"SELECT entity_id, specialty, county, state FROM providers "
                        f"WHERE entity_id IN ({marks}) AND {pw}",
                        [r[0] for r in head] + pparams):
                    d = details.setdefault(eid, {"sp": set(), "co": set(), "st": set()})
                    d["sp"].add(str(sp))
                    if co:
                        d["co"].add(str(co))
                    if st:
                        d["st"].add(str(st))
        finally:
            conn.close()

        page = []
        for eid, name, lobs_json, n in head:
            try:
                entity_lobs = json.loads(lobs_json or "[]")
            except json.JSONDecodeError:
                entity_lobs = []
            d = details.get(eid, {"sp": set(), "co": set(), "st": set()})
            all_counties = sorted(d["co"])
            name_l = str(name).lower()
            in_roster = name_l in roster_lower
            page.append({
                "entity": str(name),
                "providers": int(n),
                "specialties": sorted(d["sp"]),
                "counties": all_counties[:10],
                "county_total": len(all_counties),
                "states": sorted(d["st"]),
                "in_roster": in_roster,
                "lobs": [str(x) for x in (entity_lobs or [])],
            })
        return {"rows": page, "total": total, "offset": offset, "limit": limit,
                "rollup": self._universe_rollup()}

    def _scope_where(self):
        """(where, params) for the current scope's geography, over a `state`/
        `county` column pair. The SQL listing fallbacks use it so the candidate
        list never offers entities the engine could not score."""
        return _scope_where(self.scope)

    def _provider_count(self) -> int:
        """Providers in the scoring window, or in the scope's geography if no
        window is built yet (never the whole database: this number is labelled
        'within scope' in the UI)."""
        if self.pool is not None:
            return int(len(self.pool))
        if self.db_path is None:
            return 0
        if self.scope and self.scope.get("empty"):
            return 0
        where, params = self._scope_where()
        conn = sqlite3.connect(str(self.db_path))
        try:
            return int(conn.execute(f"SELECT COUNT(*) FROM providers {where}", params).fetchone()[0])
        finally:
            conn.close()

    def _member_count(self) -> int:
        if self.members is not None:
            return int(len(self.members))
        if self.db_path is None:
            return 0
        if self.scope and self.scope.get("empty"):
            return 0
        where, params = self._scope_where()
        conn = sqlite3.connect(str(self.db_path))
        try:
            return int(conn.execute(f"SELECT COUNT(*) FROM members {where}", params).fetchone()[0])
        finally:
            conn.close()

    def state_json(self, log=""):
        payer_roster = []
        _lob_counts: dict[str, int] = {}
        roster_ids = [int(float(r["entity_id"])) for _, r in self.payer_roster.iterrows()
                      if r.get("entity_id") is not None]
        net_counts = _roster_network_counts(self.db_path, roster_ids)
        for _, r in self.payer_roster.iterrows():
            try:
                rec = net_counts.get(int(float(r["entity_id"])), {})
            except (TypeError, ValueError, KeyError):
                rec = {}
            here = rec.get("in_networks", [])
            payer_roster.append({
                "networks_here": here,
                "scope_networks": rec.get("scope_networks", []),
                # union across the networks this entity belongs to: a record or a
                # member shared by two networks is counted once, never summed.
                "servicing_providers": rec.get("servicing_providers", 0),
                "members_served": rec.get("members_served", 0),
                "members_total": rec.get("members_total", 0),
                "union_exact": rec.get("union_exact", True),
                "entity": r["name"],
                "lobs": list(r["lobs"]),
                "providers": int(r["providers"]),
                "specialties": list(r["specialties"]),
                "counties": list(r["counties"]),
                "state": r["state"],
            })
            for lob in (r["lobs"] or ["(no LOB tag)"]):
                _lob_counts[lob] = _lob_counts.get(lob, 0) + 1
            # How much of this entity is visible in the current (scope/selection) view?
        payer_rollup = {
            "entities": len(payer_roster),
            "providers": sum(r["providers"] for r in payer_roster),
            "lob_counts": dict(sorted(_lob_counts.items())),
            "networks": self._network_coverage(),
        }
        universe_rollup = self._universe_rollup()
        return {
            "scope": getattr(self, "scope_info", None),
            "payer_roster": payer_roster,
            "payer_rollup": payer_rollup,
            "universe_rollup": universe_rollup,
            "distance_weight": self.distance_weight,
            "weights": dict(self.weights),
            "county_type_radii": COUNTY_TYPE_RADII,
            "providers": self._provider_count(),
            "members": self._member_count(),
            "log": log,
        }


def _scope_signature(scope: dict | None) -> tuple:
    """(states, counties) as stored: two scopes mean the same data load iff
    these match. `None` counties means every county in those states."""
    if not scope:
        return ((), ())
    counties = scope.get("counties")
    return (tuple(sorted(scope.get("states") or [])),
            None if not counties else tuple(sorted(counties)))


class OptimizerHandler(BaseHTTPRequestHandler):
    server_version = "RosterOptimizer/1.0"
    protocol_version = "HTTP/1.1"

    def log_message(self, format, *args):  # noqa: A002
        return  # keep console clean

    # ---- plumbing ----

    @property
    def app_state(self) -> _State:
        return self.server.app_state  # type: ignore[attr-defined]

    @property
    def lock(self) -> threading.Lock:
        return self.server.app_lock  # type: ignore[attr-defined]

    def _send_json(self, status: int, payload: dict):
        body = json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _send_html(self, status: int, html: str):
        body = html.encode()
        self.send_response(status)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _read_body(self) -> dict:
        length = int(self.headers.get("Content-Length", "0") or 0)
        if length <= 0:
            return {}
        raw = self.rfile.read(length)
        try:
            return json.loads(raw)
        except json.JSONDecodeError:
            return {}

    def _rescope_to_networks(self, reason: str) -> str:
        """Re-derive the scope from the networks table and swap in a new state.

        The app takes no geography at startup, so saving or deleting a network
        is the event that gives the running process a scoring universe — without
        it, a clean slate would stay empty until the next restart. Nothing is
        loaded here: the scope labels the listings, and each network scores
        against its own data load. Returns a log line, or "" when the scope did
        not change.
        """
        db_path = self.server.app_db_path  # type: ignore[attr-defined]
        with contextlib.closing(sqlite3.connect(str(db_path))) as con:
            con.row_factory = sqlite3.Row
            new_scope = derive_scope_from_networks(con) or empty_scope()
        old = self.app_state
        if _scope_signature(old.scope) == _scope_signature(new_scope):
            return ""
        # No data load here: the new scope only relabels what the listings count.
        self.server.app_state = _State(  # type: ignore[attr-defined]
            None, None, {},
            weights=old.weights,
            distance_weight=old.distance_weight,
            scope=new_scope,
            payer_roster=_load_payer_roster(db_path),
            db_path=db_path,
)
        return f"{reason}: {new_scope['label']}"

    def do_GET(self):
        path = urlparse(self.path).path.rstrip("/")
        if path == "" or path == "/":
            self._send_html(200, HTML)
            return
        if path == "/docs":
            # The standalone explainer was retired 2026-12-01: Documentation now
            # lives in the app (Hardware Stack / Data Layer sub-tabs).
            self.send_response(302)
            self.send_header("Location", "/#docs")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        if path == "/assets/geo-figure.json":
            data = geo_figure_bytes()
            if data is None:
                self._send_json(404, {"error": "docs asset not installed",
                                      "path": "docs/assets/geo_figure.json"})
                return
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(data)
            return
        if path == "/assets/architecture":
            data = architecture_html_bytes()
            if data is None:
                self._send_json(404, {"error": "docs asset not installed",
                                      "path": "docs/assets/architecture_diagram.html"})
                return
            self._send_html(200, data.decode("utf-8"))
            return
        if path == "/api/state":
            with self.lock:
                self._send_json(200, self.app_state.state_json())
            return
        if path == "/api/universe":
            qs = parse_qs(urlparse(self.path).query)
            with self.lock:
                self._send_json(200, self.app_state.universe_query(
                    q=(qs.get("q") or [""])[0],
                    specialty=(qs.get("specialty") or [""])[0],
                    county=(qs.get("county") or [""])[0],
                    state=(qs.get("state") or [""])[0],
                    offset=int((qs.get("offset") or ["0"])[0] or 0),
                    limit=int((qs.get("limit") or ["50"])[0] or 50),
                    sort=(qs.get("sort") or ["providers"])[0],
                ))
            return
        if path == "/api/networks":
            with self.lock:
                self._send_json(200, _networks_list(
                    self.server.app_db_path, self.app_state.payer_roster))  # type: ignore[attr-defined]
            return
        if path == "/api/network_detail":
            qs = parse_qs(urlparse(self.path).query)
            try:
                nid = int((qs.get("id") or ["0"])[0])
            except ValueError:
                self._send_json(400, {"error": "bad id"})
                return
            with self.lock:
                try:
                    self._send_json(200, _network_detail(
                        self.server.app_db_path, nid, self.app_state.payer_roster))  # type: ignore[attr-defined]
                except Exception as e:  # surface it as JSON instead of killing the request
                    self._send_json(500, {"error": f"network_detail failed: {e}"})
            return
        self._send_json(404, {"error": "not found", "path": path})

    def do_POST(self):
        path = urlparse(self.path).path.rstrip("/")
        body = self._read_body()
        entity = body.get("entity")

        with self.lock:
            state = self.app_state

            # POST surface = the data layer. Every handler below writes SQLite and
            # returns; none of them touches an in-process engine.
            if path == "/api/network_membership":
                nid, ent = body.get("id"), body.get("entity")
                if not nid or not ent:
                    self._send_json(400, {"error": "missing id or entity"})
                    return
                add = bool(body.get("add"))
                db_path = self.server.app_db_path  # type: ignore[attr-defined]
                try:
                    ok, msg = _network_membership_edit(db_path, int(nid), str(ent), add=add)
                except Exception as e:
                    self._send_json(500, {"error": f"membership edit failed: {e}"})
                    return
                self._send_json(200 if ok else 404,
                                {"ok": ok, "message": msg,
                                 "detail": _network_detail_safe(db_path, int(nid), state.payer_roster)})
                return
            if path == "/api/network_rescore":
                nid = body.get("id")
                if not nid:
                    self._send_json(400, {"error": "missing id"})
                    return
                db_path = self.server.app_db_path  # type: ignore[attr-defined]
                result = _score_network(db_path, int(nid))
                self._send_json(200 if "error" not in result else 500,
                                {"result": result,
                                 "detail": _network_detail_safe(db_path, int(nid), state.payer_roster)})
                return
            if path == "/api/add_roster":
                entity = body.get("entity")
                if not entity:
                    self._send_json(400, {"error": "missing entity"})
                    return
                # Contracting is a database write and nothing else: `payer_roster`
                # re-reads the roster table, so the contract is visible on the next
                # request with no in-process copy to keep in step.
                code, msg = _contract_entity(self.server.app_db_path,  # type: ignore[attr-defined]
                                             str(entity))
                if code != 200:
                    self._send_json(code, {"error": msg})
                    return
                self._send_json(200, state.state_json(log=msg))
                return
            if path == "/api/remove_roster":
                entity = body.get("entity")
                if not entity:
                    self._send_json(400, {"error": "missing entity"})
                    return
                db_path = self.server.app_db_path  # type: ignore[attr-defined]
                try:
                    conn = sqlite3.connect(str(db_path))
                    try:
                        row = conn.execute(
                            "SELECT id FROM entities WHERE lower(name) = lower(?)",
                            (entity,),
                        ).fetchone()
                        if not row:
                            self._send_json(404, {"error": f"unknown entity '{entity}'"})
                            return
                        entity_id = row[0]
                        deleted = conn.execute(
                            "DELETE FROM roster WHERE entity_id = ? AND session = 'default'",
                            (entity_id,),
                        ).rowcount
                        conn.commit()
                    finally:
                        conn.close()
                except Exception as e:
                    self._send_json(500, {"error": f"could not update the roster: {e}"})
                    return
                # Un-contracting is the same: one DELETE, and the table answers.
                log = (f"Removed '{entity}' from roster" if deleted
                       else f"'{entity}' was not on the roster")
                self._send_json(200, state.state_json(log=log))
                return
            if path == "/api/save_network":
                db_path = self.server.app_db_path  # type: ignore[attr-defined]
                nid, err = _save_network(db_path, body)
                if err:
                    self._send_json(400, {"error": err})
                    return
                # A saved network is what defines the app's scope, so the load
                # follows the save rather than waiting for a restart.
                changed = self._rescope_to_networks("Scope now")
                state = self.app_state
                payload = _networks_list(db_path, state.payer_roster)
                payload["scope"] = state.scope_info
                payload["log"] = (f"Saved network '{str(body.get('name')).strip()}'"
                                  + (f" · {changed}" if changed else ""))
                self._send_json(200, payload)
                return
            if path == "/api/delete_network":
                db_path = self.server.app_db_path  # type: ignore[attr-defined]
                net_id = body.get("id")
                if not net_id:
                    self._send_json(400, {"error": "missing id"})
                    return
                conn = sqlite3.connect(str(db_path))
                try:
                    conn.execute("DELETE FROM networks WHERE id = ? AND session = 'default'",
                                 (int(net_id),))
                    # membership, the stored score and the per-entity service rows all
                    # describe this network: leave them behind and they accumulate
                    # against an id that no longer exists (nothing ever reads them).
                    for tbl in ("network_entities", "network_scores",
                                "network_entity_service"):
                        conn.execute(f"DELETE FROM {tbl} WHERE network_id = ?", (int(net_id),))
                    conn.commit()
                finally:
                    conn.close()
                _service_state.pop(int(net_id), None)   # its service rows are gone too
                changed = self._rescope_to_networks("Scope now")
                state = self.app_state
                payload = _networks_list(db_path, state.payer_roster)
                payload["scope"] = state.scope_info
                payload["log"] = ("Network deleted"
                                  + (f" · {changed}" if changed else ""))
                self._send_json(200, payload)
                return
            if path == "/api/set_lobs":
                code, msg = _set_entity_lobs(self.server.app_db_path,  # type: ignore[attr-defined]
                                             body.get("entity"), body.get("lobs"))
                if code != 200:
                    self._send_json(code, {"error": msg})
                    return
                self._send_json(200, state.state_json(log=msg))
                return
        self._send_json(404, {"error": "not found", "path": path})


def run_web_app(
    pool: pd.DataFrame,
    members: pd.DataFrame,
    thresholds: dict,
    weights: dict[str, float] | None = None,
    host: str = "127.0.0.1",
    port: int = 8765,
    distance_weight: float = 0.0,
    db_path=None,
    scope=None,
    payer_roster=None,
):
    state = _State(pool, members, thresholds, weights, distance_weight=distance_weight,
                   scope=scope, payer_roster=payer_roster, db_path=db_path)
    if db_path is not None:
        # Additive migration: guarantees v4 tables (networks) exist on older DBs.
        conn = sqlite3.connect(str(db_path))
        try:
            create_schema(conn)
            conn.execute("INSERT OR REPLACE INTO build_info (key, value) VALUES ('schema_version', ?)",
                         (str(SCHEMA_VERSION),))
            conn.commit()
        finally:
            conn.close()
    server = ThreadingHTTPServer((host, port), OptimizerHandler)
    server.app_state = state  # type: ignore[attr-defined]
    server.app_db_path = db_path  # type: ignore[attr-defined]
    server.app_scope = scope  # type: ignore[attr-defined]
    server.app_lock = threading.Lock()  # type: ignore[attr-defined]
    print(f"Roster Optimizer UI → http://{host}:{port}/")
    if scope:
        print(f"  Geography: {scope['label']} ({scope['description']})")
    if pool is None:
        print("  Nothing loaded at startup — every listing is a SQLite read served on "
              "demand; a network scores against its own data load when you ask for it")
    else:
        print(f"  {len(pool)} providers · {pool['entity'].nunique()} entities · "
              f"{len(members)} members")
    if len(state.payer_roster) > 0:
        print(f"  Payer roster: {len(state.payer_roster)} entities · "
              f"{state.payer_roster['providers'].sum()} providers · "
              f"LOBs: {sorted({lob for lobs in state.payer_roster['lobs'] for lob in lobs})}")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nShutting down…")
    finally:
        server.server_close()


def serve_from_files(pool: pd.DataFrame, members: pd.DataFrame, thresholds: dict, weights: dict[str, float] | None = None, host: str = "127.0.0.1", port: int = 8765):
    """Load data and serve the web app (entry point used by main.py --web)."""
    run_web_app(pool, members, thresholds, weights, host, port)
