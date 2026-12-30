"""Local single-page web UI for the roster optimizer.

Stdlib http.server + vanilla JS. Requests are serialized through one lock;
the one exception is a suite optimization run, which moves to a worker thread
and publishes its plan live (the UI polls a progress endpoint) while an engine
gate keeps the run the only mutator of the cached engines.

State sources: the database. Every listing, contract and LOB edit is a SQLite
read or write answered at request time. A network score builds its
NativeEngine from the network's own rows and stores the result
(`_score_network`); repeated rescores reuse a small fingerprint-keyed engine
cache — derived state, invalidated by any database write. Nothing else is
held in memory: no working roster, no candidate list, no scoring window
sitting between the app and the tables. The suite-run progress registry (the
live moves of the in-flight run) is the one ephemeral exception — derived
state, never a copy of any table, never written back. Finished optimization
plans are the exception to "never written back": they are recorded durably
in the `proposals` table so a reload or restart re-attaches to them.
"""

from __future__ import annotations

import contextlib
import gzip
import hashlib
import json
import os
import pickle
import re
import shutil
import sqlite3
import threading
import time
from collections import OrderedDict
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import pandas as pd

from .config import OptimizerConfig
from .database import _scope_where, load_members, load_pool, load_thresholds
from .database import load_payer_roster as _load_payer_roster
from .fast_engine import NativeEngine
from .schema import SCHEMA_VERSION, create_schema
from .scope import derive_scope_from_networks, empty_scope, network_scope_spec, scope_hash
from .search import RosterOptimizer
from .suite import CostModel, collective_objective
from .suite_optimizer import SuiteNetwork, optimize_suite

# Docs content assets are fixed-name files in the repo, read once and served
# from memory. Their names are never taken from the request, so a route cannot
# be pointed at anything else.
DOCS_ASSETS = Path(__file__).resolve().parents[2] / "docs" / "assets"

# The architecture diagram is served at /assets/architecture.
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


# The engine learning tour is served at /assets/engine-tour. Same fixed-name,
# read-once contract as the architecture diagram; it lives beside the learning
# plan in docs/learning/ rather than in docs/assets/.
LEARNING_DOCS = Path(__file__).resolve().parents[2] / "docs" / "learning"
_engine_tour_html: bytes | None = None
_engine_tour_html_read = False


def engine_tour_html_bytes() -> bytes | None:
    """docs/learning/engine_tour.html, or None when the file is not installed."""
    global _engine_tour_html, _engine_tour_html_read
    if not _engine_tour_html_read:
        _engine_tour_html_read = True
        try:
            _engine_tour_html = (LEARNING_DOCS / "engine_tour.html").read_bytes()
        except OSError:
            _engine_tour_html = None
    return _engine_tour_html


# The parallel-sections guide is served at /assets/parallel-sections. Same
# fixed-name, read-once contract; it lives beside the tour in docs/learning/.
_parallel_sections_html: bytes | None = None
_parallel_sections_html_read = False


def parallel_sections_html_bytes() -> bytes | None:
    """docs/learning/parallel_sections.html, or None when the file is not installed."""
    global _parallel_sections_html, _parallel_sections_html_read
    if not _parallel_sections_html_read:
        _parallel_sections_html_read = True
        try:
            _parallel_sections_html = (LEARNING_DOCS / "parallel_sections.html").read_bytes()
        except OSError:
            _parallel_sections_html = None
    return _parallel_sections_html


# The search-strategy explainer is served at /assets/search-strategy. Same
# fixed-name, read-once contract; it lives beside the tour in docs/learning/.
_search_strategy_html: bytes | None = None
_search_strategy_html_read = False


def search_strategy_html_bytes() -> bytes | None:
    """docs/learning/search_strategy.html, or None when the file is not installed."""
    global _search_strategy_html, _search_strategy_html_read
    if not _search_strategy_html_read:
        _search_strategy_html_read = True
        try:
            _search_strategy_html = (LEARNING_DOCS / "search_strategy.html").read_bytes()
        except OSError:
            _search_strategy_html = None
    return _search_strategy_html


# The demo agenda is served at /assets/demo-agenda as Markdown. Same
# fixed-name, read-once contract; the tab renders it in place so the .md
# stays the single source of truth.
_demo_agenda_md: bytes | None = None
_demo_agenda_md_read = False


def demo_agenda_md_bytes() -> bytes | None:
    """docs/presentation_agenda_2027-01-06.md, or None when not installed."""
    global _demo_agenda_md, _demo_agenda_md_read
    if not _demo_agenda_md_read:
        _demo_agenda_md_read = True
        try:
            _demo_agenda_md = (Path(__file__).resolve().parents[2]
                               / "docs" / "presentation_agenda_2027-01-06.md").read_bytes()
        except OSError:
            _demo_agenda_md = None
    return _demo_agenda_md


# The opener figure is served at /assets/agenda-opener. Same fixed-name,
# read-once contract as the demo agenda Markdown it illustrates.
_agenda_opener_svg: bytes | None = None
_agenda_opener_svg_read = False


def agenda_opener_svg_bytes() -> bytes | None:
    """docs/assets/agenda_opener.svg, or None when not installed."""
    global _agenda_opener_svg, _agenda_opener_svg_read
    if not _agenda_opener_svg_read:
        _agenda_opener_svg_read = True
        try:
            _agenda_opener_svg = (Path(__file__).resolve().parents[2]
                                  / "docs" / "assets" / "agenda_opener.svg").read_bytes()
        except OSError:
            _agenda_opener_svg = None
    return _agenda_opener_svg


def _scope_selector(sel: str, scope: str) -> str:
    """Prefix one CSS selector with the learn-page wrapper class."""
    s = sel.strip()
    if s in ("body", "html", ":root"):
        return scope
    if s == "*":
        return f"{scope} *"
    m = re.match(r"^(?:body|html)(?=[\s.#:>\[+~]|$)(.*)$", s)
    if m:
        return scope + m.group(1)
    return f"{scope} {s}"


def _scope_css(css: str, scope: str) -> str:
    """Rewrite a standalone page's stylesheet so it only styles its wrapper.

    The three learning pages were standalone documents (own <style>, own
    body). Rendered inline in the Documentation body they must not leak
    `body` / `:root` rules into the app, so every selector is prefixed with
    the wrapper class. @media/@supports recurse; @keyframes and friends pass
    through verbatim. A light-palette reset pins the app-named theme vars
    (--foreground, --accent, …) the tour uses with fallbacks, so they do not
    resolve to the dark-canvas values defined on the app's :root.
    """
    css = re.sub(r"/\*.*?\*/", "", css, flags=re.S)
    out = [
        f"{scope} {{ --foreground: #31423f; --muted-foreground: #5c6b6a; "
        f"--accent: #0e7a6f; --border: #c3d2ce; --card: #ffffff; }}"
    ]
    i, n = 0, len(css)
    while i < n:
        j = css.find("{", i)
        if j < 0:
            break
        prelude = css[i:j].strip()
        depth, k = 0, j
        while k < n:
            if css[k] == "{":
                depth += 1
            elif css[k] == "}":
                depth -= 1
                if depth == 0:
                    break
            k += 1
        inner = css[j + 1:k]
        if prelude.startswith(("@media", "@supports")):
            out.append(f"{prelude} {{ {_scope_css(inner, scope)} }}")
        elif prelude.startswith("@"):
            out.append(f"{prelude} {{ {inner.strip()} }}")
        elif prelude:
            sels = ", ".join(_scope_selector(s, scope) for s in prelude.split(",") if s.strip())
            out.append(f"{sels} {{ {inner.strip()} }}")
        i = k + 1
    return "\n".join(out)


# The three learning pages render inline in the Documentation body (not as
# iframes): the server extracts each page's <style>, body markup and
# <script>s once, scopes the CSS under a .learn-<slug> wrapper, and the
# client mounts the fragment in place. The docs/learning/*.html files stay
# the single source of truth.
_LEARN_SOURCES = {
    "tour": engine_tour_html_bytes,
    "search": search_strategy_html_bytes,
    "parallel": parallel_sections_html_bytes,
}
_LEARN_FRAGMENTS: dict[str, dict] = {}


def _learning_fragment(slug: str) -> dict | None:
    """{css, html, scripts} for a learning page, CSS scoped to .learn-<slug>."""
    if slug in _LEARN_FRAGMENTS:
        return _LEARN_FRAGMENTS[slug]
    loader = _LEARN_SOURCES.get(slug)
    if loader is None:
        return None
    raw = loader()
    if raw is None:
        return None
    text = raw.decode("utf-8", errors="replace")
    m = re.search(r"<style[^>]*>(.*?)</style>", text, re.S | re.I)
    css = _scope_css(m.group(1), f".learn-{slug}") if m else ""
    bm = re.search(r"<body[^>]*>(.*)</body>", text, re.S | re.I)
    body = bm.group(1) if bm else ""
    scripts = re.findall(r"<script[^>]*>(.*?)</script>", body, re.S | re.I)
    html = re.sub(r"<script[^>]*>.*?</script>", "", body, flags=re.S | re.I).strip()
    frag = {"css": css, "html": html, "scripts": scripts}
    _LEARN_FRAGMENTS[slug] = frag
    return frag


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
        # state/county are stored lowercase (both builders write them so) and
        # `geo` keys are lowercased by _net_geo, so plain equality hits
        # idx_providers_state_county. lower() on the column defeated the index
        # and full-scanned providers (~176 ms vs ~1 ms per network query).
        sub = ["p.state = ?"]
        pp: list = [st]
        if counties:
            sub.append(f"p.county IN ({','.join('?' * len(counties))})")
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


def _net_rec(out: dict[int, dict], eid: int) -> dict:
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
        # One network (or none) means nothing to dedupe across: the stored
        # per-network count IS the distinct-member count, id sets or not.
        rec["union_exact"] = exact or len(ins) <= 1
        if exact:
            prows: set = set()
            mrows: set = set()
            for i in ins:
                prows.update(i["provider_ids"])
                mrows.update(i["member_ids"])
            rec["servicing_providers"], rec["members_served"] = len(prows), len(mrows)
        else:
            # Id sets unavailable (legacy row, or the id cap): summed overlapping
            # member sets are not a count of anything real, so report the lower
            # bound — the biggest single-network set — and let the UI show "≥".
            # Provider records belong to exactly one entity, so that sum stays exact.
            rec["servicing_providers"] = sum(i["servicing"] or 0 for i in ins)
            rec["members_served"] = max((i["served"] or 0) for i in ins)
        rec["members_total"] = max((i["members_total"] or 0) for i in ins) if ins else 0
    return out


def _network_service_aggregates(db_path, network_ids: list[int]) -> dict[int, dict]:
    """Per-network service facts across ALL of a network's entities — the numbers
    behind the Roster page's "Servicing by network" rail.

    Members are a UNION of the stored member-id sets across the network's
    entities: a member within reach of two entities' providers is one member,
    not two — summing per-entity counts can exceed the network's member base
    ("57,367 of 41,059"). Provider records belong to exactly one entity, so the
    servicing sum IS the union. When a row's id set was not stored (legacy row,
    or the id cap), the exact union is not computable: `served` falls back to a
    true lower bound and `served_exact` is False, so the UI says so instead of
    dressing a sum up as a count.
    """
    out: dict[int, dict] = {}
    if db_path is None or not network_ids:
        return out
    conn = sqlite3.connect(str(db_path))
    try:
        marks = ",".join("?" * len(network_ids))
        rows = conn.execute(
            "SELECT network_id, servicing_providers, members_served, members_total, detail "
            f"FROM network_entity_service WHERE network_id IN ({marks}) "
            "ORDER BY network_id", list(network_ids)).fetchall()
    except sqlite3.OperationalError:
        return out  # pre-v8 database: no service table yet
    finally:
        conn.close()
    per: dict[int, list] = {}
    for r in rows:
        per.setdefault(int(r[0]), []).append(r)
    for nid, items in per.items():
        union: set = set()
        complete = True
        for r in items:
            try:
                ids = json.loads(r[4] or "{}").get("member_ids")
            except ValueError:
                ids = None
            if ids is None:
                complete = False
                continue
            union.update(ids)
        lower = max([len(union)] + [int(r[2] or 0) for r in items])
        out[nid] = {
            "entities": len(items),
            "servicing": sum(int(r[1] or 0) for r in items),
            "served": len(union) if complete else lower,
            "served_exact": complete,
            "members_total": max(int(r[3] or 0) for r in items),
        }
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
        return bool(abs(a["access_weight"] - b["access_weight"]) <= 1e-9)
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
        # One batched lookup for every candidate (was one SELECT per candidate).
        cand_names: dict[int, tuple] = {}
        if cand_ids:
            marks = ",".join("?" * len(cand_ids))
            for eid, name, lobs_json in conn.execute(
                    f"SELECT id, name, lobs FROM entities WHERE id IN ({marks})", cand_ids):
                cand_names[int(eid)] = (name, lobs_json)
        candidates = []
        for eid in cand_ids:
            nm = cand_names.get(eid)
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
# count is the one that discriminates. Id sets are stored too, so every union
# is computed, never summed — an entity across its networks, and a network
# across its entities. Pair budget keeps a rescore bounded; over budget the run
# is flagged truncated in `detail` rather than reporting a partial number as
# final. The id cap works differently: counts stay final, the sets are dropped
# and flagged ids_capped, so a union over capped rows degrades to a lower
# bound instead of dressing a sum up as a count.
# ---------------------------------------------------------------------------

_SERVICE_PAIR_BUDGET = 250_000_000
# The id sets are the raw material for every union the app reports: an entity
# across its networks, and a network across its entities (the Roster page's
# "Servicing by network" rail). Drop a set and the exact union stops being
# computable — all that is left is the sum of overlapping sets, the number that
# reads "57,367 of 41,059 members". 1,000,000 ids ≈ 8 MB of JSON worst case per
# row, and it covers any single-state network's entities (TX statewide serves
# 339,939 members; the national members table is 2.17M rows). Over the cap the
# sets are dropped and the row is flagged ids_capped: counts stay final, the
# union falls back to a lower bound.
_SERVICE_ID_CAP = 1_000_000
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
    mst = members["state"].astype(str).str.lower().to_numpy()
    mlat = members["lat"].astype(float).to_numpy()
    mlon = members["lon"].astype(float).to_numpy()
    mid = members["id"].to_numpy()
    # Key by (state, county): county names repeat across states, and a
    # county-only key would serve one state's members for another's cells.
    by_county = {(st, co): np.flatnonzero((mst == st) & (mcty == co))
                 for st, co in set(zip(mst, mcty))}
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
            msel = by_county.get((st, co))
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
            cells[f"{st}|{co}|{sp}"] = [int(cov.sum()), int(len(msel))]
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
                msel = by_county.get((st, co))
                if msel is not None and len(msel):
                    cells[f"{st}|{co}|{sp}"] = [0, int(len(msel))]
        pids_capped = len(pids) > cap
        served_capped = len(served) > cap
        rows.append((int(eid), scope_rows, serviced, len(served), len(members), json.dumps({
            "cells": cells,
            "provider_ids": None if pids_capped else sorted(pids),
            "member_ids": None if served_capped else sorted(served),
            "truncated": truncated,
            "ids_capped": pids_capped or served_capped,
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
    db_path, fingerprint, states, pairs, whole_states, specs, radius_key, typed_hash = cache_key
    parts = [str(db_path), repr(fingerprint), ",".join(sorted(states)),
             ",".join(f"{s}:{c}" for s, c in sorted(pairs)),
             ",".join(sorted(whole_states)), ",".join(sorted(specs)),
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
        with contextlib.suppress(OSError):
            tmp.unlink(missing_ok=True)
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
    """Write meta.pkl + engine.bin atomically, replacing any stale bundle.
    The bundle is derived state: a failed write never breaks scoring and
    never leaves a half bundle — everything lands in a temp dir that is
    renamed into place only when complete, and removed on any failure.
    An existing directory is removed first: the caller saves only after a
    miss, a corrupt load or a cache-version mismatch, and keeping the old
    directory would strand an unloadable bundle forever."""
    tmp = bundle.with_name(bundle.name + f".tmp{os.getpid()}")
    try:
        bundle.parent.mkdir(parents=True, exist_ok=True)
        tmp.mkdir(parents=True, exist_ok=True)
        engine.save(tmp / "engine.bin")
        with open(tmp / "meta.pkl", "wb") as f:
            pickle.dump({"members": members,
                         "thresholds": thresholds,
                         "metrics": engine._requested_metrics,
                         "radius_text": radius_text}, f)
        shutil.rmtree(bundle, ignore_errors=True)
        os.replace(tmp, bundle)
    except Exception:
        pass
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def _acquire_network_engine(db_path, network_id: int, *, force_fresh: bool = False):
    """Load or build the engine for one network, synced to its saved membership.

    Shared by the scoring pass (_score_network) and the network optimizer
    (_optimize_network): one acquisition path, one warm-engine cache, one disk
    bundle key. The engine comes back holding exactly the saved membership
    (minus members the scoped pool cannot hold) with the network's objective
    set. A caller that mutates it — the optimizer — must restore that
    membership before returning: a plan is a proposal, never a side effect on
    the cached engine.

    With ``force_fresh`` the warm cache is neither read nor written: the
    engine comes from the disk bundle (or a fresh build) as a private
    instance. The suite uses this when two networks share a cache key, so
    each gets its own roster state instead of overwriting the other.

    Returns (ctx, None) on success or (None, error_message) on failure.
    """
    # While a suite optimization run is active, this acquisition path is gated
    # to the run's own worker thread: the suite holds every network's engine
    # for the duration of the run, so no other score or membership search may
    # touch the shared engines. Everyone else gets a clear error and can retry
    # when the run finishes. (Before the suite run moved to a worker thread,
    # the request lock guaranteed this by blocking the whole app.) See the
    # O3 live-progress registry below.
    if _suite_run_active() and not _suite_worker_thread():
        return None, "a suite optimization is running — wait for it to finish, then retry"
    conn = sqlite3.connect(str(db_path))
    try:
        net = _load_network(conn, network_id)
    finally:
        conn.close()
    if not net:
        return None, f"no network {network_id}"
    geo = _net_geo(net)
    # Pair-preserving scope: flattening states and counties separately and
    # re-joining with AND loads phantom (state, county) members/cells for
    # multi-state networks (e.g. mi/marion next to in/wayne).
    scope: dict = {"states": {str(s).lower() for s in geo},
                   "pairs": {(str(s).lower(), str(c).lower())
                             for s, cs in geo.items() for c in cs},
                   "whole_states": {str(s).lower() for s, cs in geo.items() if not cs}}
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
                 frozenset(scope["states"]), frozenset(scope["pairs"]),
                 frozenset(scope["whole_states"]),
                 tuple(sorted(specs)), radius_key, typed_hash)

    warm: dict | None = None
    if fingerprint is not None and not force_fresh:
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
                return None, f"engine build failed: {e}"
            _save_disk_bundle(bundle, engine, members, thresholds, radius_text)
        engine.set_objective(weights, access_weight)
        added = sum(1 for nm in names if engine.add(nm))
        roster = {nm for nm in names if engine.is_in_roster(nm)}
        if fingerprint is not None and not force_fresh:
            with _engine_cache_lock:
                _engine_cache[cache_key] = (engine, roster, pool, members,
                                            thresholds, radius_text)
                while len(_engine_cache) > _ENGINE_CACHE_MAX:
                    _engine_cache.popitem(last=False)
        adequacy = round(float(engine.score()), 2)
        access = round(float(engine.distance_score()), 2)
        weighted = round(float(engine.weighted_score()), 2)

    ctx = {
        "engine": engine, "pool": pool, "members": members,
        "thresholds": thresholds, "radius_text": radius_text,
        "names": names, "mine": mine, "added": added,
        "weights": weights, "access_weight": access_weight, "radius": radius,
        "specs": specs, "cache_key": cache_key, "fingerprint": fingerprint,
        "warm": warm is not None, "net": net,
        "adequacy": adequacy, "access": access, "weighted": weighted,
    }
    return ctx, None


def _score_network(db_path, network_id: int) -> dict:
    """Score one network on its own entity set and STORE the result.

    One radius rule is applied (never two), cells are restricted to the network's
    specialty scope, and members/cells are scoped by geography while the provider
    pool is scoped by state + specialty only — provider county is never a filter.

    The build comes from _acquire_network_engine: the warm-engine cache when the
    database file (birthtime), county types, scope, specialty filter and radius
    rule all match, else the S6 disk bundle, else a fresh build. Membership
    deltas since the previous score are applied to the cached engine in place.
    """
    t0 = time.time()
    ctx, err = _acquire_network_engine(db_path, network_id)
    if err:
        return {"error": err}
    engine = ctx["engine"]
    pool = ctx["pool"]
    members = ctx["members"]
    thresholds = ctx["thresholds"]
    radius_text = ctx["radius_text"]
    added = ctx["added"]
    weights = ctx["weights"]
    access_weight = ctx["access_weight"]
    radius = ctx["radius"]
    net = ctx["net"]
    names = ctx["names"]
    mine = ctx["mine"]
    warm = ctx["warm"]
    adequacy = ctx["adequacy"]
    access = ctx["access"]
    weighted = ctx["weighted"]
    fingerprint = ctx["fingerprint"]
    cache_key = ctx["cache_key"]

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
    if not warm:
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


def _optimize_network(db_path, network_id: int, enable_swaps: bool = False,
                      max_rounds: int = 100, patience: int = 5) -> dict:
    """O2: the network-scoped membership search. A proposal — writes nothing.

    The candidate set is (payer roster ∩ network target LOBs): membership is
    chosen from contracted pieces, and a network's LOBs gate which contracted
    pieces are eligible. Reach is handled inside the search by the engine's
    touchable prefilter, which is exact whenever the objective has no metric
    term; with metric weights every candidate is evaluated exactly.

    The search runs on the network's own engine — the same acquisition and warm
    cache the scoring pass uses — and restores the saved membership before
    returning, so running a plan never changes a table or a score. The plan
    reports the weighted score the network would carry after applying it, under
    the network's own objective; applying is a separate, explicit write. The
    finished plan is recorded in the durable `proposals` table (proposal_id)
    so a reload or restart re-attaches to it; recording never touches the
    roster or membership.
    """
    t0 = time.time()
    ctx, err = _acquire_network_engine(db_path, network_id)
    if err:
        return {"error": err}
    engine = ctx["engine"]
    net = ctx["net"]

    # Eligible = payer roster ∩ target LOBs (an empty LOB list gates nothing).
    conn = sqlite3.connect(str(db_path))
    try:
        rows = conn.execute(
            "SELECT e.name, e.lobs FROM roster r JOIN entities e ON e.id = r.entity_id "
            "WHERE r.session = 'default'").fetchall()
    finally:
        conn.close()
    targets = {str(x).lower() for x in (net["lobs"] or [])}
    eligible: set[str] = set()
    for name, lobs_json in rows:
        if not name:
            continue
        try:
            lobs = {str(x).lower() for x in json.loads(lobs_json or "[]")}
        except (ValueError, TypeError):
            lobs = set()
        if not targets or (lobs & targets):
            eligible.add(str(name).lower())

    # Objective — exactly what the scoring pass sets on the engine: metric
    # column weights plus the access weight as distance_weight (the engine's
    # adequacy is the remainder). Keys that are not metric columns are ignored
    # by the engine, so they are dropped here too; that keeps the config's
    # sum-below-1 validation meaningful and the touchable prefilter exact.
    cols = set(engine.metric_columns)
    metric_weights = {k: float(v) for k, v in (ctx["weights"] or {}).items() if k in cols}
    config = OptimizerConfig(
        metric_weights=metric_weights,
        distance_weight=ctx["access_weight"],
        enable_swaps=enable_swaps,
        max_rounds=max_rounds,
        patience=patience,
        verbosity=0,
    )
    # dtype=object keeps the column string-typed when the membership is empty
    # (a bare pd.DataFrame({"entity": []}) would infer float64 and .str would fail).
    initial = pd.DataFrame({"entity": pd.Series(list(ctx["names"]), dtype=object)})
    opt = RosterOptimizer(ctx["pool"], ctx["members"], ctx["thresholds"],
                          initial, config=config, native=engine,
                          eligible_entities=eligible)
    before = set(engine.roster_entities())
    try:
        result = opt.optimize()
        final = set(engine.roster_entities())
    finally:
        # A plan is a proposal: put the engine back exactly as it was found,
        # so the warm cache and the next rescore never see search state.
        # Restore from the engine's CURRENT roster, not a captured `final`:
        # an exception mid-search must not leave search state in the cache.
        current = set(engine.roster_entities())
        for nm in sorted(current - before):
            engine.remove(nm)
        for nm in sorted(before - current):
            engine.add(nm)

    moves = [{"action": "add", "entity": e, "delta": round(float(d), 4)}
             for e, d in result.additions]
    moves += [{"action": "swap", "in": in_e, "out": out_e, "delta": round(float(d), 4)}
              for in_e, out_e, d in result.swaps]
    after = round(float(result.score), 2)
    if metric_weights:
        # With a metric term the reach skip is not exact (a non-contributor
        # still shifts the normalized metric sums), so no out-of-reach claim.
        out_of_reach: list[str] = []
    else:
        out_of_reach = sorted(eligible - engine.touchable_entities())
    plan = {
        "network_id": int(network_id), "name": net["name"],
        "objective": {"weights": ctx["weights"], "access_weight": ctx["access_weight"]},
        "eligible": sorted(eligible),
        "start": sorted(ctx["names"]),
        "final": sorted(final),
        "moves": moves,
        "score_before": ctx["weighted"],
        "score_after": after,
        "score_delta": round(after - ctx["weighted"], 2),
        "out_of_reach": out_of_reach,
        "enable_swaps": bool(enable_swaps),
        "elapsed": round(time.time() - t0, 1),
        "stale": False,
    }
    # Durable record (best effort): a failed write must not lose the plan.
    try:
        params = {"enable_swaps": bool(enable_swaps), "max_rounds": int(max_rounds),
                  "patience": int(patience)}
        plan["proposal_id"] = _record_proposal(
            db_path, "network", plan,
            _proposal_inputs_hash(db_path, "network", int(network_id), params),
            params=params, network_id=int(network_id))
    except Exception:
        plan["proposal_id"] = None
    return plan


def _apply_network_plan(db_path, network_id: int, final: list,
                        proposal_id=None) -> tuple[bool, str, dict | None]:
    """Write an optimizer plan's final membership, then rescore. O2.

    `final` is the plan's final membership — entity names, the engine's
    vocabulary. Every name must be contracted on the payer roster first: the
    roster is the master set and networks pick members from it (the same gate
    _network_membership_edit enforces). Name resolution is case-insensitive,
    exactly as the engine indexes names. One transaction for the membership
    diff, then the standard scoring pass stores the new score and service rows.

    With a `proposal_id` the stored proposal is authoritative: its final
    membership is used (never the caller's copy), and a proposal whose
    inputs have moved on since the search — or that is no longer
    un-applied — is refused. Without one, the legacy caller-supplied
    `final` is applied as before.

    Returns (ok, message, rescore_result).
    """
    if proposal_id:
        row = _load_proposal(db_path, proposal_id)
        if not row or row["kind"] != "network" \
                or int(row.get("network_id") or -1) != int(network_id):
            return False, f"no stored proposal {proposal_id} for network {network_id}", None
        if row["status"] != "proposed":
            return False, f"proposal {proposal_id} is already {row['status']}", None
        if _proposal_is_stale(db_path, row):
            return False, ("the inputs changed since this plan was searched — "
                           "re-run the optimization"), None
        final = list(row["payload"].get("final") or [])
    conn = sqlite3.connect(str(db_path))
    try:
        net = _load_network(conn, network_id)
        if not net:
            return False, f"no network {network_id}", None
        ids: list[int] = []
        for name in final:
            text = str(name).strip()
            if not text:
                continue
            row = conn.execute("SELECT id FROM entities WHERE lower(name) = lower(?)",
                               (text,)).fetchone()
            if not row:
                return False, f"unknown entity '{text}'", None
            eid = int(row[0])
            on_roster = conn.execute(
                "SELECT 1 FROM roster WHERE entity_id = ? AND session = 'default'",
                (eid,)).fetchone()
            if not on_roster:
                return False, f"'{text}' is not on the payer roster — contract it first", None
            ids.append(eid)
        current = {int(r[0]) for r in conn.execute(
            "SELECT entity_id FROM network_entities WHERE network_id = ?",
            (int(network_id),))}
        target = set(ids)
        to_add = sorted(target - current)
        to_remove = sorted(current - target)
        for eid in to_add:
            conn.execute("INSERT OR IGNORE INTO network_entities (network_id, entity_id) "
                         "VALUES (?, ?)", (int(network_id), eid))
        if to_remove:
            marks = ",".join("?" * len(to_remove))
            conn.execute(
                f"DELETE FROM network_entities WHERE network_id = ? "
                f"AND entity_id IN ({marks})", [int(network_id), *to_remove])
        if proposal_id:
            conn.execute("UPDATE proposals SET status = 'applied' WHERE id = ?",
                         (int(proposal_id),))
        conn.commit()
    finally:
        conn.close()
    msg = f"Applied the plan to '{net['name']}': +{len(to_add)} added, -{len(to_remove)} removed"
    rescore = _score_network(db_path, int(network_id))
    return True, msg, rescore


# ── O3: the suite optimizer as web endpoints (proposal + apply) ──────────

def _suite_network_from_ctx(ctx: dict) -> SuiteNetwork:
    net = ctx["net"]
    return SuiteNetwork(
        network_id=int(ctx["net"]["id"]),
        name=str(net["name"]),
        engine=ctx["engine"],
        pool=ctx["pool"],
        members=ctx["members"],
        thresholds=ctx["thresholds"],
        suite_weight=float(net["suite_weight"]),
        targets={str(x).lower() for x in (net["lobs"] or [])},
        metric_weights=dict(ctx["weights"]),
        access_weight=float(ctx["access_weight"]),
        saved_membership=list(ctx["names"]),
    )


def _suite_networks(db_path) -> tuple[list[SuiteNetwork], str | None]:
    """One SuiteNetwork per saved network, engines acquired synced to membership.

    The warm cache is keyed by scope, not by network: two networks with the
    same geography, specialties and radius rule share one engine instance.
    That is safe for scoring (each call re-syncs before reading) but not for
    the suite, which mutates every engine and reads them independently. So
    when a cache key repeats, the later network gets a private engine
    (``force_fresh``) instead of the shared one — and afterwards each shared
    engine is re-acquired once, because the duplicate's first acquire left
    it holding the duplicate's membership, not its first network's.
    """
    conn = sqlite3.connect(str(db_path))
    try:
        ids = [int(r[0]) for r in conn.execute(
            "SELECT id FROM networks WHERE session = 'default' ORDER BY id")]
    finally:
        conn.close()
    nets: list[SuiteNetwork] = []
    first_for_key: dict[tuple, int] = {}
    duplicated: set[tuple] = set()
    for nid in ids:
        ctx, err = _acquire_network_engine(db_path, nid)
        if err:
            return [], err
        key = ctx["cache_key"]
        if key in first_for_key:
            duplicated.add(key)
            ctx, err = _acquire_network_engine(db_path, nid, force_fresh=True)
            if err:
                return [], err
        else:
            first_for_key[key] = nid
        nets.append(_suite_network_from_ctx(ctx))
    for key in duplicated:
        _, err = _acquire_network_engine(db_path, first_for_key[key])
        if err:
            return [], err
    return nets, None


def _contracted_map(db_path) -> dict[str, set[str]]:
    """{entity name (lower): LOB set} for the contracted payer roster."""
    with sqlite3.connect(str(db_path)) as conn:
        rows = conn.execute(
            "SELECT e.name, e.lobs FROM roster r JOIN entities e ON e.id = r.entity_id "
            "WHERE r.session = 'default'").fetchall()
    return {str(n).lower(): {str(x).lower() for x in json.loads(lj or "[]")}
            for n, lj in rows}


def _suite_candidates(db_path, nets: list[SuiteNetwork],
                      contracted: dict[str, set[str]]) -> list[tuple[str, set[str]]]:
    """Provider entities offered to the suite search, cut by reach.

    The reach cut is the O1.2 touchable prefilter applied across the suite: an
    entity that cannot reach any network's members can never contribute, so it
    is dropped from the move set. With no reach information available the cut is
    skipped and every provider entity is a candidate.

    The LoB a contract is made for is a DECISION, not a pre-existing tag: an
    uncontracted entity is a candidate for any reachable network, and the
    optimizer chooses the LoB from the networks' target LoBs. (An entity's own
    `lobs` record what has already been contracted for; it does not gate this.)

    Already-contracted entities are candidates too, for their UNHELD LoBs
    only: extending an existing contract into a new LoB is a real move
    (priced at CostModel.extend), so a rostered entity holding commercial is
    offered medicare, not re-offered commercial. An entity holding every
    LoB in the universe is dropped. With no targeted network the "any" move
    needs no extension — a rostered entity is already eligible everywhere —
    so only uncontracted entities are offered.
    """
    reach: set[str] = set()
    for sn in nets:
        try:
            reach |= sn.engine.touchable_entities()
        except Exception:
            reach = set()
            break
    # The LoB universe the optimizer can contract for: the union of every
    # network's target LoBs. With no targeted network, one "any" move.
    lob_universe: set[str] = set()
    for sn in nets:
        lob_universe |= sn.targets
    lobs = lob_universe or {""}
    with sqlite3.connect(str(db_path)) as conn:
        rows = conn.execute(
            "SELECT DISTINCT e.name FROM entities e "
            "JOIN providers p ON p.entity_id = e.id"
        ).fetchall()
    out: list[tuple[str, set[str]]] = []
    for (n,) in rows:
        name = str(n).lower()
        if reach and name not in reach:
            continue
        held = contracted.get(name)
        if held is None:                       # uncontracted: full universe
            out.append((name, set(lobs)))
        elif lob_universe:                     # contracted: unheld LoBs only
            offer = set(lobs) - held
            if offer:
                out.append((name, offer))
    return out


# ── Durable optimizer proposals (v11) ────────────────────────────────────
# A finished search is recorded in the `proposals` table so a page reload
# OR a server restart re-attaches to the last un-applied plan. The payload
# is the same JSON the UI renders and the apply writer consumes; the
# `inputs_hash` fingerprints the inputs the plan was computed from, so a
# plan whose roster / network definitions / search params have since
# changed is flagged stale and refused on apply instead of being applied
# against inputs it never saw. The in-memory suite registry below still
# serves live progress; the table only holds finished proposals.
_PROPOSAL_HISTORY = 4          # un-applied proposals kept per kind/network

# Every table in the schema, for the Data Layer docs tab's live counts
# (schema v11). Missing tables are skipped, not assumed.
_TABLE_COUNTS = ("entities", "providers", "members", "cells", "counties",
                 "weights", "roster", "networks", "network_entities",
                 "network_scores", "network_entity_service", "runs",
                 "build_info", "proposals")

_PROPOSALS_DDL = """
CREATE TABLE IF NOT EXISTS proposals (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    kind        TEXT NOT NULL,
    network_id  INTEGER,
    run_id      TEXT,
    payload     TEXT NOT NULL,
    inputs_hash TEXT NOT NULL,
    params      TEXT NOT NULL DEFAULT '{}',
    status      TEXT NOT NULL DEFAULT 'proposed',
    parent_id   INTEGER,
    created_at  TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE INDEX IF NOT EXISTS idx_proposals_kind_status
    ON proposals(kind, status, id);
"""


def _roster_inputs_hash(conn) -> str:
    """Hash of the contracted (entity, LOB) set — the roster a plan saw."""
    rows = conn.execute(
        "SELECT r.entity_id, e.lobs FROM roster r "
        "JOIN entities e ON e.id = r.entity_id WHERE r.session = 'default' "
        "ORDER BY r.entity_id").fetchall()
    digest = hashlib.sha256()
    for eid, lobs_json in rows:
        try:
            lobs = sorted(str(x).lower() for x in json.loads(lobs_json or "[]"))
        except (ValueError, TypeError):
            lobs = []
        digest.update(f"{int(eid)}:{','.join(lobs)}\n".encode())
    return digest.hexdigest()[:32]


def _network_inputs_hash(conn, network_id: int) -> str | None:
    """Hash of one network definition: scope, LOBs, weight, objective."""
    net = _load_network(conn, int(network_id))
    if not net:
        return None
    try:
        scope = scope_hash(network_scope_spec(net))
    except Exception:
        scope = json.dumps(net, sort_keys=True, default=str)
    payload = {
        "scope": scope,
        "lobs": sorted(str(x).lower() for x in (net.get("lobs") or [])),
        "suite_weight": float(net.get("suite_weight") or 0.0),
        "weights": net.get("weights") or {},
    }
    return hashlib.sha256(json.dumps(payload, sort_keys=True, default=str)
                          .encode()).hexdigest()[:32]


def _proposal_inputs_hash(db_path, kind: str, network_id, params: dict) -> str:
    """Fingerprint of every input a proposal was computed from.

    Database identity (rebuild-invalidating, like the engine cache), the
    contracted roster, the network definition(s), and the search params.
    Recomputing this after the fact tells whether the plan is still
    current: any roster edit, network edit, or param change moves it.
    """
    conn = sqlite3.connect(str(db_path))
    try:
        parts: dict = {
            "db": repr(_db_fingerprint(db_path)),
            "kind": kind,
            "params": params or {},
            "roster": _roster_inputs_hash(conn),
        }
        if kind == "network":
            parts["network"] = _network_inputs_hash(conn, network_id)
        else:
            ids = [int(r[0]) for r in conn.execute(
                "SELECT id FROM networks WHERE session = 'default' ORDER BY id")]
            parts["networks"] = [_network_inputs_hash(conn, nid) for nid in ids]
    finally:
        conn.close()
    return hashlib.sha256(json.dumps(parts, sort_keys=True, default=str)
                          .encode()).hexdigest()[:32]


def _record_proposal(db_path, kind: str, payload: dict, inputs_hash: str,
                     params: dict | None = None, network_id=None,
                     run_id=None, parent_id=None) -> int:
    """Store a finished proposal; returns its id. Older un-applied
    proposals for the same kind/network are superseded beyond the newest
    _PROPOSAL_HISTORY — applied rows are never touched."""
    conn = sqlite3.connect(str(db_path))
    try:
        conn.executescript(_PROPOSALS_DDL)
        cur = conn.execute(
            "INSERT INTO proposals (kind, network_id, run_id, payload, "
            "inputs_hash, params, status, parent_id) VALUES (?, ?, ?, ?, ?, ?, "
            "'proposed', ?)",
            (kind, network_id, run_id, json.dumps(payload, sort_keys=True),
             inputs_hash, json.dumps(params or {}, sort_keys=True), parent_id))
        pid = int(cur.lastrowid or 0)
        if kind == "suite":
            scope_sql = "kind = 'suite' AND network_id IS NULL"
            scope_args: list = []
        elif network_id is not None:
            scope_sql = "kind = 'network' AND network_id = ?"
            scope_args = [int(network_id)]
        else:  # a network proposal without a network: nothing to supersede
            scope_sql = "kind = 'network' AND network_id IS NULL"
            scope_args = []
        ids = [int(r[0]) for r in conn.execute(
            f"SELECT id FROM proposals WHERE {scope_sql} AND status = 'proposed' "
            "ORDER BY id DESC", scope_args)]
        for old in ids[_PROPOSAL_HISTORY:]:
            conn.execute("UPDATE proposals SET status = 'superseded' WHERE id = ?",
                         (old,))
        conn.commit()
    finally:
        conn.close()
    return pid


def _proposal_row_to_dict(row) -> dict:
    try:
        payload = json.loads(row[4] or "{}")
    except (ValueError, TypeError):
        payload = {}
    try:
        params = json.loads(row[6] or "{}")
    except (ValueError, TypeError):
        params = {}
    return {
        "id": int(row[0]), "kind": row[1], "network_id": row[2],
        "run_id": row[3], "payload": payload, "inputs_hash": row[5],
        "params": params, "status": row[7], "parent_id": row[8],
        "created_at": row[9],
    }


_PROPOSAL_COLS = ("id, kind, network_id, run_id, payload, inputs_hash, "
                  "params, status, parent_id, created_at")


def _load_proposal(db_path, proposal_id) -> dict | None:
    if not proposal_id:
        return None
    try:
        with sqlite3.connect(str(db_path)) as conn:
            row = conn.execute(
                f"SELECT {_PROPOSAL_COLS} FROM proposals WHERE id = ?",
                (int(proposal_id),)).fetchone()
    except (sqlite3.Error, TypeError, ValueError):
        return None
    return _proposal_row_to_dict(row) if row else None


def _proposal_by_run_id(db_path, run_id: str) -> dict | None:
    if not run_id:
        return None
    try:
        with sqlite3.connect(str(db_path)) as conn:
            row = conn.execute(
                f"SELECT {_PROPOSAL_COLS} FROM proposals WHERE run_id = ? "
                "ORDER BY id DESC LIMIT 1", (str(run_id),)).fetchone()
    except sqlite3.Error:
        return None
    return _proposal_row_to_dict(row) if row else None


def _latest_proposal(db_path, kind: str, network_id=None) -> dict | None:
    try:
        with sqlite3.connect(str(db_path)) as conn:
            if kind == "suite":
                row = conn.execute(
                    f"SELECT {_PROPOSAL_COLS} FROM proposals "
                    "WHERE kind = 'suite' AND network_id IS NULL "
                    "AND status = 'proposed' ORDER BY id DESC LIMIT 1").fetchone()
            else:
                row = conn.execute(
                    f"SELECT {_PROPOSAL_COLS} FROM proposals "
                    "WHERE kind = 'network' AND network_id = ? "
                    "AND status = 'proposed' ORDER BY id DESC LIMIT 1",
                    (int(network_id),)).fetchone()
    except (sqlite3.Error, TypeError, ValueError):
        return None
    return _proposal_row_to_dict(row) if row else None


def _proposal_is_stale(db_path, row: dict) -> bool:
    """True when the inputs the proposal was computed from have moved on."""
    try:
        current = _proposal_inputs_hash(db_path, row["kind"],
                                        row.get("network_id"), row.get("params") or {})
    except Exception:
        return True
    return current != row.get("inputs_hash")


def _mark_proposal_applied(db_path, proposal_id) -> None:
    if not proposal_id:
        return
    try:
        with sqlite3.connect(str(db_path)) as conn:
            conn.execute("UPDATE proposals SET status = 'applied' WHERE id = ?",
                         (int(proposal_id),))
            conn.commit()
    except (sqlite3.Error, TypeError, ValueError):
        pass


def _latest_network_proposal(db_path, network_id: int) -> dict | None:
    """The newest un-applied per-network proposal, payload + freshness."""
    row = _latest_proposal(db_path, "network", network_id)
    if not row:
        return None
    payload = dict(row["payload"])
    payload["proposal_id"] = row["id"]
    payload["stale"] = _proposal_is_stale(db_path, row)
    return payload


def _suite_proposal_snapshot(db_path, row: dict) -> dict:
    """A _suite_progress-shaped snapshot of a durable suite proposal."""
    payload = dict(row["payload"])
    payload["proposal_id"] = row["id"]
    payload["stale"] = _proposal_is_stale(db_path, row)
    return {
        "run_id": row.get("run_id") or payload.get("run_id"),
        "phase": "done", "finished": True, "error": None,
        "network_count": payload.get("network_count"),
        "candidate_universe": payload.get("candidate_universe"),
        "contracted_before": payload.get("contracted_before"),
        "contract_cost": payload.get("contract_cost"),
        "enable_swaps": payload.get("enable_swaps"),
        "objective_before": payload.get("objective_before"),
        "objective_now": payload.get("objective_after"),
        "moves": payload.get("moves") or [],
        "continued_from": payload.get("continued_from"),
        "base_moves": [],
        "elapsed": payload.get("elapsed"),
        "searched_at": row.get("created_at"),
        "result": payload,
        "proposal_id": row["id"],
        "stale": payload["stale"],
    }


# ── O3: live progress for a suite optimization run ────────────────────────
# A suite run is a long search, and a blank panel while it runs tells the
# user nothing. The run moves to a worker thread that publishes each committed
# contract into this registry; the UI polls a small progress endpoint and
# renders the plan as it builds. The registry itself is ephemeral — it
# lives for the run and a few finished runs. A finished plan is also
# recorded durably in the `proposals` table above, so a restart can
# re-attach to it after the registry dies with the process. While a run
# is active,
# _acquire_network_engine gates every OTHER caller off the shared engines —
# the worker is the only mutator (the request lock used to guarantee that
# implicitly, by blocking the whole app for the run's duration).

_SUITE_RUN_HISTORY = 4          # finished runs kept so late pollers resolve
_suite_runs: dict[str, dict] = {}
_suite_runs_lock = threading.Lock()
_suite_run_seq = 0
_suite_worker_local = threading.local()


def _suite_worker_thread() -> bool:
    """True on the thread that owns the active suite run (its acquisitions pass)."""
    return bool(getattr(_suite_worker_local, "is_suite_worker", False))


def _suite_run_active() -> bool:
    """True while any suite run has not finished — the engine gate's signal."""
    with _suite_runs_lock:
        return any(not r["finished"] for r in _suite_runs.values())


def _suite_move_dict(m) -> dict:
    """One committed move as a JSON-ready dict (progress + result share it)."""
    return {"action": m.action, "entity": m.entity, "lob": m.lob, "lobs": m.lobs,
            "gain": round(m.gain, 4), "cost": round(m.cost, 4),
            "score_delta": round(m.score_delta, 4)}


def _suite_costs_from_body(body: dict) -> tuple[float, float]:
    """(contract_cost, extend_cost) from a suite request body.

    The extend cost defaults to half the contract cost (the "cheaper
    amendment") when the caller omits it, and is clamped into
    ``[0, contract_cost]`` — an extend can never cost more than a fresh
    contract, matching CostModel's structural rule.
    """
    contract_cost = max(0.0, float(body.get("contract_cost", 0.01)))
    extend_cost = (max(0.0, float(body["extend_cost"]))
                   if body.get("extend_cost") is not None
                   else 0.5 * contract_cost)
    return contract_cost, min(extend_cost, contract_cost)


def _suite_prepare(db_path, body: dict):
    """Everything a suite run needs before the search: networks, roster,
    candidates, cost model. Returns ((nets, contracted, candidates, cost,
    contract_cost, extend_cost), error)."""
    nets, err = _suite_networks(db_path)
    if err:
        return None, err
    if not nets:
        return None, "save a network first"
    contracted = _contracted_map(db_path)
    candidates = _suite_candidates(db_path, nets, contracted)
    contract_cost, extend_cost = _suite_costs_from_body(body)
    cost = CostModel(contract=contract_cost, extend=extend_cost)
    return (nets, contracted, candidates, cost, contract_cost, extend_cost), None


def _suite_result_payload(result, candidate_universe: int, network_count: int,
                          contract_cost: float, extend_cost: float,
                          enable_swaps: bool) -> dict:
    """The proposal dict: what the UI renders and the apply writer consumes."""
    return {
        "moves": [_suite_move_dict(m) for m in result.moves],
        "objective_before": result.objective_before,
        "objective_after": result.objective_after,
        "contracted_before": result.contracted_before,
        "contracted_after": result.contracted_after,
        "networks": result.networks,
        "final_membership": {str(k): v for k, v in result.final_membership.items()},
        "candidate_universe": candidate_universe,
        "network_count": network_count,
        "contract_cost": contract_cost,
        "extend_cost": extend_cost,
        "enable_swaps": enable_swaps,
        "elapsed": result.elapsed,
    }


def _suite_start_run(db_path, body: dict) -> tuple[str | None, str | None]:
    """Begin a suite optimization run on a worker thread.

    Returns (run_id, None) on a fresh start. When a run is already active it
    returns (active_run_id, error) — the caller may join that run's live
    stream instead of starting a second mutator. (None, error) only when a
    run cannot start at all (no networks saved).
    """
    global _suite_run_seq
    conn = sqlite3.connect(str(db_path))
    try:
        n_nets = conn.execute(
            "SELECT COUNT(*) FROM networks WHERE session = 'default'").fetchone()[0]
    finally:
        conn.close()
    if not n_nets:
        return None, "save a network first"
    with _suite_runs_lock:
        active = next((r["run_id"] for r in _suite_runs.values()
                       if not r["finished"]), None)
        if active is not None:
            return active, "a suite optimization is already running — wait for it to finish"
        _suite_run_seq += 1
        run_id = f"suite-{int(time.time())}-{_suite_run_seq}"
        _suite_runs[run_id] = {
            "run_id": run_id,
            "phase": "preparing",          # preparing → searching → done / error
            "finished": False,
            "error": None,
            "t0": time.time(),
            "network_count": int(n_nets),
            "candidate_universe": None,
            "contracted_before": None,
            "contract_cost": _suite_costs_from_body(body)[0],
            "extend_cost": _suite_costs_from_body(body)[1],
            "enable_swaps": bool(body.get("enable_swaps", False)),
            "objective_before": None,
            "objective_now": None,
            "moves": [],
            "result": None,
            "continued_from": None,      # parent run id when this is a continuation
            "base_moves": [],            # the parent plan's moves (live view + re-attach)
            "applied": False,            # re-attach on page load skips applied plans
            "proposal_id": None,         # durable `proposals` id, set on finish
        }
        # Prune: keep the newest _SUITE_RUN_HISTORY records. Only finished
        # runs can be dropped — the active one is always the newest.
        ids = list(_suite_runs)
        for rid in ids[:-_SUITE_RUN_HISTORY]:
            if _suite_runs[rid]["finished"]:
                del _suite_runs[rid]
    threading.Thread(target=_suite_worker, args=(db_path, body, run_id),
                     name=f"suite-run-{run_id}", daemon=True).start()
    return run_id, None


def _suite_worker(db_path, body: dict, run_id: str) -> None:
    """The run body: prepare, search with the progress hook, publish the result.

    The thread marker lets the worker's own engine acquisitions through the
    _acquire_network_engine gate; every other caller is turned away until the
    run finishes. A failure anywhere lands in the record as an error — the UI
    shows it and the run button comes back.

    A continuation run (``continue_from``) starts from the parent plan's
    proposal state: the parent's contracts overlaid on the roster and the
    parent's final membership synced onto the engines before the search. The
    engines still restore to the membership they were ACQUIRED with (the cache
    truth), so the warm cache never sees the proposal state. The finished
    record carries the merged plan: parent moves + the new ones.
    """
    _suite_worker_local.is_suite_worker = True
    with _suite_runs_lock:
        rec = _suite_runs[run_id]
    try:
        prepared, err = _suite_prepare(db_path, body)
        if err:
            with _suite_runs_lock:
                rec["error"], rec["phase"], rec["finished"] = err, "error", True
            return
        nets, contracted, candidates, cost, contract_cost, extend_cost = prepared
        max_moves = int(body.get("max_moves", 20))
        enable_swaps = bool(body.get("enable_swaps", False))
        # Fingerprint the inputs as the search starts: the durable record
        # is only trustworthy if the inputs have not moved since.
        suite_params = {"contract_cost": contract_cost, "extend_cost": extend_cost,
                        "max_moves": max_moves,
                        "enable_swaps": enable_swaps,
                        "continue_from": str(body.get("continue_from") or "") or None}
        try:
            inputs_hash = _proposal_inputs_hash(db_path, "suite", None, suite_params)
        except Exception:
            inputs_hash = None
        # Remember the fingerprint on the run record so the live progress
        # endpoint can recompute staleness on every poll — the durable
        # snapshot path already does this; the registry path used to report
        # no `stale` at all, so a plan rendered from a live run never aged.
        with _suite_runs_lock:
            rec["inputs_hash"] = inputs_hash
            rec["suite_params"] = suite_params
        # Overlay the parent plan: contracts onto the roster, final membership
        # onto the engines. Cost accounting across the merge counts the parent's
        # moves as committed too, so the live objective stays coherent. The
        # parent is resolved from the durable `proposals` table first (so a
        # continuation survives a server restart), falling back to the
        # in-memory registry for runs that finished before recording.
        parent = None
        pres: dict | None = None
        parent_proposal_id: int | None = None
        cont_from = str(body.get("continue_from") or "") or None
        if cont_from:
            db_parent = _proposal_by_run_id(db_path, cont_from)
            if db_parent and db_parent.get("payload"):
                pres = db_parent["payload"]
                parent_proposal_id = db_parent["id"]
                parent = {"run_id": cont_from, "finished": True, "result": pres}
            else:
                with _suite_runs_lock:
                    parent = _suite_runs.get(cont_from)
                if not parent or not parent.get("finished") or not parent.get("result"):
                    with _suite_runs_lock:
                        rec["error"] = ("the run to continue from is no longer available "
                                        "— start a fresh suite run")
                        rec["phase"], rec["finished"] = "error", True
                    return
                pres = parent["result"]
            for m in pres["moves"]:
                contracted.setdefault(m["entity"], set()).add(m["lob"])
            parent_final = pres.get("final_membership") or {}
            saved = {sn.network_id: list(sn.saved_membership) for sn in nets}
            try:
                for sn in nets:
                    mem = {n for n in parent_final.get(str(sn.network_id), [])
                           if n in contracted}
                    cur = set(sn.engine.roster_entities())
                    for nm in sorted(cur - mem):
                        sn.engine.remove(nm)
                    for nm in sorted(mem - cur):
                        sn.engine.add(nm)
            except Exception:
                # A half-synced engine would poison the warm cache: put it back.
                for sn in nets:
                    want = set(saved[sn.network_id])
                    cur = set(sn.engine.roster_entities())
                    for nm in sorted(cur - want):
                        sn.engine.remove(nm)
                    for nm in sorted(want - cur):
                        sn.engine.add(nm)
                raise
            n_fresh_p = sum(1 for m in pres["moves"] if m["action"] == "contract")
        else:
            n_fresh_p = 0

        if parent and pres:
            base_n = len(pres["moves"])

            def on_move(move, _objective):
                with _suite_runs_lock:
                    rec["moves"].append(_suite_move_dict(move))
                    # Counts span the MERGED move list (parent + new), so the
                    # fresh/extend split never goes negative across the merge.
                    n_f = n_fresh_p + sum(1 for m in rec["moves"]
                                          if m["action"] == "contract")
                    n_e = (base_n + len(rec["moves"])) - n_f
                    scores = {sn.network_id: (float(sn.engine.weighted_score()),
                                              sn.suite_weight) for sn in nets}
                    rec["objective_now"] = round(
                        collective_objective(scores, n_f, n_e, cost), 4)
        else:
            def on_move(move, objective_now):
                with _suite_runs_lock:
                    rec["moves"].append(_suite_move_dict(move))
                    rec["objective_now"] = round(objective_now, 4)

        # The engines come back objective-ready from acquisition, so the
        # baseline collective objective is computable before the search starts.
        scores0 = {sn.network_id: (float(sn.engine.weighted_score()), sn.suite_weight)
                   for sn in nets}
        with _suite_runs_lock:
            rec["candidate_universe"] = len(candidates)
            rec["contracted_before"] = len(contracted)
            rec["base_moves"] = [dict(m) for m in pres["moves"]] if pres else []
            rec["continued_from"] = cont_from
            rec["objective_before"] = (pres["objective_before"] if pres else
                                       round(collective_objective(scores0, 0, 0, cost), 4))
            if pres:
                rec["objective_now"] = pres["objective_after"]
            rec["phase"] = "searching"

        result = optimize_suite(nets, contracted, candidates, cost,
                                max_moves=max_moves, enable_swaps=enable_swaps,
                                on_move=on_move)
        with _suite_runs_lock:
            last_obj = rec["objective_now"]
        if pres:
            # The merged plan: the parent's moves keep their place, the new ones
            # append; the objective runs from the original baseline to the state
            # the continuation ended in, counting every move's cost.
            merged_nets = {}
            for nid, n in result.networks.items():
                p_net = (pres.get("networks") or {}).get(nid) or {}
                merged_nets[nid] = {
                    "name": n["name"],
                    "score_before": p_net.get("score_before", n["score_before"]),
                    "score_after": n["score_after"],
                    "suite_weight": n["suite_weight"],
                    "members_before": p_net.get("members_before", n["members_before"]),
                    "members_after": n["members_after"],
                    "final": n["final"],
                }
            payload = {
                "moves": [dict(m) for m in pres["moves"]]
                         + [_suite_move_dict(m) for m in result.moves],
                "objective_before": pres["objective_before"],
                "objective_after": last_obj if result.moves else pres["objective_after"],
                "contracted_before": pres["contracted_before"],
                "contracted_after": result.contracted_after,
                "networks": merged_nets,
                "final_membership": {str(k): v for k, v in result.final_membership.items()},
                "candidate_universe": len(candidates),
                "network_count": len(nets),
                "contract_cost": contract_cost,
                "extend_cost": extend_cost,
                "enable_swaps": enable_swaps,
                "elapsed": result.elapsed,
                "continued_from": cont_from,
            }
        else:
            payload = _suite_result_payload(result, len(candidates), len(nets),
                                            contract_cost, extend_cost, enable_swaps)
        payload["run_id"] = run_id
        # Durable record (best effort): the registry alone dies with the
        # process, so a finished plan is written to `proposals` before the
        # run is marked done — a restart re-attaches from the table.
        if inputs_hash is not None:
            try:
                payload["proposal_id"] = _record_proposal(
                    db_path, "suite", payload, inputs_hash,
                    params=suite_params, run_id=run_id,
                    parent_id=parent_proposal_id)
            except Exception:
                payload["proposal_id"] = None
        with _suite_runs_lock:
            rec["result"] = payload
            rec["proposal_id"] = payload.get("proposal_id")
            rec["phase"], rec["finished"] = "done", True
    except Exception as e:
        with _suite_runs_lock:
            rec["error"] = f"suite optimization failed: {e}"
            rec["phase"], rec["finished"] = "error", True


def _suite_progress(run_id: str, db_path=None) -> dict | None:
    """A snapshot of one run's progress, or None for an unknown run.

    Finished runs carry `stale` / `proposal_id` just like the durable
    snapshot: staleness is recomputed from the fingerprint taken at run
    start, so a plan rendered from the live registry ages exactly like one
    re-attached from the `proposals` table after a restart.
    """
    with _suite_runs_lock:
        rec = _suite_runs.get(run_id)
        if rec is None:
            return None
        elapsed = (rec["result"]["elapsed"] if rec["finished"] and rec["result"]
                   else round(time.time() - rec["t0"], 1))
        stale = False
        if rec["finished"] and db_path is not None and rec.get("inputs_hash"):
            try:
                stale = (_proposal_inputs_hash(db_path, "suite", None,
                                               rec.get("suite_params") or {})
                         != rec["inputs_hash"])
            except Exception:
                stale = True
        return {
            "run_id": run_id,
            "phase": rec["phase"],
            "finished": rec["finished"],
            "error": rec["error"],
            "network_count": rec["network_count"],
            "candidate_universe": rec["candidate_universe"],
            "contracted_before": rec["contracted_before"],
            "contract_cost": rec["contract_cost"],
            "extend_cost": rec.get("extend_cost"),
            "enable_swaps": rec["enable_swaps"],
            "objective_before": rec["objective_before"],
            "objective_now": rec["objective_now"],
            "moves": [dict(m) for m in rec["moves"]],
            "continued_from": rec.get("continued_from"),
            "base_moves": [dict(m) for m in rec.get("base_moves") or []],
            "elapsed": elapsed,
            "searched_at": time.strftime('%Y-%m-%d %H:%M:%S', time.gmtime(rec['t0'])) if rec.get('t0') else None,
            "proposal_id": rec.get("proposal_id"),
            "stale": stale,
            "result": rec["result"],
        }


def _suite_latest(db_path=None) -> dict | None:
    """The run a page load should re-attach to: the active run, else the newest
    finished run whose plan was never applied. The in-memory registry wins
    while the process lives; with `db_path`, a fresh process (empty registry)
    falls back to the durable `proposals` table, so a restart re-attaches
    to the last un-applied plan instead of blanking the panel."""
    with _suite_runs_lock:
        items = list(_suite_runs.values())
    pick = next((r for r in reversed(items) if not r["finished"]), None)
    if pick is None:
        pick = next((r for r in reversed(items) if not r.get("applied")), None)
    if pick is not None:
        return _suite_progress(pick["run_id"], db_path)
    if db_path is not None:
        row = _latest_proposal(db_path, "suite")
        if row:
            return _suite_proposal_snapshot(db_path, row)
    return None


def _optimize_suite(db_path, body: dict) -> dict:
    """O3: run the suite optimizer over the whole suite, synchronously.

    The web route runs the search on a worker thread with the progress hook
    (_suite_start_run); this synchronous path stays for the gate tests and any
    direct caller. A proposal — no roster or membership writes; the finished
    plan is recorded durably in `proposals` (proposal_id), like the worker's.
    """
    prepared, err = _suite_prepare(db_path, body)
    if err:
        return {"error": err}
    nets, contracted, candidates, cost, contract_cost, extend_cost = prepared
    max_moves = int(body.get("max_moves", 20))
    enable_swaps = bool(body.get("enable_swaps", False))
    result = optimize_suite(
        nets, contracted, candidates, cost,
        max_moves=max_moves,
        enable_swaps=enable_swaps,
    )
    payload = _suite_result_payload(result, len(candidates), len(nets), contract_cost,
                                    extend_cost, enable_swaps)
    try:
        params = {"contract_cost": contract_cost, "extend_cost": extend_cost,
                  "max_moves": max_moves,
                  "enable_swaps": enable_swaps,
                  "continue_from": str(body.get("continue_from") or "") or None}
        payload["proposal_id"] = _record_proposal(
            db_path, "suite", payload,
            _proposal_inputs_hash(db_path, "suite", None, params),
            params=params, run_id=payload.get("run_id"))
    except Exception:
        payload["proposal_id"] = None
    return payload


def _apply_suite_plan(db_path, body: dict) -> tuple[bool, str, list]:
    """Write a suite plan: contract the entities, then set each network's membership.

    One transaction for every write (all-or-nothing): contract each move's
    entity on the payer roster, then diff each network's membership to the plan's
    final state. Rescoring happens after the commit, per network; a rescore
    failure is reported but the membership stays applied (O2 semantics).

    With a `proposal_id` the stored proposal is authoritative: its moves
    and final membership are used (never the caller's copy), and a
    proposal whose inputs have moved on since the search — or that is no
    longer un-applied — is refused. Without one, the legacy body-supplied
    plan is applied as before.
    """
    proposal_id = body.get("proposal_id")
    if proposal_id:
        row = _load_proposal(db_path, proposal_id)
        if not row or row["kind"] != "suite":
            return False, f"no stored suite proposal {proposal_id}", []
        if row["status"] != "proposed":
            return False, f"proposal {proposal_id} is already {row['status']}", []
        if _proposal_is_stale(db_path, row):
            return False, ("the inputs changed since this plan was searched — "
                           "re-run the optimization"), []
        moves = row["payload"].get("moves") or []
        final_membership = row["payload"].get("final_membership") or {}
    else:
        moves = body.get("moves") or []
        final_membership = body.get("final_membership") or {}
    conn = sqlite3.connect(str(db_path))
    try:
        for m in moves:
            name = str(m.get("entity") or "").strip()
            if not name:
                continue
            row = conn.execute("SELECT id, lobs FROM entities WHERE lower(name) = lower(?)",
                               (name,)).fetchone()
            if not row:
                return False, f"unknown entity '{name}'", []
            eid, lobs_json = row
            lobs = {str(x).lower() for x in json.loads(lobs_json or "[]")}
            want = {str(x).lower() for x in (m.get("lobs") or [])}
            if want:                          # keep the plan's LOBs visible
                lobs |= want
            if not lobs:                      # tag commercial only when the
                lobs = {"commercial"}         # plan names no LoB (an "any" move)
            conn.execute("UPDATE entities SET lobs = ? WHERE id = ?",
                         (json.dumps(sorted(lobs)), eid))
            conn.execute("INSERT OR IGNORE INTO roster (entity_id, session, role) "
                         "VALUES (?, 'default', 'member')", (eid,))
        for nid_s, members in final_membership.items():
            nid = int(nid_s)
            net = _load_network(conn, nid)
            if not net:
                return False, f"no network {nid}", []
            ids: list[int] = []
            for name in members:
                text = str(name).strip()
                if not text:
                    continue
                row = conn.execute("SELECT id FROM entities WHERE lower(name) = lower(?)",
                                   (text,)).fetchone()
                if not row:
                    return False, f"unknown entity '{text}'", []
                eid = int(row[0])
                # Roster-master gate (same as _apply_network_plan): membership
                # picks only from contracted entities — the moves above may
                # have contracted these, but a body-supplied plan must not
                # smuggle in uncontracted members.
                if not conn.execute(
                        "SELECT 1 FROM roster WHERE entity_id = ? AND session = 'default'",
                        (eid,)).fetchone():
                    return False, f"'{text}' is not on the payer roster — contract it first", []
                ids.append(eid)
            current = {int(r[0]) for r in conn.execute(
                "SELECT entity_id FROM network_entities WHERE network_id = ?", (nid,))}
            target = set(ids)
            for eid in sorted(target - current):
                conn.execute("INSERT OR IGNORE INTO network_entities (network_id, entity_id) "
                             "VALUES (?, ?)", (nid, eid))
            to_remove = sorted(current - target)
            if to_remove:
                marks = ",".join("?" * len(to_remove))
                conn.execute(
                    f"DELETE FROM network_entities WHERE network_id = ? "
                    f"AND entity_id IN ({marks})", [nid, *to_remove])
        if proposal_id:
            conn.execute("UPDATE proposals SET status = 'applied' WHERE id = ?",
                         (int(proposal_id),))
        conn.commit()
    finally:
        conn.close()
    msg = (f"Applied the suite plan: {len(moves)} contracts, "
           f"{len(final_membership)} networks rescored next")
    rescores = []
    for nid_s in final_membership:
        rescores.append(_score_network(db_path, int(nid_s)))
    return True, msg, rescores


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
    # and members.county — when the network spans one state. A multi-state
    # network keeps 'state:county' prefixes: bare names would lose the pairing
    # (wayne in mi vs in) and _net_geo would re-attach every bare county to
    # the primary state. The state part still folds into `states`.
    parsed_counties: list[tuple[str | None, str]] = []
    for c in (body.get("counties") or []):
        if not str(c).strip():
            continue
        text = str(c).strip().lower()
        if ":" in text:
            st, name = text.split(":", 1)
            if st and st not in states:
                states.append(st)
            parsed_counties.append((st or None, name))
        else:
            parsed_counties.append((None, text))
    states = sorted(set(states))
    primary = states[0]
    if len(states) <= 1:
        counties = sorted({name for _, name in parsed_counties if name})
    else:
        counties = sorted({f"{st or primary}:{name}" for st, name in parsed_counties if name})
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
  /* D theme — dark workspace: top-bar nav, dark canvas, teal accent, light doc paper. */
  :root { color-scheme: dark;
    --bg:#0a0f1a; --surface:#0f1626; --surface-2:#121b2c; --border:#1e2a3d; --border-soft:#172135;
    --ink:#e7ecf5; --muted:#93a1b5; --faint:#8296ad;
    --accent:#2dd4bf; --accent-strong:#5eead4; --accent-soft:#0c2b28; --accent-ink:#04211d;
    --btn:#2dd4bf; --btn-ink:#04211d; --btn-hover:#5eead4;
    --radius:14px; --row-hover:#121b2c;
    --com-bg:#0c2b28; --com-ink:#2dd4bf; --med-bg:#16223f; --med-ink:#93b0f5;
    --warn-bg:#2b1c07; --warn-ink:#f0b45c; --track:#1a2436; }
  * { box-sizing: border-box; }
  .hidden { display: none !important; }
  body { font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", sans-serif;
         margin: 0; background: var(--bg); color: var(--ink); min-height: 100vh; }
  h1 { font-size: 20px; margin: 0 0 4px; letter-spacing: -0.2px; }
  .sub { color: var(--muted); font-size: 13px; margin-bottom: 20px; }
  .docs-link { color: var(--accent); font-weight: 600; text-decoration: none; }
  .docs-link:hover { text-decoration: underline; }
  /* top bar */
  .topbar { display: flex; align-items: center; gap: 18px; background: var(--surface);
            border-bottom: 1px solid var(--border); padding: 0 20px; height: 54px;
            position: sticky; top: 0; z-index: 20; }
  .tb-brand { display: flex; align-items: center; gap: 10px; }
  .brand-mark { width: 28px; height: 28px; border-radius: 8px; background: var(--accent);
                color: var(--accent-ink); display: flex; align-items: center; justify-content: center;
                font-weight: 800; font-size: 13px; flex-shrink: 0; }
  .tb-name { display: block; font-size: 14px; font-weight: 700; letter-spacing: -0.2px; color: var(--ink); }
  .tb-sub { display: block; font-size: 10.5px; color: var(--muted); }
  .tb-nav { display: flex; gap: 2px; height: 100%; margin-left: 6px; }
  .tb-nav .nav-item { display: flex; align-items: center; gap: 8px; padding: 0 12px; color: var(--muted);
                      text-decoration: none; font-size: 13px; font-weight: 500;
                      border-bottom: 2px solid transparent; user-select: none; }
  .tb-nav .nav-item:hover { color: var(--ink); }
  .tb-nav .nav-item.active { color: var(--accent); border-bottom-color: var(--accent); font-weight: 600; }
  .nav-item .icon { width: 16px; height: 16px; opacity: 0.9; flex-shrink: 0; }
  .nav-item .badge { margin-left: 6px; font-size: 9.5px; font-weight: 700; letter-spacing: 0.5px;
                     text-transform: uppercase; color: var(--faint); background: var(--surface-2);
                     padding: 2px 6px; border-radius: 4px; }
  .tb-foot { margin-left: auto; font-size: 11px; color: var(--faint); white-space: nowrap; }
  .main { padding: 22px 28px 40px; min-width: 0; }
  .main-head { display: flex; align-items: baseline; gap: 14px; margin-bottom: 16px; }
  .main-head h1 { font-size: 22px; margin: 0; }
  .main-head .sub { color: var(--muted); font-size: 13px; margin: 0; }
  .provenance { font-size: 11px; color: var(--muted); margin: -8px 0 14px; }
  .undo-toast { position: fixed; left: 50%; bottom: 20px; transform: translateX(-50%);
                z-index: 60; display: flex; align-items: center; gap: 10px;
                background: var(--surface-2); border: 1px solid var(--border);
                border-radius: 10px; padding: 9px 12px; font-size: 12.5px;
                box-shadow: 0 8px 24px rgba(0, 0, 0, 0.45); max-width: calc(100vw - 32px); }
  /* Empty-roster onboarding: three numbered steps instead of a definition. */
  .onboarding { padding: 6px 0 2px; }
  .onboarding-title { font-size: 13.5px; font-weight: 700; margin: 0 0 12px; }
  .onboarding-steps { display: grid; grid-template-columns: repeat(3, minmax(0, 1fr)); gap: 12px; }
  .ob-step { display: flex; gap: 10px; background: var(--surface-2); border: 1px solid var(--border);
             border-radius: var(--radius); padding: 12px; font-size: 12.5px; }
  .ob-step p { color: var(--muted); margin: 4px 0 10px; line-height: 1.45; }
  .ob-step a { text-decoration: none; display: inline-block; padding: 4px 10px;
               border: 1px solid var(--border); border-radius: 6px;
               background: var(--surface); color: var(--ink); font-size: 11.5px; font-weight: 600; }
  .ob-step a:hover { background: var(--surface-2); }
  .ob-num { flex-shrink: 0; width: 22px; height: 22px; border-radius: 99px; background: var(--accent);
            color: var(--accent-ink); font-weight: 800; font-size: 12px;
            display: flex; align-items: center; justify-content: center; }
  @media (max-width: 700px) { .onboarding-steps { grid-template-columns: minmax(0, 1fr); } }
  .view { display: none; }
  .view.active { display: block; }
  @media (max-width: 900px) {
    .topbar { flex-wrap: wrap; height: auto; padding: 10px 16px; }
    .tb-nav { flex-wrap: wrap; height: auto; }
    .tb-nav .nav-item { padding: 8px 10px; }
    .tb-foot { display: none; }
    .main { padding: 16px; }
  }
  /* Documentation renders as light paper on the dark canvas — figures are embedded assets.
     The tab bar itself stays on the dark canvas and mirrors the top-bar active
     state: one segmented control, active tab filled with the accent. */
  .doc-tabs { display: inline-flex; gap: 3px; flex-wrap: wrap; background: var(--surface);
              border: 1px solid var(--border); border-radius: 999px; padding: 3px; }
  .doc-tab { border: 0; padding: 7px 14px; border-radius: 999px;
             cursor: pointer; font-size: 13px; font-weight: 600; background: transparent; color: var(--muted); }
  .doc-tab:hover { color: var(--ink); }
  .doc-tab.on { background: var(--accent); color: var(--accent-ink); font-weight: 700; }
  .doc-tab:focus-visible { outline: 2px solid var(--accent); outline-offset: 2px; }
  #doc-body { background: #fbfdfd; border: 1px solid var(--border); border-radius: var(--radius);
              padding: 16px 18px; color: #31423f; }
  /* Demo Agenda: rendered Markdown, same light-paper palette as the docs. */
  .agenda-md h1 { font-size: 20px; color: #0b5d54; margin: 0 0 12px; }
  .agenda-md h2 { font-size: 15px; color: #0b5d54; margin: 22px 0 8px; }
  .agenda-md h3 { font-size: 13px; color: #0b5d54; margin: 16px 0 6px; }
  .agenda-md p { line-height: 1.55; margin: 8px 0; }
  .agenda-md img { display: block; max-width: 100%; height: auto; margin: 12px auto;
                   border: 1px solid #dfe7e5; border-radius: 10px; background: #f7faf9; }
  .agenda-md hr { border: 0; border-top: 1px solid #dfe7e5; margin: 18px 0; }
  .agenda-md blockquote { border-left: 3px solid #2dd4bf; background: #eef6f4;
                          margin: 12px 0; padding: 10px 14px; border-radius: 0 8px 8px 0; }
  .agenda-md blockquote p { margin: 0; }
  .agenda-md ul, .agenda-md ol { line-height: 1.55; margin: 8px 0; padding-left: 22px; }
  .agenda-md li { margin: 4px 0; }
  .agenda-md code { background: #eef3f2; border-radius: 4px; padding: 1px 5px; font-size: 12px; }
  .agenda-md table { border-collapse: collapse; width: 100%; font-size: 12.5px; margin: 10px 0; }
  .agenda-md th { text-align: left; color: #0b5d54; font-size: 11px; text-transform: uppercase;
                  letter-spacing: .04em; padding: 6px 10px 6px 0; border-bottom: 1px solid #c3d2ce; }
  .agenda-md td { padding: 7px 10px 7px 0; border-bottom: 1px solid #eef0ec; vertical-align: top; }
  .doc-fig { border: 1px solid #dfe7e5; border-radius: 10px; padding: 12px 14px;
             margin-bottom: 14px; background: #fbfdfd; }
  .doc-fig h3 { margin: 0 0 8px; font-size: 12px; color: #0b5d54;
                text-transform: uppercase; letter-spacing: 0.06em; }
  .doc-fig svg { width: 100%; height: auto; display: block; }
  .hw-grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(250px, 1fr)); gap: 12px; }
  .hw-card { border: 1px solid #dfe7e5; border-radius: 10px; padding: 12px 14px; background: #fff; color: #101828; }
  .hw-card h4 { margin: 0 0 2px; font-size: 14px; }
  .hw-card .role { font-size: 11.5px; color: #0e7a6f; font-weight: 700; text-transform: uppercase; letter-spacing: 0.05em; }
  .hw-card .row { font-size: 12.5px; margin: 3px 0; color: #31423f; }
  .doc-note { font-size: 12px; color: inherit; margin-top: 8px; }
  /* Motivations page: the integrated Background & Motivation sections
     (01-05) share one system with the inline doc figures above them. */
  .bm-h2 { font-size: 15px; margin: 26px 0 10px; color: #0b5d54;
           text-transform: uppercase; letter-spacing: 0.05em; }
  .bm-h2 .num { color: #0e7a6f; margin-right: 8px; }
  .bm-p { font-size: 13.5px; line-height: 1.6; margin: 10px 0 0; }
  .bm-toggle { display: flex; gap: 8px; flex-wrap: wrap; margin: 0 0 12px; }
  .bm-toggle button { border: 1px solid #dfe7e5; background: #fff; color: #31423f;
                      border-radius: 999px; padding: 7px 16px; font-weight: 600; cursor: pointer; font-size: 13px; }
  .bm-toggle button.on { background: #0e7a6f; color: #fff; border-color: #0e7a6f; }
  .bm-tiles { display: flex; flex-wrap: wrap; gap: 12px; }
  .bm-tile { flex: 1 1 240px; border: 1px solid #dfe7e5; border-radius: 12px;
             padding: 12px 14px; background: #fbfdfd; }
  .bm-tile .bm-k { display: block; font-size: 10.5px; font-weight: 700; text-transform: uppercase;
                   letter-spacing: 0.06em; color: #5c6b6a; margin-bottom: 4px; }
  .bm-tile h4, .bm-card h4 { margin: 0 0 6px; font-size: 13.5px; color: #0b5d54; }
  .bm-tile p, .bm-card p { font-size: 12.5px; line-height: 1.55; margin: 0; }
  .bm-act { background: #0e7a6f; color: #fff; border: 1px solid #0e7a6f; border-radius: 8px;
            padding: 7px 16px; font-weight: 600; cursor: pointer; font-size: 13px; }
  .bm-act.ghost { background: #fff; color: #31423f; }
  .bm-act:disabled { opacity: 0.45; cursor: default; }
  .bm-big { font-size: 26px; font-weight: 800; color: #0b5d54; }
  .bm-caption { font-size: 12.5px; color: #5c6b6a; line-height: 1.55; }
  .bm-readout { font-size: 13.5px; line-height: 1.6; margin: 12px 0 0; }
  .bm-readout .bm-big { font-size: 22px; }
  .bm-grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(200px, 1fr)); gap: 12px; }
  .bm-card { border: 1px solid #dfe7e5; border-radius: 12px; padding: 12px 14px; background: #fbfdfd; }
  .bm-note { border-left: 3px solid #0e7a6f; padding: 10px 14px; background: rgba(14,122,111,0.06);
             border-radius: 0 8px 8px 0; font-size: 13.5px; line-height: 1.6; margin-top: 12px; }
  .doc-prose { font-size: 12.5px; color: #31423f; margin: 8px 0 0; line-height: 1.55; max-width: 880px; }
  .doc-part { margin: 26px 0 10px; font-size: 13px; font-weight: 700; color: #0b5d54; letter-spacing: 0.04em;
              text-transform: uppercase; border-bottom: 1px solid #dfe7e5; padding-bottom: 6px; }
  .doc-body table.payer-table { margin-top: 6px; }
  #doc-body .payer-table th { color: #667085; border-bottom: 1px solid #e8e0cd; }
  #doc-body .payer-table td { color: #31423f; border-bottom: 1px solid #f2ecdf; }
  /* The global row hover (--row-hover, dark navy) is for the dark canvas.
     Docs are light paper: a dark hover behind dark text is unreadable, so
     docs tables get a light teal tint instead. */
  #doc-body tbody tr:hover td { background: #eef6f4; }
  /* cards, panels, controls */
  .card { background: var(--surface); border: 1px solid var(--border); border-radius: var(--radius); padding: 14px; }
  .card .n { font-size: 26px; font-weight: 700; letter-spacing: -0.5px; color: var(--ink); }
  .card .l { font-size: 11.5px; color: var(--muted); }
  .panel { background: var(--surface); border: 1px solid var(--border); border-radius: var(--radius);
           padding: 16px; margin-bottom: 16px; }
  /* Documentation is light paper: panels inside it must be light too, or
     the dark-canvas surface makes body text unreadable (Engine Tour). */
  #doc-body .panel { background: #ffffff; border-color: #dfe7e5; }
  #doc-body .panel-title { color: #0b5d54; }
  .panel-title { font-size: 13.5px; font-weight: 700; color: var(--ink); margin: 0 0 12px; }
  .panel-head { display: flex; gap: 10px; align-items: center; margin: 0 0 14px; flex-wrap: wrap;
                padding-bottom: 12px; border-bottom: 1px solid var(--border-soft); }
  button { background: var(--btn); color: var(--btn-ink); border: none; border-radius: 8px;
           padding: 8px 14px; font-size: 12.5px; font-weight: 600; cursor: pointer; }
  button:hover { background: var(--btn-hover); }
  :focus-visible { outline: 2px solid var(--accent); outline-offset: 2px; border-radius: 4px; }
  button:disabled { opacity: 0.45; cursor: default; }
  button.small { padding: 4px 9px; font-size: 11.5px; border-radius: 6px; }
  button.ghost { background: var(--surface); color: var(--ink); border: 1px solid var(--border); }
  button.ghost:hover { background: var(--surface-2); }
  table { width: 100%; border-collapse: collapse; font-size: 12.5px; }
  th { text-align: left; font-size: 11px; text-transform: uppercase; color: var(--muted); letter-spacing: 0.4px;
       padding: 0 14px 8px 0; border-bottom: 1px solid var(--border); }
  td { padding: 7px 14px 7px 0; border-bottom: 1px solid var(--border-soft); vertical-align: middle; }
  tr:last-child td { border-bottom: none; }
  tbody tr:hover td { background: var(--row-hover); }
  .badge { display: inline-block; padding: 2px 8px; background: var(--com-bg); color: var(--com-ink);
           border-radius: 999px; font-size: 11px; font-weight: 600; margin-right: 4px; }
  .delta.pos { color: var(--accent); font-weight: 600; white-space: nowrap; }
  .delta.zero { color: var(--faint); }
  .muted { color: var(--muted); font-size: 11.5px; }
  .payer-roster { background: var(--surface); border: 1px solid var(--border); border-radius: var(--radius);
                  padding: 14px 16px; margin-bottom: 16px; }
  .payer-roster .panel-title { margin-bottom: 10px; }
  .payer-rollup { display: flex; flex-wrap: wrap; gap: 10px; margin-bottom: 12px; }
  .payer-rollup .card { flex: 1 1 130px; background: var(--surface-2); }
  .payer-rollup .n { color: var(--accent); }
  .payer-table { width: 100%; border-collapse: collapse; font-size: 12.5px; }
  .payer-table th { text-align: left; color: var(--muted); font-size: 10.5px; text-transform: uppercase;
                    letter-spacing: 0.06em; padding: 6px 14px 6px 0; border-bottom: 1px solid var(--border);
                    white-space: nowrap; }
  .payer-table td { padding: 7px 14px 7px 0; border-bottom: 1px solid var(--border-soft); vertical-align: middle; }
  /* Numeric columns keep a minimum width so uppercase headers never collide
     with their neighbour when the split layout squeezes the table. */
  .payer-table th.num, .payer-table td.num { min-width: 92px; }
  .payer-table tr:last-child td { border-bottom: none; }
  .universe-toolbar { display: flex; gap: 8px; align-items: center; flex-wrap: wrap; margin: 10px 0;
    /* Keep filters + pager reachable while scrolling a 50-row page: the
       pager used to live only at the top, forcing a scroll-back for Next. */
    position: sticky; top: 54px; z-index: 6; background: var(--surface); padding: 4px 0; }
  .universe-toolbar input, .universe-toolbar select {
    padding: 7px 9px; border: 1px solid var(--border); border-radius: 8px; background: var(--surface-2);
    color: var(--ink); font: inherit; font-size: 12.5px; min-width: 150px; flex: 1; }
  .universe-toolbar input[type="search"] { flex: 2; min-width: 240px; }
  /* Filters on the left, one pager cluster on the right (divider included). */
  .uni-filters { display: flex; gap: 8px; align-items: center; flex-wrap: wrap; flex: 1 1 auto; min-width: 0; }
  .uni-pager { display: flex; gap: 6px; align-items: center; flex: none;
               border-left: 1px solid var(--border); padding-left: 12px; white-space: nowrap; }
  .universe-toolbar .pager-info { font-size: 11.5px; color: var(--muted); white-space: nowrap; }
  @media (max-width: 900px) { .uni-pager { border-left: none; padding-left: 0; } }
  .lob-badge { display: inline-block; background: var(--com-bg); color: var(--com-ink);
               border: 1px solid #164e48; border-radius: 999px; padding: 2px 9px; font-size: 10.5px;
               font-weight: 600; margin-right: 4px; margin-bottom: 2px; white-space: nowrap; }
  .lob-badge.no-lob { background: var(--surface-2); color: var(--faint); border-color: var(--border); font-weight: 400; }
  .lob-badge.reach { border-style: dashed; color: var(--muted); background: var(--surface-2); }
  .lob-edit-btn { border: 1px solid transparent; background: none; color: var(--accent); font-size: 10.5px;
                  cursor: pointer; padding: 2px 7px; border-radius: 999px; vertical-align: middle; }
  .lob-edit-btn:hover { border-color: #164e48; background: var(--com-bg); }
  .lob-edit { display: flex; flex-wrap: wrap; gap: 4px; align-items: center; }
  .lob-pill { border: 1px solid var(--border); background: var(--surface-2); color: var(--muted);
              border-radius: 999px; padding: 2px 9px; font-size: 10.5px; font-weight: 600; cursor: pointer; }
  .lob-pill.on { background: var(--accent); border-color: var(--accent); color: var(--accent-ink); }
  .lob-new { border: 1px solid var(--border); border-radius: 6px; padding: 3px 7px; font-size: 11px;
             width: 110px; background: var(--surface-2); color: var(--ink); }
  .net-card { border: 1px solid var(--border); border-left: 3px solid var(--accent); border-radius: var(--radius);
              padding: 12px 14px; margin: 10px 0; background: var(--surface-2); }
  .net-card.unscored { border-left-color: var(--warn-ink); }
  .net-card.open { border-color: #164e48; box-shadow: 0 0 0 1px #164e48, 0 10px 30px rgba(0,0,0,.35); }
  .net-card-head { display: flex; justify-content: space-between; align-items: center; gap: 10px; margin-bottom: 2px; }
  /* Accordion A: the whole header toggles the card in place. */
  .net-head { display: flex; align-items: center; gap: 12px; cursor: pointer; user-select: none; }
  .net-head:focus-visible { outline: 2px solid var(--accent); outline-offset: 3px; border-radius: 8px; }
  .net-head .titles { flex: 1; min-width: 0; }
  .net-head .nm { font-size: 15.5px; font-weight: 700; display: flex; gap: 8px; align-items: center; flex-wrap: wrap; }
  .net-chips { display: flex; gap: 5px; flex-wrap: wrap; margin-top: 5px; }
  .net-chip { display: inline-flex; align-items: center; background: var(--surface-3, #16223a);
              border: 1px solid var(--border); color: var(--muted); border-radius: 999px;
              padding: 3px 9px; font-size: 11.5px; font-weight: 600; white-space: nowrap; }
  .net-chip.teal { background: var(--accent-soft); border-color: #164e48; color: var(--accent); }
  .net-chip.amber { background: var(--warn-bg); border-color: #5a4313; color: var(--warn-ink); }
  .net-dot { width: 9px; height: 9px; border-radius: 50%; flex: none; }
  .net-dot.ok { background: var(--accent); box-shadow: 0 0 8px rgba(45,212,191,.7); }
  .net-dot.warn { background: var(--warn-ink); box-shadow: 0 0 8px rgba(240,180,92,.6); }
  .net-score-big { text-align: right; flex: none; }
  .net-score-big .big { font-size: 20px; font-weight: 800; font-variant-numeric: tabular-nums; color: var(--accent-strong); }
  .net-score-big .lbl { font-size: 10.5px; color: var(--faint); text-transform: uppercase; letter-spacing: .5px; }
  .net-chevron { color: var(--faint); font-size: 13px; transition: transform .25s ease; flex: none; }
  .net-head[aria-expanded="true"] .net-chevron { transform: rotate(180deg); }
  .net-expand { display: grid; grid-template-rows: 0fr; transition: grid-template-rows .32s ease; }
  .net-expand.open { grid-template-rows: 1fr; }
  .net-expand > .net-expand-inner { overflow: hidden; min-height: 0; }
  .net-expand-inner > .net-body { padding-top: 14px; border-top: 1px solid var(--border-soft); margin-top: 12px; }
  .net-def-grid { display: grid; grid-template-columns: repeat(3, 1fr); gap: 12px; margin-bottom: 14px; }
  @media (max-width: 760px) { .net-def-grid { grid-template-columns: 1fr 1fr; } }
  .net-def-cell { background: var(--surface); border: 1px solid var(--border-soft); border-radius: 10px; padding: 10px 12px; }
  .net-def-cell .k { font-size: 10.5px; text-transform: uppercase; letter-spacing: .5px; color: var(--faint);
                     font-weight: 700; margin-bottom: 4px; }
  .net-def-cell .v { font-size: 13px; line-height: 1.45; }
  .net-def-cell .v .sub2 { color: var(--muted); font-size: 11.5px; }
  .net-mem-grid { display: grid; grid-template-columns: 1.15fr 1fr; gap: 14px; margin-top: 8px; }
  @media (max-width: 760px) { .net-mem-grid { grid-template-columns: 1fr; } }
  .net-foot { display: flex; gap: 10px; align-items: center; flex-wrap: wrap; margin-top: 14px; }
  /* The editor lives inside the expanded card now (no separate panel). */
  #net-editor-panel { border: 1px solid var(--accent); border-radius: 12px; padding: 14px 16px; margin: 14px 0 0; }
  #net-editor-panel .net-form { margin-top: 4px; }
  details.sec { border-bottom: 1px solid var(--border-soft); padding-bottom: 12px; margin-bottom: 12px; }
  details.sec:last-of-type { border-bottom: none; padding-bottom: 0; margin-bottom: 0; }
  details.sec summary { list-style: none; cursor: pointer; display: flex; align-items: center;
                        justify-content: space-between; gap: 12px; padding: 2px 0 8px; user-select: none; }
  details.sec summary::-webkit-details-marker { display: none; }
  details.sec .caret { color: var(--faint); font-size: 11px; transition: transform 0.15s; }
  details.sec:not([open]) .caret { transform: rotate(-90deg); }
  td.num, th.num { width: 34px; min-width: 34px; text-align: right; color: var(--accent); font-weight: 700;
                   font-family: ui-monospace, SFMono-Regular, Menlo, monospace; font-size: 11px; white-space: nowrap; }
  td.run { color: var(--muted); font-size: 11px; font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
           white-space: nowrap; }
  .final-line { background: var(--accent); color: var(--accent-ink); border-radius: 10px; padding: 10px 14px;
                font-size: 12px; margin-top: 10px; }
  .final-line .muted { color: rgba(4, 33, 29, 0.75); }
  .final-line strong { color: var(--accent-ink); font-weight: 800; }
  .row-actions button { margin-right: 6px; }
  #log { background: #060a12; color: var(--muted); border-radius: 8px; padding: 12px 16px; font-size: 11.5px;
         font-family: ui-monospace, SFMono-Regular, Menlo, monospace; white-space: pre-wrap;
         max-height: 180px; overflow: auto; }
  /* U3 tokens: metric strip, right rail, compact tables */
  .strip { display: flex; flex-wrap: wrap; background: var(--surface); border: 1px solid var(--border);
           border-radius: var(--radius); margin-bottom: 14px; overflow: hidden; }
  .strip .s { flex: 1 1 0; min-width: 132px; padding: 11px 14px; border-right: 1px solid var(--border-soft); }
  .strip .s:last-child { border-right: none; }
  .strip .v { font-size: 19px; font-weight: 700; letter-spacing: -0.4px; color: var(--accent);
              font-variant-numeric: tabular-nums; }
  .strip .v small { font-size: 11.5px; font-weight: 600; color: var(--muted); }
  .strip .k { font-size: 11px; color: var(--muted); margin-top: 1px; }
  .split { display: grid; grid-template-columns: minmax(0,1fr) 262px; gap: 14px; align-items: start; }
  @media (max-width: 1180px) { .split { grid-template-columns: minmax(0, 1fr); } }
  /* The decorative data footer overflows the topbar between 901–1150 px
     (measured: right edge 1129 at a 1100 px viewport). Hide it there. */
  @media (max-width: 1180px) { .tb-foot { display: none; } }
  .table-scroll { overflow-x: auto; min-width: 0; }
  /* Keep Add / LOB / Remove reachable on narrow screens instead of hiding
     them behind a horizontal scroll. */
  .table-scroll td.row-actions { position: sticky; right: 0;
                                 background: var(--surface); box-shadow: -8px 0 12px -8px rgba(0,0,0,.45);
                                 white-space: nowrap; }
  .rail { display: flex; flex-direction: column; gap: 12px; }
  .rail .panel { margin-bottom: 0; }
  .rail .panel h3 { font-size: 11.5px; font-weight: 700; letter-spacing: .4px; text-transform: uppercase;
                    color: var(--muted); margin: 0 0 8px; }
  .lines { display: flex; flex-direction: column; gap: 7px; }
  .line { display: flex; justify-content: space-between; gap: 10px; font-size: 12.5px; }
  .line b { font-variant-numeric: tabular-nums; }
  /* Roster row expansion (accordion, same pattern as Networks): the detail
     row carries the per-network breakdown the tooltips used to hold. */
  .row-toggle { border: 1px solid transparent; background: none; color: var(--faint);
                font-size: 12px; padding: 2px 5px; border-radius: 6px; vertical-align: middle; }
  .row-toggle:hover { border-color: var(--border); color: var(--accent-strong); background: var(--surface-2); }
  .row-toggle .chev { display: inline-block; transition: transform .2s ease; }
  .row-toggle[aria-expanded="true"] .chev { transform: rotate(180deg); }
  tr.roster-detail td { background: var(--surface); padding: 12px 14px 14px 34px; }
  tr.roster-detail:hover td { background: var(--surface); }
  .roster-detail-inner .payer-table { font-size: 12px; }
  .roster-detail-inner .payer-table th { padding-top: 2px; }
  /* Rail: one network per block, members coverage as a bar, not a sentence. */
  .rail .net-block { padding: 8px 0; border-bottom: 1px solid var(--border-soft); }
  .rail .net-block:last-of-type { border-bottom: none; }
  .rail .net-block .top { display: flex; justify-content: space-between; gap: 10px; font-size: 12.5px; }
  .rail .net-block .top b { font-variant-numeric: tabular-nums; }
  .rail .net-block .sub { font-size: 11.5px; color: var(--muted); margin-top: 2px; font-variant-numeric: tabular-nums; }
  .mini-bar { height: 6px; border-radius: 999px; background: var(--track, #1a2436); overflow: hidden; margin-top: 6px; }
  .mini-bar i { display: block; height: 100%; background: var(--accent); border-radius: 999px; }
  .mini-bar i.low { background: var(--warn-ink); }
  .lob-mix-row { margin-bottom: 10px; }
  .lob-mix-row .top { display: flex; justify-content: space-between; font-size: 12.5px; }
  .lob-mix-row .top b { font-variant-numeric: tabular-nums; }
  .hint { font-size: 11.5px; color: var(--faint); margin: 9px 0 0; line-height: 1.5; }
  .compact td { height: 32px; padding: 7px 14px 7px 0; }
  .compact th.num, .compact td.num { text-align: right; font-variant-numeric: tabular-nums; white-space: nowrap; }
  .compact td.nm { max-width: 250px; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
  /* Plan tables scroll inside their panel instead of widening the page;
     entity cells ellipsize (full identity stays in the title tooltip). */
  .table-scroll .plan-table { min-width: 560px; }
  .plan-table td.nm { max-width: 300px; }
  @media print {
    body { background: #fff; color: #000; }
    .topbar, .tb-foot, .provenance, button, .infobtn, .universe-toolbar,
    .status, .doc-tabs { display: none !important; }
    .panel, .payer-roster, .strip, .net-card, .rail .panel {
      background: #fff; color: #000; border-color: #999; }
    .strip .v, .strip .k, .muted, .hint, .sub { color: #000; }
    td, th { border-color: #999; }
    .table-scroll { overflow: visible; }
  }
  @media (max-width: 600px) {
    .main { padding: 12px; }
    .compact td.nm { max-width: 170px; }
    .universe-toolbar input, .universe-toolbar select { flex: 1 1 100%; min-width: 0; }
    .universe-toolbar input[type="search"] { flex: 1 1 100%; }
    .strip .s { min-width: 140px; }
  }
  .compact th { white-space: nowrap; }
  /* Numeric headers stay on one line (SERVICING / MEMBERS SERVED / SCORE GAIN
     wrapped into squeezed two-liners); the table scrolls horizontally if
     the columns outgrow the panel. */
  .compact td.num .muted { font-size: 11px; }
  .compact td.num { padding: 6px 8px; }
  .compact td .lob-badge { white-space: nowrap; display: inline-block; margin: 0 3px 2px 0; }
  .cnt { border-bottom: 1px dotted #33415a; cursor: help; white-space: nowrap; padding-left: 5px; }
  .tabs { display: flex; gap: 2px; border-bottom: 1px solid var(--border); margin-bottom: 12px; }
  .tabs button { background: none; color: var(--muted); border: none; border-bottom: 2px solid transparent;
                 padding: 7px 12px; font-size: 12px; font-weight: 600; }
  .tabs button:hover { background: none; color: var(--accent); }
  .tabs button.on { color: var(--accent); border-bottom-color: var(--accent); }
  .status { margin-left: auto; font-size: 11.5px; color: var(--muted); display: flex; gap: 8px;
            align-items: center; white-space: nowrap; }
  .status .dot { width: 7px; height: 7px; border-radius: 99px; background: #16a34a; display: inline-block; }
  .status b { font-size: 12px; font-weight: 700; letter-spacing: 0.2px; color: var(--ink); }
  .status .logline { max-width: 340px; overflow: hidden; text-overflow: ellipsis; }
  .status.busy .dot { background: #f0b45c; animation: statusPulse 1.1s ease-in-out infinite; }
  .status.busy b { color: var(--warn-ink); }
  .status.err .dot { background: #ef4444; }
  .status.err b { color: #f87171; }
  @keyframes statusPulse { 0%, 100% { opacity: 1; } 50% { opacity: 0.3; } }
  .infobtn { border: 1px solid var(--border); background: var(--surface-2); color: var(--faint);
             border-radius: 99px; width: 19px; height: 19px; padding: 0; font-size: 11px; line-height: 1;
             cursor: pointer; }
  .infobtn:hover { background: var(--surface-2); color: var(--accent); }
  .defline { font-size: 12.5px; color: var(--muted); margin: 2px 0 6px; }
  .scoreline { display: flex; gap: 16px; align-items: baseline; font-size: 12px; margin-top: 8px;
               padding-top: 8px; border-top: 1px dashed var(--border); color: var(--muted); flex-wrap: wrap; }
  .scoreline b { font-size: 15px; font-variant-numeric: tabular-nums; color: var(--ink); }
  .planbar { background: var(--accent-soft); color: var(--ink); border: 1px solid #164e48; border-radius: 8px;
             padding: 9px 13px; font-size: 12px; margin-top: 10px; }
  .planbar b { color: var(--accent); }
  /* A stale plan must not read as ordinary muted text next to an enabled
     Apply button — amber, semibold. */
  .stale-warn { color: var(--warn-ink); font-weight: 600; font-size: 12px; }
  /* network editor form */
  .radio-row { display: flex; align-items: center; gap: 7px; font-size: 12px; color: var(--ink); padding: 2px 0; }
  .radio-row input[type=number] { width: 62px; padding: 4px 6px; border: 1px solid var(--border);
              border-radius: 6px; font-size: 12px; background: var(--surface-2); color: var(--ink); }
  .radio-row input[type=number]:disabled { opacity: 0.45; }
  .radio-row input[type=radio] { accent-color: var(--accent); }
  /* form controls: one dark recipe for every un-styled input and select */
  input[type=number], input[type=text], input[type=search], select {
    background: var(--surface-2); color: var(--ink); border: 1px solid var(--border);
    border-radius: 8px; padding: 7px 9px; font-size: 12.5px; }
  select option { background: var(--surface); color: var(--ink); }
  .sel-group > label { display: block; font-size: 12px; font-weight: 600; color: var(--muted); margin-bottom: 7px; }
  /* Optimization control rows: one flex recipe, one numeric-input width. */
  .opt-controls { display: flex; gap: 12px; align-items: flex-end; flex-wrap: wrap; }
  .opt-controls .sel-group { margin: 0; }
  .opt-input { width: 96px; }
  .opt-controls select { width: 100%; }
  .sel-pills { display: flex; flex-wrap: wrap; gap: 5px; }
  .sel-actions { display: flex; flex-direction: column; gap: 6px; justify-content: center; }
  .sel-actions .btn { padding: 9px 18px; border-radius: 8px; border: none; background: var(--btn);
                      color: var(--btn-ink); font-size: 12.5px; font-weight: 600; cursor: pointer; white-space: nowrap; }
  .sel-actions .btn:disabled { opacity: 0.45; cursor: default; }
  .sel-actions .btn.ghost { background: var(--surface); color: var(--ink); border: 1px solid var(--border); }
  .net-form .sel-group input[type=text], .net-form .sel-group input[type=number] {
    background: var(--surface-2); color: var(--ink); border: 1px solid var(--border); border-radius: 8px;
    padding: 7px 9px; font-size: 12.5px; }
</style>
</head>
<body>
  <header class="topbar">
    <div class="tb-brand">
      <div class="brand-mark">R</div>
      <div><span class="tb-name">Roster Optimizer</span><span class="tb-sub">Payer network planning</span></div>
    </div>
    <nav class="tb-nav" aria-label="Views">
      <a class="nav-item active" data-view="roster" href="#" aria-current="page"><svg class="icon" width="16" height="16" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.5"><rect x="2.5" y="2.5" width="11" height="11" rx="2"/><path d="M5.5 6h5M5.5 8.5h5M5.5 11h3"/></svg>Roster</a>
      <a class="nav-item" data-view="networks" href="#"><svg class="icon" width="16" height="16" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.5"><circle cx="4" cy="4" r="2"/><circle cx="12" cy="5" r="2"/><circle cx="7" cy="12" r="2"/><path d="M5.6 5.2 10.4 10M6 3.6 10 4.4M4.6 5.8 6.4 10.2"/></svg>Networks</a>
      <a class="nav-item" data-view="optimization" href="#"><svg class="icon" width="16" height="16" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.5"><path d="M2.5 4.5h11M2.5 8h11M2.5 11.5h11"/><circle cx="6" cy="4.5" r="1.6"/><circle cx="10.5" cy="8" r="1.6"/><circle cx="5" cy="11.5" r="1.6"/></svg>Optimization</a>
      <a class="nav-item" data-view="universe" href="#"><svg class="icon" width="16" height="16" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.5"><circle cx="8" cy="8" r="5.5"/><path d="M2.5 8h11M8 2.5c-4 4-4 7 0 11 4-4 4-7 0-11"/></svg>Healthcare Universe</a>
      <a class="nav-item" data-view="docs" href="#"><svg class="icon" width="16" height="16" viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.5"><path d="M3 3.5h4.5a1.5 1.5 0 0 1 1.5 1.5v8a1.2 1.2 0 0 0-1.2-1.2H3zM13 3.5H9.5a1.5 1.5 0 0 0-1.5 1.5v8a1.2 1.2 0 0 1 1.2-1.2H13z"/></svg>Documentation</a>
    </nav>
    <div class="tb-foot" title=""></div>
  </header>

  <main class="main">
  <div class="main-head">
    <h1 id="view-title">Roster</h1>
    <p class="sub" id="view-subtitle">Payer-level master roster · contracted entities × LOBs</p>
    <div class="status" id="app-status"></div>
  </div>
  <p class="provenance" id="provenance"></p>

  <div class="view active" data-view="roster">
  <div class="strip" id="payer-strip"></div>
  <div class="split">
    <div class="payer-roster" id="payer-roster" style="margin-bottom:0">
      <h2 class="panel-title">Payer roster <span class="muted" id="payer-count"></span>
        <button class="small ghost" id="payer-export" title="Download the contracted roster as CSV">Export CSV</button>
        <button type="button" class="infobtn" aria-label="About the payer roster" title="Every contracted entity across the payer, tagged with line of business. Geography and specialty scope live on the network, not here.">i</button>
      </h2>
      <div class="table-scroll">
      <table class="payer-table compact" id="payer-table">
        <thead><tr><th>Entity</th><th>LOB</th>
          <th class="num" title="records inside a network this entity belongs to that sit within the radius in force of at least one member of that network; union across networks, deduplicated">Servicing</th>
          <th class="num" title="distinct members of those networks within that radius of at least one of this entity's records">Members served</th>
          <th>Specialties</th><th>Counties</th><th>Network</th><th></th></tr></thead>
        <tbody id="payer-rows"></tbody>
      </table>
      </div>
      <div class="onboarding" id="payer-empty">
        <p class="onboarding-title">No entities contracted yet — start here</p>
        <div class="onboarding-steps">
          <div class="ob-step"><span class="ob-num">1</span>
            <div><strong>Define a network</strong><p>Geography, specialties, radius rule and objective — scoring runs per network.</p>
            <a class="small ghost" href="#networks">Open Networks</a></div></div>
          <div class="ob-step"><span class="ob-num">2</span>
            <div><strong>Contract entities</strong><p>Add from the Healthcare Universe, or let a suite optimization propose them.</p>
            <a class="small ghost" href="#universe">Browse the Universe</a></div></div>
          <div class="ob-step"><span class="ob-num">3</span>
            <div><strong>Optimize &amp; apply</strong><p>Run a plan, review the ordered moves, then Apply — nothing writes until you do.</p>
            <a class="small ghost" href="#optimization">Open Optimization</a></div></div>
        </div>
      </div>
      <p class="hint" id="payer-hint">Click a row&rsquo;s chevron for the per-network breakdown. <strong>Servicing providers</strong> counts records inside a network the entity belongs to that reach at least one of that network's members within its radius; <strong>Members served</strong> counts the members reached — that is the number that shows a real gap. A network name followed by <em>?</em> reaches the entity but the entity is not in it.</p>
    </div>
    <div class="rail" id="roster-rail"></div>
  </div>
  </div><!-- /view[roster] -->

  <div class="view" data-view="networks">
    <div class="panel">
      <h2 class="panel-title" style="display:flex;align-items:center;gap:10px">Networks
        <button class="small" id="net-new">+ New network</button>
        <button class="small ghost" id="net-export" title="Download all network definitions and stored scores as CSV">Export CSV</button>
        <button type="button" class="infobtn" aria-label="About networks" title="A network is a stored definition — geography, specialties, LOBs, the radius rule in force, objective weights, network weight. Its score is computed once and stored; it is re-computed when the entities in the network change, not on every page load.">i</button></h2>
      <div id="net-suite-summary" style="margin-bottom:12px"></div>
      <div id="net-empty" class="muted">No networks yet — use <b>+ New network</b> above to define the first one (geography, specialties, radius rule, objective). Networks are the app's scope: scoring and optimization run over them.</div>
      <div id="net-list"></div>
    </div>

    <!-- Editor home: the panel is DOM-moved into the expanded card it edits
         (openNetEditor / mountNetEditor) and returned here when closed, so its
         one-time listeners survive the move. It is never shown in place. -->
    <div id="net-editor-home">
    <div class="panel" id="net-editor-panel" style="display:none">
      <h2 class="panel-title" id="net-editor-title">New network</h2>
      <div class="net-form">
        <div class="sel-group" style="margin-bottom:10px">
          <label>Name</label>
          <input type="text" id="net-name" aria-label="Network name" placeholder="e.g. SE Michigan — Commercial" size="34">
        </div>
        <div class="sel-group" style="margin-bottom:10px">
          <label>States <span class="muted">type + Enter to add · click a chip to remove</span></label>
          <input type="text" id="net-state-input" list="net-state-list" aria-label="Add state" placeholder="add state…" autocomplete="off" size="14">
          <datalist id="net-state-list"></datalist>
          <div id="net-state-chips" style="margin-top:5px"></div>
        </div>
        <div class="sel-group" style="margin-bottom:10px">
          <label>Counties <span class="muted">type + Enter to add · click a chip to remove · none selected = all in state</span></label>
          <input type="text" id="net-county-input" list="net-county-list" aria-label="Add county" placeholder="add county…" autocomplete="off" size="22">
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
            <input type="number" id="net-radius-miles" aria-label="Global radius in miles" min="1" max="100" step="1" value="15"> mi</label>
          <label class="radio-row"><input type="radio" name="net-radius-mode" value="county_type"> County-type radii — one editable value per county type</label>
          <div id="net-radii-grid" style="display:none;margin:4px 0 2px 18px"></div>
        </div>
        <div class="sel-group" style="margin-bottom:10px">
          <label>Objective — adequacy + access weights must sum to 1 <span class="muted">(stored, not yet scored)</span></label>
          <div id="net-weights"></div>
        </div>
        <div class="sel-group" style="margin-bottom:10px">
          <label>Network weight <span class="muted" title="How much this network counts in the objective across all your networks — its share of the collective optimization once the roster optimizer scores the whole suite together. Higher weight = more influence; equal weights = all networks matter equally.">ℹ relative importance in the all-networks objective (used by the collective optimizer)</span></label>
          <input type="number" id="net-suite-weight" aria-label="Network weight" min="0" max="10" step="0.1" value="1" size="4">
        </div>
        <div class="sel-actions" style="margin-top:12px">
          <button id="net-save" class="btn">Save network</button>
          <button id="net-cancel" class="btn ghost">Cancel</button>
        </div>
      </div>
    </div>
    </div><!-- /net-editor-home -->

  </div><!-- /view[networks] -->

  <div class="view" data-view="optimization">
    <div class="panel">
      <h2 class="panel-title">Suite optimization</h2>
      <p class="sub" style="margin:8px 0 16px">Optimize the whole suite at once. Each round proposes one
      contract — the entity with the largest net gain (score gain − contract cost) — and re-derives every
      network's membership. Costs live on the objective scale, so a contract only enters the plan when its
      gain beats its cost. The plan builds itself in this panel while the search runs; the search writes
      nothing. Review the plan, then apply: applying is the step that writes the contracts and the
      membership, and rescores each network. Until you apply, nothing changes.</p>
      <div class="opt-controls">
        <div class="sel-group">
          <label>Contract cost</label>
          <input type="number" id="suite-cost" class="opt-input" aria-label="Contract cost" min="0" step="0.01" value="0.01">
        </div>
        <div class="sel-group">
          <label>Extend cost</label>
          <input type="number" id="suite-extend-cost" class="opt-input" aria-label="Extend cost" min="0" step="0.001" value="0.005" title="Cost of amending an existing contract into a new LoB — capped at the contract cost">
        </div>
        <div class="sel-group">
          <label>Rounds</label>
          <input type="number" id="suite-rounds" class="opt-input" aria-label="Rounds" min="1" max="200" value="20" title="Max contracts proposed per run — restart, or continue from the plan on the panel">
        </div>
        <button id="suite-run" class="btn" style="margin-bottom:2px">Optimize suite</button>
        <button id="suite-continue" class="btn" style="margin-bottom:2px" disabled
                title="Live once a plan with moves is on the panel: search the Rounds count more proposed contracts from it">Continue plan</button>
      </div>
      <div id="suite-status" class="muted" style="font-size:12.5px; margin:12px 0 0"></div>
      <div id="suite-plan"></div>
    </div>

    <div class="panel">
      <h2 class="panel-title">Network membership optimization</h2>
      <p class="sub" style="margin:8px 0 16px">The membership search picks a network's entities from
      the contracted roster — those holding the network's target LOBs — ordered by each add's weighted
      gain under the network's own objective. Review the plan, then apply it: applying writes the
      membership and rescores the network. Nothing runs by itself.</p>
      <div class="opt-controls">
        <div class="sel-group" style="flex:1; min-width:240px">
          <label>Network</label>
          <select id="optnet-select" aria-label="Network"></select>
        </div>
        <button id="optnet-run" class="btn" style="margin-bottom:2px">Optimize membership</button>
      </div>
      <div id="optnet-status" class="muted" style="font-size:12.5px; margin:12px 0 0"></div>
      <div id="optnet-plan"></div>
    </div>
  </div><!-- /view[optimization] -->

  <div class="view" data-view="universe">

    <div class="strip" id="universe-strip"></div>
    <div class="payer-roster" id="universe-panel" style="margin-bottom:0">
      <h2 class="panel-title">Healthcare Universe <span class="muted" id="universe-count"></span>
        <button type="button" class="infobtn" aria-label="About the Healthcare Universe" title="Every entity nationwide, independent of the geography scope — the scope only drives live scoring. LOB tags are contract-level and live on the roster, so the universe shows none. Add contracts an entity to the payer roster; out-of-scope entities go live in the engine the moment a geography covers them.">i</button>
      </h2>
      <div class="universe-toolbar" id="universe-toolbar">
        <div class="uni-filters">
          <input type="search" id="uni-q" aria-label="Search entity name (filters as you type)" placeholder="Search entity name…">
          <select id="uni-state" aria-label="State"><option value="">All states</option></select>
          <select id="uni-specialty" aria-label="Specialty"><option value="">All specialties</option></select>
          <select id="uni-sort" aria-label="Sort order" title="Order of the list">
            <option value="providers">Most providers</option>
            <option value="providers_asc">Fewest providers</option>
            <option value="name">Name A–Z</option>
          </select>
          <input type="search" id="uni-county" list="uni-county-list" aria-label="County" placeholder="County (e.g. wayne)…">
          <datalist id="uni-county-list"></datalist>
          <button class="small ghost" id="uni-reset">Reset</button>
        </div>
        <div class="uni-pager" aria-label="Pagination">
          <span class="pager-info" id="uni-page-info"></span>
          <button class="small ghost" id="uni-prev">‹ Prev</button>
          <button class="small ghost" id="uni-next">Next ›</button>
        </div>
      </div>
      <div class="table-scroll">
      <table class="payer-table compact" id="universe-table">
        <thead><tr><th>Entity</th><th class="num">Providers</th>
          <th>Specialties</th><th>Counties</th><th>States</th><th></th></tr></thead>
        <tbody id="universe-rows"></tbody>
      </table>
      </div>
      <div class="muted" id="universe-empty" style="padding: 8px 0;">— empty —</div>
    </div>
  </div><!-- /view[universe] -->

  <div class="view" data-view="docs">
    <div class="doc-tabs" id="doc-tabs"></div>
    <div id="doc-body" style="margin-top:14px"></div>
  </div><!-- /view[docs] -->

  </main><!-- /main -->

<script>
const state = { distance_weight: 0, weights: {}, county_type_radii: {}, providers: 0, members: 0, log: '', provenance: null, scope: null, payer_roster: [], payer_rollup: null, universe_rows: [], universe_total: 0, universe_offset: 0, universe_limit: 50, universe_q: '', universe_state: '', universe_specialty: '', universe_county: '', universe_rollup: null, universe_sort: 'providers', networks: [] };
let lobEdit = null;  // { entity, lobs } — inline LOB editor on the Roster page
function pct(x) { return (x === null || x === undefined) ? '—' : Number(x).toFixed(2) + '%'; }
function esc(s) { return String(s).replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;'); }
// ── Display casing ──────────────────────────────────────────────────────
// Stored values are machine-cased (entities ALL-CAPS from CMS or lowercase
// engine identities, states/counties/specialties/LOBs lowercase or
// snake_case). Every view must go through these formatters so the same
// record reads the same everywhere; raw values stay in data attributes,
// tooltips, and API payloads. Rules: states UPPER, counties and LOBs
// Title Case, specialties Title Case from snake_case, entities Title Case
// with short all-caps acronyms (NHPP, LLC, PC) preserved and small words
// ("of", "the", "and") lowered mid-name.
const _SMALL_WORDS = new Set(['of', 'the', 'and', 'for', 'in', 'on', 'at', 'to', 'a', 'an', 'by', '&']);
const _ENTITY_ACRONYMS = new Set(['llc', 'pc', 'pa', 'pllc', 'md', 'do', 'nhpp', 'ekg', 'nyu']);
function _titleWord(w, isFirst, wasAllCaps) {
  const lower = w.toLowerCase();
  if (_ENTITY_ACRONYMS.has(lower)) return lower.toUpperCase();
  if (!isFirst && _SMALL_WORDS.has(lower)) return lower;
  return lower.charAt(0).toUpperCase() + lower.slice(1);
}
function _titleCaseWords(s) {
  // Split on whitespace / hyphens, keeping separators, so "system-ekg"
  // becomes "System-EKG" rather than one lump word.
  return String(s).split(/([\\s-]+)/).map((part, i) =>
    /[\\s-]/.test(part) ? part
      : _titleWord(part, i === 0, /^[A-Z0-9]+$/.test(part))).join('');
}
// Plan tables carry engine identities ("name (organization-123…)") in lower
// case; CMS names arrive ALL-CAPS. Display the bare name title-cased and
// keep the full identity in the title tooltip — the suffix is
// disambiguation, not a name. Already mixed-case names pass through.
function entityName(n) {
  const bare = String(n).replace(/ \\(organization-\\d+\\)$/i, '');
  if (/[a-z]/.test(bare) && /[A-Z]/.test(bare)) return bare;
  return _titleCaseWords(bare);
}
function entityNameHtml(n) { return `<span title="${esc(n)}">${esc(entityName(n))}</span>`; }
function stateName(s) { return String(s).toUpperCase(); }
function countyName(c) { return _titleCaseWords(String(c)); }
function specialtyName(s) {
  return String(s).split('_').map(w => w.charAt(0).toUpperCase() + w.slice(1)).join(' ');
}
function lobName(l) { return _titleCaseWords(String(l)); }
// Specialties cell: first specialty name + "+N" for the rest, full list in
// the tooltip. A bare count ("8") says nothing; the name does.
function specCellHtml(specs) {
  const list = specs || [];
  if (!list.length) return '<span class="muted">—</span>';
  const label = specialtyName(list[0]) + (list.length > 1 ? ` +${list.length - 1}` : '');
  return `<span class="cnt" title="${esc(list.map(specialtyName).join(' · '))}">${esc(label)}</span>`;
}
// Back-compat aliases for the old plan-only names.
const planName = entityName;
const planNameHtml = entityNameHtml;

// Download a rendered table as CSV (roster, plans, network list).
function downloadCsv(filename, rows) {
  const cell = v => {
    const s = String(v ?? '');
    return /[",\\n]/.test(s) ? '"' + s.replace(/"/g, '""') + '"' : s;
  };
  const csv = rows.map(r => r.map(cell).join(',')).join('\\n');
  const a = document.createElement('a');
  a.href = URL.createObjectURL(new Blob([csv], { type: 'text/csv' }));
  a.download = filename;
  document.body.appendChild(a); a.click(); a.remove();
  setTimeout(() => URL.revokeObjectURL(a.href), 1000);
}

// Undo toast: reversible actions (un-contract) run immediately and offer
// Undo for 6 s, instead of a blocking confirm. Irreversible actions
// (delete network) keep the confirm.
let undoTimer = null;
function showUndoToast(message, undoFn) {
  const old = document.querySelector('.undo-toast'); if (old) old.remove();
  clearTimeout(undoTimer);
  const el = document.createElement('div');
  el.className = 'undo-toast'; el.setAttribute('role', 'status');
  el.innerHTML = `<span>${esc(message)}</span> <button type="button" class="small">Undo</button>` +
    ` <button type="button" class="small ghost" aria-label="Dismiss notification">×</button>`;
  document.body.appendChild(el);
  const dismiss = () => { el.remove(); clearTimeout(undoTimer); };
  const [undoBtn, dismissBtn] = el.querySelectorAll('button');
  undoBtn.addEventListener('click', async () => { dismiss(); await undoFn(); });
  dismissBtn.addEventListener('click', dismiss);
  undoTimer = setTimeout(dismiss, 6000);
}
async function undoUncontract(entity, lobs) {
  const data = await api('/api/add_roster', { entity });
  if (!data.error && lobs && lobs.length) {
    await api('/api/set_lobs', { entity, lobs });
  }
  applyState(data);
  fetchUniverse(false);
}

const VIEW_TITLES = { roster: 'Roster', networks: 'Networks', optimization: 'Optimization', universe: 'Healthcare Universe', docs: 'Documentation' };
const VIEW_SUBS = {
  roster: 'Payer-level master roster · contracted entities × LOBs',
  networks: 'Network definitions — each with its own geography, specialties, radius rule and objective',
  optimization: 'Suite + per-network optimization — run a search, review the plan, then apply it',
  universe: 'The full available universe — every entity the payer could contract from',
  docs: 'How this system is built — diagrams first',
};

// Learning-page mount state lives up here: applyHash() runs during the
// initial script evaluation, before the mountLearn() block below.
let learnMounted = false;
const learnTimers = new Set();
const LEARN_SOURCES = {
  tour: 'docs/learning/engine_tour.html',
  search: 'docs/learning/search_strategy.html',
  parallel: 'docs/learning/parallel_sections.html',
};
const LEARN_ROUTES = {
  tour: '/assets/engine-tour',
  search: '/assets/search-strategy',
  parallel: '/assets/parallel-sections',
};

function showView(name) {
  if (name !== 'docs') clearLearn();
  document.querySelectorAll('.nav-item').forEach(el => {
    const on = el.dataset.view === name;
    el.classList.toggle('active', on);
    if (on) el.setAttribute('aria-current', 'page');
    else el.removeAttribute('aria-current');
  });
  document.querySelectorAll('.view').forEach(el => {
    el.classList.toggle('active', el.dataset.view === name);
  });
  const title = document.getElementById('view-title');
  if (title) title.textContent = VIEW_TITLES[name] || 'Roster';
  const sub = document.getElementById('view-subtitle');
  if (sub) sub.textContent = VIEW_SUBS[name] || '';
}

document.querySelectorAll('.nav-item').forEach(el => {
  el.addEventListener('click', (e) => {
    e.preventDefault();
    // Route through the hash so back/forward and shared links work: the
    // hashchange handler below is the single place that applies a route.
    if (location.hash !== '#' + el.dataset.view) location.hash = el.dataset.view;
    else showView(el.dataset.view);
  });
});

// Deep link: /#docs, /#roster, /#universe … — applied on load AND on every
// hash change (back/forward, pasted link, hand-edited hash). A second
// segment picks a Documentation sub-tab (#docs/scoring) or, on #networks,
// that network's membership panel.
function applyHash() {
  const parts = (location.hash || '').replace(/^#/, '').split('/');
  const want = parts[0];
  if (!want || !VIEW_TITLES[want]) return;
  showView(want);
  if (want === 'docs') {
    const tab = (parts[1] || '').replace(/[^a-z]/g, '');
    // Deferred to DOMContentLoaded / hashchange, so DOC_TABS below exists.
    if (DOC_TABS.some(t => t.id === tab)) docTab = tab;
    renderDocs();
  }
  // A second segment on #networks expands that network's card, once the
  // async network list has actually rendered (/api/networks takes a couple
  // of seconds).
  if (want === 'networks' && parts[1]) {
    let tries = 0;
    const open = () => {
      const head = document.querySelector('.net-head[data-toggle="' + parts[1] + '"]');
      if (head) { if (head.getAttribute('aria-expanded') !== 'true') head.click(); return; }
      if (++tries < 40) setTimeout(open, 250);
    };
    open();
  }
}
window.addEventListener('hashchange', applyHash);
if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', applyHash);
else applyHash();

// ---- Documentation sub-tabs -------------------------------------------------
// To add a section: append one entry to DOC_TABS and write its render fn.
const DOC_TABS = [
  { id: 'motivations', label: 'Motivations',   render: renderDocMotivations },
  { id: 'hardware',  label: 'Hardware Stack',  render: renderDocHardware },
  { id: 'datalayer', label: 'Data Layer',      render: renderDocDataLayer },
  { id: 'scoring',   label: 'Scoring Engine',  render: renderDocScoring },
  { id: 'search',    label: 'Search Strategy', render: renderDocSearch },
  { id: 'tour',      label: 'Engine Tour',     render: renderDocTour },
  { id: 'parallel',  label: 'Parallel Sections', render: renderDocParallel },
  { id: 'agenda',    label: 'Demo Agenda',     render: renderDocAgenda },
];
// The Motivations page is the first page of the section and the default selection.
let docTab = 'motivations';

function renderDocs() {
  clearLearn();
  const bar = document.getElementById('doc-tabs');
  const body = document.getElementById('doc-body');
  if (!bar || !body) return;
  // Deep link: /#docs/<tab id> — motivations · scoring · search · hardware ·
  // datalayer · tour · parallel. The hash is kept (not stripped) so the tab
  // survives reloads and back/forward; applyHash re-renders on hashchange.
  const parts = (location.hash || '').split('/');
  if (parts[0] === '#docs' && parts[1]) {
    const tab = parts[1].replace(/[^a-z]/g, '');
    if (DOC_TABS.some(t => t.id === tab)) docTab = tab;
  }
  bar.innerHTML = '';
  for (const t of DOC_TABS) {
    const b = document.createElement('div');
    b.className = 'doc-tab' + (t.id === docTab ? ' on' : '');
    b.textContent = t.label;
    b.addEventListener('click', () => {
      docTab = t.id;
      history.pushState(null, '', '#docs/' + t.id);
      renderDocs();
    });
    bar.appendChild(b);
  }
  body.innerHTML = (DOC_TABS.find(t => t.id === docTab) || DOC_TABS[0]).render();
  if (docTab === 'motivations') wireDocMotivations();
  if (docTab === 'datalayer') fillDataLayerCounts();
  if (docTab === 'agenda') mountAgenda();
  if (LEARN_SOURCES[docTab]) mountLearn(docTab);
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


function renderDocMotivations() {
  // The three founding motivations as a pipeline: each drives one project
  // decision. Added 2026-12-18 as the first page of the Documentation section.
  const ACC = ['#e8590c', '#7048e8', '#0e7a6f'];  // hardware · optimization · roster
  const T_EYE_C = (c) => `font-size:10.5px;font-weight:700;fill:${c};letter-spacing:0.08em`;
  const badge = (cx, cy, n, c) =>
    `<circle cx="${cx}" cy="${cy}" r="15" fill="${c}"/>` +
    `<text x="${cx}" y="${cy + 4}" text-anchor="middle" style="font-size:12px;font-weight:700;fill:#fff">${n}</text>`;
  const chip = (x, y, c) =>
    `<g stroke="${c}" stroke-width="2" fill="none" stroke-linecap="round" transform="translate(${x},${y})">` +
    `<rect x="10" y="10" width="28" height="28" rx="4"/>` +
    `<rect x="18" y="18" width="12" height="12" rx="2" fill="${c}" fill-opacity="0.25" stroke="none"/>` +
    `<line x1="16" y1="4" x2="16" y2="10"/><line x1="24" y1="4" x2="24" y2="10"/><line x1="32" y1="4" x2="32" y2="10"/>` +
    `<line x1="16" y1="38" x2="16" y2="44"/><line x1="24" y1="38" x2="24" y2="44"/><line x1="32" y1="38" x2="32" y2="44"/>` +
    `<line x1="4" y1="16" x2="10" y2="16"/><line x1="4" y1="24" x2="10" y2="24"/><line x1="4" y1="32" x2="10" y2="32"/>` +
    `<line x1="38" y1="16" x2="44" y2="16"/><line x1="38" y1="24" x2="44" y2="24"/><line x1="38" y1="32" x2="44" y2="32"/></g>`;
  const grid = (x, y, c) => {
    const hollow = [[0, 0], [48, 0], [64, 0], [0, 16], [64, 16], [0, 32], [16, 32], [48, 32], [64, 32]];
    const filled = [[16, 0], [32, 0], [16, 16], [32, 16], [48, 16], [32, 32]];
    return `<g transform="translate(${x},${y})">` +
      hollow.map(([a, b]) => `<circle cx="${a}" cy="${b}" r="4" fill="none" stroke="#c3d2ce" stroke-width="1.5"/>`).join('') +
      filled.map(([a, b]) => `<circle cx="${a}" cy="${b}" r="4" fill="${c}"/>`).join('') + `</g>`;
  };
  const fan = (x, y, c) =>
    `<g transform="translate(${x},${y})">` +
    `<rect x="0" y="0" width="120" height="10" rx="3" fill="${c}"/>` +
    `<line x1="20" y1="10" x2="20" y2="24" stroke="#5c6b6a" stroke-width="1.5"/>` +
    `<line x1="60" y1="10" x2="60" y2="24" stroke="#5c6b6a" stroke-width="1.5"/>` +
    `<line x1="100" y1="10" x2="100" y2="24" stroke="#5c6b6a" stroke-width="1.5"/>` +
    `<rect x="8" y="24" width="28" height="18" rx="3" fill="${c}" fill-opacity="0.5"/>` +
    `<rect x="46" y="24" width="28" height="18" rx="3" fill="${c}" fill-opacity="0.8"/>` +
    `<rect x="84" y="24" width="28" height="18" rx="3" fill="${c}" fill-opacity="0.5"/></g>`;
  const svg = `<svg viewBox="0 0 960 390" role="img" aria-label="Three motivations pipeline">${SVG_DEFS}
    ${svgArrow(308, 210, 330, 210)}
    ${svgArrow(628, 210, 650, 210)}
    ${svgCard(16, 70, 292, 280)}
    ${badge(46, 104, 1, ACC[0])}
    ${svgText(70, 109, 'WHY THE STACK', T_EYE_C(ACC[0]))}
    ${svgText(40, 150, 'Passion for PC Hardware', T_TITLE)}
    ${chip(138, 178, ACC[0])}
    ${svgText(40, 266, 'The build is part of the project.', T_SUB)}
    ${svgText(40, 284, 'Native engine · bitsets · GPU R&amp;D', T_SUB)}
    ${svgCard(336, 70, 292, 280)}
    ${badge(366, 104, 2, ACC[1])}
    ${svgText(390, 109, 'WHY THE ALGORITHM', T_EYE_C(ACC[1]))}
    ${svgText(360, 146, 'Healthcare network management is a', T_SUB)}
    ${svgText(360, 170, 'discrete optimization problem', T_TITLE)}
    ${grid(450, 196, ACC[1])}
    ${svgText(360, 268, 'The search picks the entities that', T_SUB)}
    ${svgText(360, 286, 'maximize coverage across networks.', T_SUB)}
    ${svgCard(656, 70, 292, 280)}
    ${badge(686, 104, 3, ACC[2])}
    ${svgText(710, 109, 'WHY THE ARCHITECTURE', T_EYE_C(ACC[2]))}
    ${svgText(680, 146, 'One master set for all networks', T_SUB)}
    ${svgText(680, 170, 'Roster-level optimization', T_TITLE)}
    ${fan(742, 188, ACC[2])}
    ${svgText(680, 268, 'Contract once; networks arrange it.', T_SUB)}
    ${svgText(680, 286, 'No separate searches per network.', T_SUB)}
  </svg>`;
  const note = `<div class="doc-note">Three founding motivations, each mapped to the decision it drives: the hardware stack, the search algorithm, and the roster-first architecture.</div>`;

  // ---- Background & Motivation, integrated inline (2026-12-26) ----------
  // One page, like the other inline tabs (Hardware, Data Layer, Scoring):
  // the QES-vs-app story renders here as native SVG + wired controls, not
  // as an embedded asset. Helpers reuse svgText/svgCard/svgArrow above.
  const EYE_T = 'font-size:11px;font-weight:700;fill:#0e7a6f;letter-spacing:0.08em';
  const EYE_A = 'font-size:11px;font-weight:700;fill:#b45309;letter-spacing:0.08em';
  const BT = 'font-size:13.5px;font-weight:700;fill:#0b5d54';
  const BB = 'font-size:12px;fill:#31423f';
  const BS = 'font-size:11.5px;fill:#5c6b6a';
  const BL = 'font-size:11.5px;font-weight:600;fill:#0e7a6f';
  const BW = 'font-size:13.5px;font-weight:700;fill:#ffffff';
  const BW12 = 'font-size:12px;font-weight:700;fill:#ffffff';
  const bBox = (x, y, w, h, fill, stroke) =>
    `<rect x="${x}" y="${y}" width="${w}" height="${h}" rx="10" fill="${fill}" stroke="${stroke || '#dfe7e5'}" stroke-width="1.5"/>`;
  const bmH2 = (n, t) => `<h2 class="bm-h2"><span class="num">${n}</span> ${t}</h2>`;

  // 01 · The shared stock QES does not have.
  let s1 = bmH2('01', 'The shared stock QES does not have');
  let g1 = svgText(24, 32, 'QES — THE NETWORK IS THE WORLD', EYE_A)
         + svgText(500, 32, 'THIS APP — THE ROSTER IS THE STOCK', EYE_T);
  for (let i = 1; i <= 5; i++) {
    const y = 52 + (i - 1) * 46;
    g1 += bBox(24, y, 220, 38, '#ffffff', '#e3b27a')
        + svgText(38, y + 24, `Network ${i} — score it alone`, BB)
        + svgText(264, y + 24, 'Health System X', 'font-size:12px;font-weight:600;fill:#b45309');
  }
  g1 += svgText(24, 312, 'Same entity, five decisions. Cost is paid five times in the head — never once in the model.', BS)
      + bBox(500, 52, 200, 52, '#31423f', '#31423f')
      + svgText(516, 74, 'Healthcare Universe', BW12)
      + svgText(516, 92, '264,731 entities · CMS NPD', 'font-size:11.5px;fill:#a9bcb8')
      + svgArrow(600, 104, 600, 128)
      + bBox(500, 132, 200, 62, '#0e7a6f', '#0e7a6f')
      + svgText(516, 160, 'ROSTER — master stock', BW)
      + svgText(516, 180, 'contracted (entity, LoB) pairs', 'font-size:11.5px;fill:#d7f0ec')
      + bBox(500, 218, 136, 38, '#ffffff') + svgText(514, 242, 'Network A', BB)
      + bBox(648, 218, 136, 38, '#ffffff') + svgText(662, 242, 'Network B', BB)
      + bBox(796, 218, 136, 38, '#ffffff') + svgText(810, 242, 'Network C', BB)
      + svgArrow(560, 194, 568, 214) + svgArrow(600, 194, 716, 214) + svgArrow(640, 194, 864, 214)
      + bBox(500, 282, 432, 38, '#ffffff')
      + svgText(516, 306, 'Collective objective = weighted average − contract costs', 'font-size:12px;font-weight:700;fill:#0b5d54');
  s1 += `<div class="doc-fig"><h3>One entity, five decisions — or one contract, many networks</h3>
    <svg viewBox="0 0 960 340" role="img" aria-label="QES isolated networks versus the roster stock">${SVG_DEFS}${g1}</svg>
    <p class="bm-p">The roster is the payer-level master set of contracted <b>(entity, LoB)</b> pairs. A network draws from that stock.
    Per-network scores remain. They act as evidence, not as the goal.</p></div>`;

  // 02 · Try the collective objective (wired by wireDocMotivations()).
  const s2 = bmH2('02', 'Try the collective objective')
    + `<div class="doc-fig"><h3>One contract, three networks — cost it once</h3>
    <div class="bm-tiles">
      <div class="bm-tile"><span class="bm-k">Try it</span><h4>Contract, then extend</h4>
        <p style="margin-bottom:10px">Fresh contract costs <b>1.0</b> — once, not per network. An extension into a second LoB costs <b>0.5</b>.</p>
        <button class="bm-act" id="bm-contractBtn">Contract Health System X · commercial</button>
        <button class="bm-act" id="bm-extendBtn" disabled style="margin-top:8px">Extend X · + Medicaid (0.5)</button>
        <button class="bm-act ghost" id="bm-resetBtn" style="margin-top:8px">Reset</button>
        <p class="bm-caption" id="bm-contractOut" style="margin-top:10px">No contract yet. Networks A, B, C sit at their starting scores.</p></div>
      <div class="bm-tile"><span class="bm-k">Network scores</span><h4>Shared value becomes visible</h4>
        <p style="margin:10px 0">A: <span class="bm-big" id="bm-sA">52</span> &nbsp; B: <span class="bm-big" id="bm-sB">47</span> &nbsp; C: <span class="bm-big" id="bm-sC">61</span></p>
        <p class="bm-caption">In QES, each page improves — or not — on its own. Here one move lifts the suite. Without costs, more is always better and a narrow network can never win. Costs make narrow a decision.</p></div>
      <div class="bm-tile"><span class="bm-k">Cost ledger</span><h4>Cost lives at the contract layer</h4>
        <p style="margin:10px 0">Total cost: <span class="bm-big" id="bm-costTotal">0.0</span></p>
        <p class="bm-caption" id="bm-costLog">Membership itself is free. The cost attaches to the contract, where it belongs.</p></div>
    </div></div>`;

  // 03 · Two mornings, one loop (same four boxes in both toggle states).
  const loopBox = (x, title, sub, fill, stroke, tStyle, sStyle) =>
    bBox(x, 64, 212, 64, fill, stroke) + svgText(x + 16, 92, title, tStyle) + svgText(x + 16, 112, sub, sStyle);
  const gApp = loopBox(24, 'Universe', '264,731 entities', '#ffffff', '#dfe7e5', BT, BS)
    + loopBox(256, 'ROSTER (stock)', '(entity, LoB) contracts', '#0e7a6f', '#0e7a6f', BW, 'font-size:11.5px;fill:#d7f0ec')
    + loopBox(488, 'Optimizer proposes', 'ordered plan · steepest ascent', '#ffffff', '#dfe7e5', BT, BS)
    + loopBox(720, 'Human applies', 'one transaction', '#31423f', '#31423f', BW, 'font-size:11.5px;fill:#a9bcb8')
    + svgArrow(236, 96, 252, 96) + svgArrow(468, 96, 484, 96) + svgArrow(700, 96, 716, 96)
    + `<path d="M826,128 C826,196 362,196 362,130" fill="none" stroke="#0e7a6f" stroke-width="1.5" stroke-dasharray="5 4" marker-end="url(#docArrow)"/>`
    + svgText(362, 216, 'SQLite is the only truth → rescore → next decision', BL)
    + bBox(24, 238, 908, 36, '#fff7ed', '#e3b27a')
    + svgText(40, 260, 'Real-world delay the app does not model yet: contracting takes months.', 'font-size:12px;fill:#b45309');
  const gQes = loopBox(24, 'Open Network 1', 'Tweak its score', '#ffffff', '#e3b27a', 'font-size:13.5px;font-weight:700;fill:#b45309', BS)
    + loopBox(256, 'Open Network 2', 'Start again', '#ffffff', '#e3b27a', 'font-size:13.5px;font-weight:700;fill:#b45309', BS)
    + loopBox(488, 'Open Network 3', 'Start again', '#ffffff', '#e3b27a', 'font-size:13.5px;font-weight:700;fill:#b45309', BS)
    + loopBox(720, '… Network N', 'No shared stock. No “what next?”', '#ffffff', '#e3b27a', 'font-size:13.5px;font-weight:700;fill:#b45309', BS)
    + svgText(24, 172, 'Question answered: “How does this network look?”', 'font-size:13.5px;font-weight:700;fill:#b45309')
    + svgText(24, 200, 'Shared value stays invisible. A contract that unlocks two networks looks mediocre in either one alone.', BS);
  const s3 = bmH2('03', 'Two mornings, one loop')
    + `<div class="doc-fig"><h3>Toggle the paradigm — same four steps, two worlds</h3>
    <div class="bm-toggle">
      <button id="bm-btnQ">QES morning</button><button id="bm-btnA" class="on">App morning</button>
    </div>
    <svg id="bm-svgApp" viewBox="0 0 960 290" role="img" aria-label="App decision loop">${SVG_DEFS}${gApp}</svg>
    <svg id="bm-svgQes" class="hidden" viewBox="0 0 960 290" role="img" aria-label="QES isolated loop">${SVG_DEFS}${gQes}</svg>
    <p class="bm-p">The Scoring Engine answers “how good is this?” The Optimization Engine answers “what move improves the suite, in what order?”
    A run creates a proposal. Apply writes state. The sole writer is Apply.</p></div>`;

  // 04 · Reach, not filing. Geometry is guarded by
  // test_background_motivation_reach_geometry: every reach ball (r=115)
  // contains a member dot and crosses the Wayne rect (360,70)-(600,270).
  const reachBall = (cx, cy) => `<circle data-role="reach-ball" cx="${cx}" cy="${cy}" r="115" fill="none" stroke="#b45309" stroke-width="1.5" stroke-dasharray="5 4"/>`;
  const outProv = (cx, cy) => `<circle data-role="provider-outside" cx="${cx}" cy="${cy}" r="9" fill="#b45309" stroke="#ffffff" stroke-width="2"/>`;
  const inProv = (cx, cy) => `<circle data-role="provider-inside" cx="${cx}" cy="${cy}" r="9" fill="#0e7a6f" stroke="#ffffff" stroke-width="2"/>`;
  const member = (cx, cy) => `<circle data-role="member" cx="${cx}" cy="${cy}" r="5" fill="#0b5d54"/>`;
  const gReach = bBox(360, 70, 240, 200, '#eef5f4', '#0e7a6f')
    + svgText(376, 94, 'WAYNE — MEMBERS INSIDE', EYE_T)
    + `<g id="bm-reachGroup" opacity="0.15">`
    + reachBall(280, 120) + reachBall(680, 120) + reachBall(285, 230) + reachBall(675, 230)
    + outProv(280, 120) + outProv(680, 120) + outProv(285, 230) + outProv(675, 230) + `</g>`
    + inProv(440, 140) + inProv(520, 190)
    + member(390, 130) + member(570, 130) + member(480, 160) + member(530, 200)
    + member(450, 220) + member(395, 230) + member(565, 230)
    + svgText(24, 362, 'Large dot = provider · small dot = member · dashed circle = reach ball (same radius, illustrative). Each ball contains at least one member dot.', BS);
  const s4 = bmH2('04', 'Reach, not filing')
    + `<div class="doc-fig"><h3>Wayne members — who actually covers them?</h3>
    <div class="bm-toggle">
      <button id="bm-btnCounty" class="on">County-filed view</button><button id="bm-btnReach">Reach view</button>
    </div>
    <svg viewBox="0 0 960 380" role="img" aria-label="County filing versus provider reach">${gReach}</svg>
    <p class="bm-readout">Covering entities for Wayne members: <span class="bm-big" id="bm-reachCount">179</span>
    <span class="bm-caption" id="bm-reachLabel">filed in Wayne. The county-filed view stops here — and misses 56 entities.</span></p>
    <p class="bm-p">Operational truth is geometry, not filing. On real data, 56 of the 235 entities that cover Wayne members do so only through
    providers filed in other counties. A county-filed view cannot see 24% of the coverage.</p></div>`;

  // 05 · What the model does not claim yet.
  const s5 = bmH2('05', 'What the model does not claim yet')
    + `<div class="doc-fig"><h3>Honest limits — stated, not hidden</h3>
    <div class="bm-grid">
      <div class="bm-card"><h4>Placeholder costs</h4><p>Fresh and extension costs (0.01 / 0.005) are placeholders. No calibration exists yet. Real contracting will supply the numbers.</p></div>
      <div class="bm-card"><h4>LoB truth</h4><p>LoBs are a construct in this model. CMS does not publish the payer-network half. Treat LoB labels as decisions, not facts.</p></div>
      <div class="bm-card"><h4>Contractability</h4><p>The universe assumes any of 264,731 entities can sign. Real providers have capacity, rates, exclusivity, and willingness.</p></div>
      <div class="bm-card"><h4>Averages hide failure</h4><p>A suite average can rise while one network gets worse. Floors and a Pareto view guard that. One scalar does not.</p></div>
    </div>
    <div class="bm-note">Today this is a total optimizer for <b>access and adequacy</b> — not yet for payer operations as a whole.
    QES asks, “How does this network look?” This app asks, “What should the payer do next, given everything it already has,
    what everything else shares, and what each move actually costs?”</div></div>`;

  return fig('Why this project — the three motivations', svg) + note + s1 + s2 + s3 + s4 + s5;
}

// Wire the Motivations page's interactive demos after renderDocs() swaps
// body.innerHTML. House style: addEventListener, no inline handlers. State
// lives in this closure, so revisiting the tab resets the demos.
function wireDocMotivations() {
  const $ = (id) => document.getElementById(id);
  if (!$('bm-contractBtn')) return;
  let contracted = false, extended = false;
  const setScores = (a, b, c) => { $('bm-sA').textContent = a; $('bm-sB').textContent = b; $('bm-sC').textContent = c; };
  const resetDemo = () => {
    contracted = false; extended = false; setScores(52, 47, 61);
    $('bm-costTotal').textContent = '0.0';
    $('bm-costLog').textContent = 'Membership itself is free. The cost attaches to the contract, where it belongs.';
    $('bm-contractOut').textContent = 'No contract yet. Networks A, B, C sit at their starting scores.';
    $('bm-contractBtn').disabled = false;
    $('bm-contractBtn').textContent = 'Contract Health System X · commercial';
    $('bm-extendBtn').disabled = true;
    $('bm-extendBtn').textContent = 'Extend X · + Medicaid (0.5)';
  };
  $('bm-contractBtn').addEventListener('click', () => {
    if (contracted) return; contracted = true; setScores(78, 74, 83);
    $('bm-costTotal').textContent = '1.0';
    $('bm-costLog').textContent = 'Fresh contract: 1.0, paid once. Three networks improved on one payment.';
    $('bm-contractOut').innerHTML = '<b>One contract, one cost (1.0).</b> Three networks improved. Five separate pages would never show this.';
    $('bm-contractBtn').disabled = true;
    $('bm-contractBtn').textContent = 'Contracted — Health System X · commercial';
    $('bm-extendBtn').disabled = false;
  });
  $('bm-extendBtn').addEventListener('click', () => {
    if (!contracted || extended) return; extended = true; setScores(79, 76, 85);
    $('bm-costTotal').textContent = '1.5';
    $('bm-costLog').textContent = 'Extension to Medicaid: +0.5. Total 1.5 — not 2.0. Extending an entity beats signing a fresh one.';
    $('bm-contractOut').innerHTML = '<b>Extension, not a new contract.</b> The same entity now serves a second LoB at half price.';
    $('bm-extendBtn').disabled = true;
    $('bm-extendBtn').textContent = 'Extended — Health System X · + Medicaid';
  });
  $('bm-resetBtn').addEventListener('click', resetDemo);
  const setMode = (m) => {
    $('bm-svgApp').classList.toggle('hidden', m !== 'app');
    $('bm-svgQes').classList.toggle('hidden', m !== 'qes');
    $('bm-btnA').classList.toggle('on', m === 'app');
    $('bm-btnQ').classList.toggle('on', m === 'qes');
  };
  $('bm-btnA').addEventListener('click', () => setMode('app'));
  $('bm-btnQ').addEventListener('click', () => setMode('qes'));
  const setReach = (m) => {
    const reach = m === 'reach';
    $('bm-reachGroup').setAttribute('opacity', reach ? '1' : '0.15');
    $('bm-reachCount').textContent = reach ? '235' : '179';
    $('bm-reachLabel').textContent = reach
      ? 'entities cover Wayne members by reach. The 56 amber providers outside the county now count — because their reach balls contain members.'
      : 'filed in Wayne. The county-filed view stops here — and misses 56 entities.';
    $('bm-btnReach').classList.toggle('on', reach);
    $('bm-btnCounty').classList.toggle('on', !reach);
  };
  $('bm-btnReach').addEventListener('click', () => setReach('reach'));
  $('bm-btnCounty').addEventListener('click', () => setReach('county'));
}

function renderDocScoring() {
  // =============================================================== STEP 0 · the journey
  const toyJourney = () => {
    const nodes = [
      ['network', 'Toy network', '3 counties · 1 specialty · r 15'],
      ['cells', '3 cells', 'county × specialty'],
      ['people', '15 members', '6 + 4 + 5 bucketed by county'],
      ['reach', '3 providers', 'A 2 · B 1 · C 1'],
      ['score', '66.7 / 53.5', 'adequacy / access'],
      ['hardware', 'POPCNT', '64 bits per instruction'],
    ];
    let J = '';
    nodes.forEach(([k, big, sub], i) => {
      const x = 40 + i * 152;
      J += svgCard(x, 54, 138, 92, i === 4 ? '#0e7a6f' : '#c3d2ce');
      J += `<rect x="${x}" y="54" width="138" height="4" rx="2" fill="${['#8fa3a0', '#0e7a6f', '#0e7a6f', '#0e7a6f', '#b45309', '#31423f'][i]}"/>`;
      J += svgText(x + 10, 76, `STEP ${i + 1} · ${k.toUpperCase()}`, 'font-size:8.5px;font-weight:700;fill:#0e7a6f;letter-spacing:0.06em');
      J += svgText(x + 10, 100, big, 'font-size:13px;font-weight:700;fill:#0b5d54');
      J += svgText(x + 10, 128, sub, 'font-size:8.5px;fill:#5c6b6a');
      if (i < 5) J += svgArrow(x + 141, 100, x + 188, 100);
    });
    J += svgText(40, 178, 'The toy example used throughout this tab: three entities, three counties, 15 members — followed all the way down to the cores that run it.', T_SUB);
    return `<svg viewBox="0 0 960 196" role="img" aria-label="journey">${SVG_DEFS}${J}</svg>`;
  };
  const f0 = toyJourney();

  // =============================================================== STEP 5 · cost
  const LMIN = Math.log10(1e5), LMAX = Math.log10(1e13), BW5 = 520, x5 = 232;
  const lb5 = v => Math.max(4, ((Math.log10(v) - LMIN) / (LMAX - LMIN)) * BW5);
  const scopes = [['small scope' + ' · 4 cells', 48210000, 23552308, '2.05×'],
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
  S5 += svgText(40, y5 + 222, 'small scope' + ' update: the max_distance sweep is removed — the build seeds thresholds with a fixed 20,000 mi placeholder, not a dataset-wide scan.', T_BODY);
  S5 += svgText(40, y5 + 240, 'the ramp caps every distance at the cell radius, so the placeholder never enters a decision; the bars above date from the pre-removal analysis.', T_BODY);
  const hot = [['small scope', 0.13e6], ['SE-Michigan', 1.64e6], ['Michigan', 4.73e6], ['national', 187e6]];
  const y6 = y5 + 276;
  S5 += svgText(40, y6 - 12, 'hot state after the build, planned layout (bytes)', 'font-size:10.5px;font-weight:700;fill:#0b5d54');
  const bar6 = (y, name, v, col) => {
    let o = svgText(40, y + 12, name, 'font-size:10px;fill:#31423f');
    o += `<rect x="${x5}" y="${y}" width="${lb5(v).toFixed(1)}" height="12" rx="3" fill="${col}"/>`;
    o += svgText(x5 + lb5(v) + 6, y + 11, v >= 1e6 ? (v / 1e6).toFixed(2) + ' MB' : (v / 1e3).toFixed(0) + ' KB', 'font-size:9px;font-weight:700;fill:#0b5d54');
    return o;
  };
  hot.forEach(([n, v], i) => S5 += bar6(y6 + i * 26, n, v, i === 0 ? '#3ba396' : '#0e7a6f'));
  S5 += svgText(x5, y6 + 118, 'small scope' + '’s whole working set is 0.13 MB — it lives in one core’s L2.', 'font-size:11.5px;font-weight:700;fill:#0b5d54');
  S5 += svgText(x5, y6 + 136, 'Michigan needs the shared L3; its working set is the mask cache plus the reach index.', 'font-size:11.5px;font-weight:700;fill:#0b5d54');
  S5 += svgText(x5, y6 + 154, 'The pre-S4 Michigan tables were 4.50 GB and lived in RAM.', 'font-size:11.5px;font-weight:700;fill:#0b5d54');
  const f5 = `<svg viewBox="0 0 960 ${y6 + 170}" role="img" aria-label="cost">${SVG_DEFS}${S5}</svg>`;

  // =============================================================== STEP 6 · hardware
  let S6 = svgText(40, 40, 'HOW THE HARDWARE PAYS FOR IT — CACHE, SIMD, THREADS', 'font-size:10.5px;font-weight:700;fill:#0e7a6f;letter-spacing:0.08em');
  const lm = Math.log10(1e4), lx = Math.log10(1e10), LW6 = 230, ebx = 190;
  const lbw = v => ((Math.log10(v) - lm) / (lx - lm)) * LW6;
  const rows6 = [['L1d  32 KB / core', 32768, '#cfe6e2'], ['L2  256 KB / core', 262144, '#8cc7bf'],
                 ['L3  9 MB shared', 9437184, '#5fb3a8'], ['small scope' + ' hot state', 0.13e6, '#0e7a6f'],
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
  S6 += svgText(40, 300, 'small scope' + ' fits in one core’s L2;', 'font-size:10px;font-weight:700;fill:#0b5d54');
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
    const cent = { wayne: [210, 150, 42.35, -83.10, cosw],
                   washtenaw: [520, 160, 42.28, -83.74, Math.cos(42.28 * Math.PI / 180)],
                   oakland: [780, 120, 42.95, -83.30, Math.cos(42.95 * Math.PI / 180)] };
    const MEM = { wayne: [[42.39, -83.07], [42.30, -83.15], [42.30, -83.05], [42.40, -83.10], [42.25, -83.20], [42.45, -83.00]],
                  washtenaw: [[42.32, -83.70], [42.25, -83.78], [42.30, -83.65], [42.35, -83.80]],
                  oakland: [[42.99, -83.25], [42.90, -83.35], [42.92, -83.38], [43.00, -83.20], [42.85, -83.45]] };
    let s = svgText(40, 34, 'WHO IS IN THIS NETWORK — THREE ENTITIES, THREE COUNTY BUCKETS', TC.EYE);
    s += svgText(40, 52, 'A has 2 providers in wayne · B has 1 in washtenaw · C has 1 far from every county · 15 members, bucketed by county', T_SUB);
    for (const [c, [cx, cy]] of Object.entries(cent)) {
      s += `<ellipse cx="${cx}" cy="${cy}" rx="95" ry="68" fill="${TC.blob}" stroke="${TC.edge}" stroke-width="1.2"/>`;
      s += svgText(cx, cy - 76, c, 'font-size:10px;font-weight:700;fill:#0b5d54;text-anchor:middle');
      s += `<path d="M${cx} ${cy - 6} l2 4 4 1 -3 3 1 4 -4 -2 -4 2 1 -4 -3 -3 4 -1 z" fill="${TC.mem}"/>`;
      for (const [la, lo] of MEM[c]) {
        const dx = (lo - cent[c][3]) * 69 * cent[c][4] * K, dy = -(la - cent[c][2]) * 69 * K;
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
    s += svgText(380, 300, 'Unit vector: a point’s direction as an arrow of length 1 from the', T_SUB);
    s += svgText(380, 318, 'Earth’s center; length 1 makes p·m exactly cos θ.', T_SUB);
    s += svgText(380, 336, 'Built once per point; each pair test is 3 multiplies + 2 adds + 1', T_SUB);
    s += svgText(380, 354, 'compare on cached vectors — no trig per pair.', T_SUB);
    s += svgText(380, 372, 'Small angles: slack ≈ θ²/2 ≈ (d/R)²/2 and const ≈ (r/R)²/2 — the test is d² ≤ r² on the sphere: exact, no trig.', T_SUB);
    return `<svg viewBox="0 0 960 390" role="img" aria-label="toy pair test">${SVG_DEFS}${s}</svg>`;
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
  const pyVsCpp = () => {
    let s = svgText(40, 34, 'THE SAME TEST, TWO WORLDS', TC.EYE);
    s += svgCard(40, 50, 430, 190);
    s += svgText(56, 74, 'PURE PYTHON LOOP', 'font-size:10.5px;font-weight:700;fill:#b45309;letter-spacing:0.06em');
    ['1 · fetch the next float object', '2 · dispatch the multiply and add', '3 · allocate the result object',
     '4 · adjust the reference counts'].forEach((txt, i) =>
      s += svgText(56, 100 + i * 20, txt, 'font-size:10px;fill:#31423f'));
    s += svgText(56, 190, 'the arithmetic is one step among six', 'font-size:9px;fill:#8fa3a0');
    s += svgCard(500, 50, 420, 190, '#0e7a6f');
    s += svgText(516, 74, 'COMPILED ENGINE LOOP', 'font-size:10.5px;font-weight:700;fill:#0e7a6f;letter-spacing:0.06em');
    ['instructions straight from the CPU', 'doubles side by side, 8 bytes each',
     'vector lanes do several pairs per pass', 'POPCNT counts 64 members at once'].forEach((txt, i) =>
      s += svgText(516, 100 + i * 20, txt, 'font-size:10px;fill:#31423f'));
    s += svgText(516, 190, 'the arithmetic is the whole step', 'font-size:9px;fill:#8fa3a0');
    const MAXW = 420, PY = 1.72, EN = 21.92;
    s += svgText(40, 268, 'pair-shaped tests per second, same machine', 'font-size:9.5px;fill:#5c6b6a');
    s += `<rect x="40" y="278" width="${(MAXW * PY / EN).toFixed(1)}" height="14" rx="3" fill="#b45309"/>`;
    s += svgText(40 + (MAXW * PY / EN) + 8, 289, `${PY} M/s · pure Python microbenchmark`, 'font-size:9.5px;font-weight:700;fill:#8a5a2b');
    s += `<rect x="40" y="298" width="${MAXW}" height="14" rx="3" fill="#0e7a6f"/>`;
    s += svgText(40 + MAXW + 8, 309, `${EN} M/s · engine, ${(EN / PY).toFixed(1)}× faster`, 'font-size:9.5px;font-weight:700;fill:#0e7a6f');
    s += svgText(40, 336, 'Same test shape: dot product of cached unit vectors against the per-cell constant. Engine rate = 76.95M prune comparisons', T_SUB);
    s += svgText(40, 354, 'in the 3.51 s network 32 build (bench 2026-12-08). Python rate = microbenchmark on this Mac, 2026-12-08.', T_SUB);
    return `<svg viewBox="0 0 960 364" role="img" aria-label="python vs compiled">${SVG_DEFS}${s}</svg>`;
  };
  const provNote = `<div class="doc-note">Every figure on this tab uses one example: the toy network — three entities, three counties, 15 members — drawn with the same formulas the engine runs. Part B timing and bit-width figures are measured on real scopes (SE-Michigan, Michigan, national); each number says which scope it belongs to.</div>`;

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
          'The app reads the network row, then reads SQLite once: the provider pool inside the geography and specialties, the members inside the cells, and the radius table. The radius rule lives on the row. Exactly one radius rule is in force. Nothing else is held in memory.', toy(1, 'the world as saved — who A, B, C are') + toy(2, 'row → canonical spec → hash'))
    + box('Step 2 · Inside one cell', 'Show who is in scope for one cell, and the sweep that finds them.',
          'One cell is one county times one specialty. Its members live inside it. The engine sweeps a wider radius, r plus rho, to find every provider that could reach the cell. Providers inside the sweep are candidates. Providers inside the radius r are the ones that can cover.', toy(3, 'reach prune — rings r and r + ρ') + toy(4, 'the pair test — p · m against the constant'))
    + box('Step 3 · What covered means', 'Show the data structure that remembers coverage without storing rows.',
          'The cell keeps one bit per member, not one row per provider. Each contracted entity keeps its own coverage mask, built once. The union mask is the OR of all member masks. A candidate changes the union only where its mask is set and the union is not. That gain is one popcount per 64 members. Add ORs the mask and raises a reference count. Remove lowers the count and clears the bit at zero. Nothing is recomputed.', toy(5, 'coverage masks — county-local bits'))
    + box('Step 4 · How the score is calculated', 'Show the two means and the one weighted number.',
          'Adequacy is the mean share of covered members across the cells. Access grades each member against its own cell radius: a member at distance d contributes 100 × (1 − d / r), capped at zero beyond r. The cell value is 100 × the mean contribution. The scalar is the mean over scored cells. The weighted score is the network weights times the two means. The weights live on the network row.', toy(6, 'scores out the door — unchanged by S2'))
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
    + box('The compiled engine, explained', 'Show where the C++ starts, where the Python stops, and why the compiled loop beats the interpreter loop.',
          'Python reads SQLite once and hands the engine three arrays: the provider pool, the member table, and the radius table. From that point every loop is C++ inside libengine.dylib. The ctypes bridge carries one call. No Python runs per request. The pandas view build costs about 2.5 s on the national pool and sits outside the engine; the engine does not shrink it. Python is good at reading files, calling APIs and drawing pages. It is slow at loops that repeat millions of times, because every step passes through the interpreter: fetch an object, dispatch the operation, allocate the result, adjust counts. The engine flips that. clang compiles the C++ source once into machine code for this CPU (-O3 -march=native). Python imports it like any module, and one call hands the arrays over. Inside the call there is no interpreter: the CPU runs the loops directly over doubles that sit side by side in memory. numpy runs compiled C loops under the hood, but each operation allocates temporary arrays, and the per-pair logic here (reach, masks, incremental deltas) does not fit one vectorized expression; the engine keeps that state in RAM across calls. The compile happens once at build time; every request reuses the loaded machine code.', pyVsCpp())
    + dsTable + benchTable
    + box('What the pruning buys', 'Show the pair-test counts before and after the optimizations.',
          'The amber bars are the pre-optimization analysis: haversine with trig per pair. The teal bars are the shipped engine: squared-chord gate, trig-free pair test, reach index. The ratio grows with the cell count because the pruning skips whole regions, not just pairs.', f5)
    + box('How the hardware pays for it', 'Show cache, SIMD and threads as measured facts.',
          'The small network hot state fits one core’s L2. The Michigan working set needs the shared L3. AVX2 compares 8 member lanes per instruction. POPCNT counts 64 members per instruction. The reach-index build runs in parallel across cores; the trig loops stay serial because a parallel attempt broke coverage parity and was reverted.', f6);

  const partC = part('Part C · What guards correctness')
    + box('The gates that remain', 'Show what still watches the engine after the reference retirement.',
          'The S3 gate folds an entity in and out and requires the same score as a from-scratch roster. The S8 gates score networks 27 and 28 and require monotonic reach. The S6 gates round-trip the disk bundle and reject corrupt files. The membership, roster and LOB gates guard the contract rules. The suite holds 57 tests. The numpy reference and its parity gates were retired 2026-12-08; the native engine is the only scoring implementation.', null);

  return partA + partB + partC;
}

// The last three Documentation pages render inline like the rest: the
// server extracts each docs/learning/*.html page (CSS scoped under a
// .learn-<slug> wrapper, scripts returned separately) and mountLearn()
// injects it into #doc-body, then executes its scripts in place. No
// iframe, no nested page, no nested scroll — the file stays the single
// source of truth, and the standalone /assets/* routes still serve it.
function renderDocTour() { return '<div class="learn-mount" data-learn="tour"></div>'; }
function renderDocSearch() { return '<div class="learn-mount" data-learn="search"></div>'; }
function renderDocParallel() { return '<div class="learn-mount" data-learn="parallel"></div>'; }

// Demo Agenda: the Markdown file is the single source of truth, served at
// /assets/demo-agenda and rendered in place (same pattern as the learning
// tabs, but Markdown instead of a standalone HTML page).
function renderDocAgenda() {
  return '<div class="agenda-md" id="agenda-mount"><p class="muted">Loading demo agenda…</p></div>';
}

async function mountAgenda() {
  const mount = document.getElementById('agenda-mount');
  if (!mount) return;
  try {
    const res = await fetch('/assets/demo-agenda');
    if (!res.ok) throw new Error('HTTP ' + res.status);
    mount.innerHTML = agendaMarkdownToHtml(await res.text());
  } catch (e) {
    mount.innerHTML = '<p class="muted">Demo agenda unavailable (' + esc(e.message) +
      '). The source file is docs/presentation_agenda_2027-01-06.md.</p>';
  }
}

// Minimal Markdown for the agenda's constructs: headings, tables,
// blockquotes, lists, rules, bold / italic / code. Input is escaped first,
// so the only markup in the output is what this function builds.
function agendaInline(s) {
  // Images are extracted first (like code spans) so emphasis rules never
  // touch alt text or URLs: ![alt](/assets/agenda-opener) -> <img>.
  const imgs = [];
  s = s.replace(/!\\[([^\\]]*)\\]\\(([^)\\s]+)\\)/g, (_, alt, src) => {
    imgs.push('<img src="' + src + '" alt="' + alt + '" loading="lazy">');
    return '\u0002' + (imgs.length - 1) + '\u0002';
  });
  const codes = [];
  s = s.replace(/`([^`]+)`/g, (_, c) => { codes.push(c); return '\u0001' + (codes.length - 1) + '\u0001'; });
  s = s.replace(/\\*\\*([^*]+)\\*\\*/g, '<strong>$1</strong>');
  s = s.replace(/\\*([^*]+)\\*/g, '<em>$1</em>');
  s = s.replace(/\u0001(\\d+)\u0001/g, (_, i) => '<code>' + codes[+i] + '</code>');
  s = s.replace(/\u0002(\\d+)\u0002/g, (_, i) => imgs[+i]);
  return s;
}

function agendaMarkdownToHtml(md) {
  const lines = md.replace(/\\r\\n?/g, '\\n').split('\\n');
  const out = [];
  let i = 0;
  const isTableRow = l => /^\\s*\\|.*\\|\\s*$/.test(l);
  const isTableSep = l => /^\\s*\\|?[\\s:|-]+\\|?\\s*$/.test(l) && l.includes('-');
  const cellsOf = l => l.trim().replace(/^\\|/, '').replace(/\\|$/, '').split('|').map(c => c.trim());
  while (i < lines.length) {
    const line = lines[i];
    if (!line.trim()) { i++; continue; }
    if (/^---+\\s*$/.test(line)) { out.push('<hr>'); i++; continue; }
    const h = line.match(/^(#{1,3})\\s+(.*)$/);
    if (h) { const lvl = h[1].length; out.push(`<h${lvl}>${agendaInline(esc(h[2]))}</h${lvl}>`); i++; continue; }
    if (line.startsWith('> ')) {
      const q = [];
      while (i < lines.length && lines[i].startsWith('> ')) { q.push(lines[i].slice(2)); i++; }
      out.push(`<blockquote><p>${agendaInline(esc(q.join(' ')))}</p></blockquote>`);
      continue;
    }
    if (isTableRow(line) && i + 1 < lines.length && isTableSep(lines[i + 1])) {
      const head = cellsOf(line); i += 2;
      const rows = [];
      while (i < lines.length && isTableRow(lines[i])) { rows.push(cellsOf(lines[i])); i++; }
      out.push('<table><thead><tr>' + head.map(c => `<th>${agendaInline(esc(c))}</th>`).join('') +
        '</tr></thead><tbody>' + rows.map(r => '<tr>' + r.map(c => `<td>${agendaInline(esc(c))}</td>`).join('') + '</tr>').join('') + '</tbody></table>');
      continue;
    }
    if (/^[-*] /.test(line)) {
      const items = [];
      while (i < lines.length && /^[-*] /.test(lines[i])) { items.push(lines[i].slice(2)); i++; }
      out.push('<ul>' + items.map(x => `<li>${agendaInline(esc(x))}</li>`).join('') + '</ul>');
      continue;
    }
    if (/^\\d+\\. /.test(line)) {
      const items = [];
      while (i < lines.length && /^\\d+\\. /.test(lines[i])) { items.push(lines[i].replace(/^\\d+\\. /, '')); i++; }
      out.push('<ol>' + items.map(x => `<li>${agendaInline(esc(x))}</li>`).join('') + '</ol>');
      continue;
    }
    const para = [line];
    i++;
    while (i < lines.length && lines[i].trim() && !/^(#{1,3}\\s|---+\\s*$|> |- |\\d+\\. )/.test(lines[i]) && !isTableRow(lines[i])) { para.push(lines[i]); i++; }
    out.push(`<p>${agendaInline(esc(para.join(' ')))}</p>`);
  }
  return out.join('\\n');
}

// Timers/rAF created while a learning page is mounted are tagged so leaving
// the tab (or the Documentation view) can stop its simulations instead of
// letting them fire against detached DOM.
const _nativeSetInterval = window.setInterval.bind(window);
const _nativeSetTimeout = window.setTimeout.bind(window);
const _nativeRaf = window.requestAnimationFrame.bind(window);
window.setInterval = (fn, ...args) => {
  const id = _nativeSetInterval(fn, ...args);
  if (learnMounted) learnTimers.add(id);
  return id;
};
window.setTimeout = (fn, ...args) => {
  const id = _nativeSetTimeout((...a) => { learnTimers.delete(id); fn(...a); }, ...args);
  if (learnMounted) learnTimers.add(id);
  return id;
};
window.requestAnimationFrame = (cb) => {
  const id = _nativeRaf((t) => { learnTimers.delete(id); cb(t); });
  if (learnMounted) learnTimers.add(id);
  return id;
};
function clearLearn() {
  if (!learnMounted) return;
  learnMounted = false;
  for (const id of learnTimers) {
    clearInterval(id); clearTimeout(id); cancelAnimationFrame(id);
  }
  learnTimers.clear();
  window.onerror = null;
  document.querySelectorAll('style[data-learn-style]').forEach(el => el.remove());
}

async function mountLearn(slug) {
  const mount = document.querySelector('.learn-mount[data-learn="' + slug + '"]');
  if (!mount) return;
  let frag;
  try {
    const r = await fetch('/api/learn_fragment?slug=' + slug);
    if (!r.ok) throw new Error('fragment ' + r.status);
    frag = await r.json();
  } catch (e) {
    mount.innerHTML = '<p class="hint">Could not load ' + esc(LEARN_SOURCES[slug] || slug) + '.</p>';
    return;
  }
  // Re-query: renderDocs() can run again while the fetch is in flight
  // (initial load renders once bare and once from applyHash), replacing
  // #doc-body — the mount captured above may be detached by then.
  const mountEl = document.querySelector('.learn-mount[data-learn="' + slug + '"]');
  if (!mountEl) return;
  const wrap = document.createElement('div');
  wrap.className = 'learn-' + slug;
  const style = document.createElement('style');
  style.dataset.learnStyle = slug;
  style.textContent = frag.css;
  document.head.appendChild(style);
  wrap.innerHTML = frag.html;
  const note = document.createElement('p');
  note.className = 'hint';
  note.style.cssText = 'margin:14px 0 0;font-size:12px;color:#5c6b6a';
  note.innerHTML = 'Source of truth: <code>' + esc(LEARN_SOURCES[slug]) + '</code> — rendered inline; '
    + '<a href="' + LEARN_ROUTES[slug] + '" target="_blank" rel="noopener">open the standalone page</a>.';
  wrap.appendChild(note);
  mountEl.appendChild(wrap);
  if (!wrap.isConnected) return; // replaced again mid-mount; a newer mount owns the tab
  learnMounted = true;
  // The tour initialises on DOMContentLoaded, which has long fired by now:
  // capture those registrations and run them once the scripts are in.
  const dcl = [];
  const origAdd = document.addEventListener.bind(document);
  document.addEventListener = (type, fn, ...rest) => {
    if (type === 'DOMContentLoaded') dcl.push(fn); else origAdd(type, fn, ...rest);
  };
  const bodyChildrenBefore = new Set(document.body.children);
  for (const src of frag.scripts) {
    const s = document.createElement('script');
    // Isolate the page's top-level consts/functions (state, eng, sim1, …)
    // from the app's global scope — an iframe used to provide that wall.
    s.textContent = ';(function(){' + String.fromCharCode(10) + src + String.fromCharCode(10) + '})();';
    document.body.appendChild(s);
  }
  document.addEventListener = origAdd;
  window.onerror = null; // the parallel page installs its own; don't leak it
  for (const el of [...document.body.children]) {
    if (!bodyChildrenBefore.has(el) && el.tagName !== 'SCRIPT') wrap.appendChild(el);
  }
  for (const fn of dcl) { try { fn(); } catch (e) { console.error(e); } }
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
    ${svgText(290, 264, 'roster_real.db · SQLite · 285 MB', T_BODY)}
    ${rule(290, 546, 278)}
    ${svgText(290, 300, 'build → load → score → search', T_LBL)}
    ${svgText(290, 320, 'measured 2026-12-08 · SE-Michigan:', T_SUB)}
    ${svgText(290, 337, 'build 2.99 s · Michigan 3.31 s · warm 0.01–0.02 s', T_SUB)}
    ${cardS(660, 20, 272, 176)}
    ${svgText(678, 44, 'MODEL INFERENCE · ASSISTANT', T_EYE)}
    ${svgText(678, 66, 'Windows · Ryzen 7 9800X3D', T_TITLE)}
    ${svgText(678, 88, 'RTX 5090 32 GB · 64 GB DDR5-6000', T_BODY)}
    ${rule(678, 914, 102)}
    ${svgText(678, 124, 'Engine — Strata 0.1.94 · Control 0.1.96', T_BODY)}
    ${svgText(678, 142, 'Model — glimmer-ud-q5_k_xl · UD-Q5_K_XL', T_BODY)}
    ${svgText(678, 160, '262144 ctx · fp16 KV · dflash draft · vision GPU', T_SUB)}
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
    ${svgText(24, 424, 'as of 2026-12-27 · engine timings measured 2026-12-08 · roster_real.db built 2026-11-30 · fingerprint 970c6aa1…', T_SUB)}
  </svg>`;
  const note = `<div class="doc-note">The optimizer itself is CPU bitset scoring (native C++ via ctypes) — the two Windows boxes are the R&amp;D track for the next engine generation, not a runtime dependency of this app.</div>`;
  return fig('System topology — where everything runs', svg) + note;
}

// Live row counts for the Data Layer tab, filled in from /api/table_counts
// after render (the counts are read from SQLite, never hardcoded).
function fillDataLayerCounts() {
  fetch('/api/table_counts').then(r => r.json()).then(d => {
    if (!d || !d.counts) return;
    document.querySelectorAll('[data-table-count]').forEach(el => {
      const n = d.counts[el.getAttribute('data-table-count')];
      if (typeof n === 'number') el.textContent = n.toLocaleString();
    });
    const v = document.getElementById('doc-schema-version');
    if (v && d.schema_version) v.textContent = 'schema v' + d.schema_version;
  }).catch(() => {});
}

function renderDocDataLayer() {
  // Purpose: where the data lives and what each table is. One table, three groups.
  // Row counts are placeholders filled by fillDataLayerCounts().
  const groups = [
    ['The universe — reference data, read-only', [
      ['entities', 'Every organization and solo practice in the country. This is what you contract.'],
      ['providers', 'Work locations under an entity, each with a specialty and coordinates. The searchable universe.'],
      ['members', 'People in the sample population, with county and home location.'],
      ['cells', 'Member county × specialty. The unit every score averages over, and where the build radius lives.'],
      ['counties', 'County metadata, including county type (urban / suburban / rural). Drives the county-type radius rule.'],
      ['weights', 'Default metric weights, metric → value.'],
    ]],
    ['Your contracts — the data you edit', [
      ['roster', 'The payer master set of contracted entities. A network can only seat entities that are on it.'],
      ['networks', 'Saved network definitions: geography, lines of business, weights, and the radius rule.'],
      ['network_entities', 'Which roster entities sit in which network.'],
    ]],
    ['Derived results — the app writes these', [
      ['network_scores', 'One score row per network: adequacy, access, weighted, plus the detail JSON behind the report.'],
      ['network_entity_service', 'Members served per entity, computed inside the rescore.'],
      ['runs', 'Optimizer run history.'],
      ['build_info', 'Database fingerprint and schema version.'],
      ['proposals', 'Durable optimizer plans — finished suite / per-network proposals with an inputs fingerprint, so a reload or restart re-attaches and a stale plan is refused on apply.'],
    ]],
  ];
  const body = groups.map(([label, rows]) =>
    `<tr><td colspan="3" style="padding-top:14px;color:#0b5d54;font-weight:700;font-size:11px;` +
    `text-transform:uppercase;letter-spacing:0.06em;border-bottom:1px solid #e8e0cd;">${label}</td></tr>` +
    rows.map(([t, what]) =>
      `<tr><td style="font-family:ui-monospace,Menlo,monospace;color:#0b5d54;white-space:nowrap;">${t}</td>` +
      `<td>${what}</td><td style="white-space:nowrap;color:#31423f;" data-table-count="${t}">…</td></tr>`).join('')).join('');
  const table = `<table class="payer-table"><thead><tr><th>Table</th><th>What it holds</th><th>Rows</th></tr></thead>` +
    `<tbody>${body}</tbody></table>`;
  // Where the universe comes from: two public sources, pinned at build time.
  const sources = [
    ['CMS NPD — National Provider Directory',
     'Four pinned archives (01-Organization, 02-Location, 06-Practitioner, ' +
     '07-PractitionerRole), SHA256-checked under data/sources/',
     'entities + providers — the universe'],
    ['CMS QHP membership sample',
     'The attached population-sample database: members with county and home ' +
     'point, ZIP centroids, and the county class (CMS 5-tier, mapped to ' +
     'urban / suburban / rural)',
     'members; the provider geocoding fallback; counties'],
    ['Build-time defaults',
     'Metric weights and the county × specialty grid, chosen when the ' +
     'database is built',
     'weights; cells'],
  ];
  const srcTable = `<table class="payer-table"><thead><tr><th>Source</th>` +
    `<th>What the build takes from it</th><th>Feeds</th></tr></thead><tbody>` +
    sources.map(([s, what, feeds]) =>
      `<tr><td style="color:#0b5d54;font-weight:600;">${s}</td><td>${what}</td>` +
      `<td style="font-family:ui-monospace,Menlo,monospace;color:#0b5d54;white-space:nowrap;">${feeds}</td></tr>`).join('') +
    `</tbody></table>`;
  return `<div class="doc-fig"><h3>The data layer — one SQLite file</h3>` +
    `<div class="doc-note">Purpose: where the data lives and what each table is, in plain terms.</div>` +
    table +
    `<h3 style="margin-top:20px;">Where the data comes from</h3>` +
    `<div class="doc-note">Two public sources, pinned at build time; every table ` +
    `downstream is derived from them. The source set's fingerprint is recorded in build_info.</div>` +
    srcTable +
    `<div class="doc-note">Everything lives in a single SQLite file, <b>data/roster_real.db</b> (<span id="doc-schema-version">schema v11</span>). ` +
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
  '/api/optimize_network': 'optimizing network membership',
  '/api/apply_network_plan': 'applying membership plan',
  '/api/optimize_suite': 'optimizing suite',
  '/api/apply_suite_plan': 'applying suite plan',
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

// Provenance line + header footer derive from /api/state (build_info),
// never hard-coded: a rebuilt database changes the numbers on next load.
function renderProvenance() {
  const el = document.getElementById('provenance');
  const foot = document.querySelector('.tb-foot');
  const p = state.provenance;
  if (!p) { if (el) el.textContent = ''; return; }
  const built = p.built_at ? String(p.built_at).slice(0, 10) : null;
  const src = p.source ? p.source.split(' ').map(w => w.toUpperCase()).join(' ') : 'Local database';
  const counts = [p.entities ? `${p.entities.toLocaleString()} entities` : null,
                  p.members ? `${p.members.toLocaleString()} members` : null].filter(Boolean).join(' · ');
  if (el) el.textContent = `Data: ${src}${built ? ` · built ${built}` : ''}` +
    `${counts ? ` · ${counts}` : ''}${p.schema_version ? ` · schema v${p.schema_version}` : ''}` +
    (p.fingerprint ? ` · fingerprint ${p.fingerprint.slice(0, 8)}…` : '');
  if (foot) {
    foot.textContent = `${src}${built ? ` · built ${built}` : ''} · native C++ engine`;
    foot.title = p.fingerprint ? `Database fingerprint ${p.fingerprint}` : '';
  }
}

document.getElementById('payer-export').addEventListener('click', () => {
  const rows = [['Entity', 'LOBs', 'Providers', 'Specialties', 'Counties', 'Networks']];
  for (const r of (state.payer_roster || [])) {
    rows.push([entityName(r.entity), (r.lobs || []).map(lobName).join('; '), r.providers,
      (r.specialties || []).map(specialtyName).join('; '),
      (r.counties || []).map(countyName).join('; '),
      (r.networks_here || []).map(h => h.name).join('; ')]);
  }
  downloadCsv('payer-roster.csv', rows);
});
document.getElementById('net-export').addEventListener('click', () => {
  const rows = [['Network', 'States', 'Counties', 'Specialties', 'LOBs', 'Radius',
                 'Adequacy weight', 'Access weight', 'Adequacy', 'Access', 'Weighted', 'Scored at']];
  for (const n of (state.networks || [])) {
    const w = n.weights || {}, sc = n.score || {};
    rows.push([n.name,
      Object.keys(n.geo || {}).map(stateName).join('; '),
      Object.values(n.geo || {}).flat().map(countyName).join('; '),
      (n.specialties || []).map(specialtyName).join('; ') || 'all',
      (n.lobs || []).map(lobName).join('; ') || 'all',
      n.radius ? `${n.radius.short} — ${n.radius.text}` : '',
      w.adequacy ?? '', w.access ?? w.distance ?? '',
      sc.adequacy ?? '', sc.access ?? '', sc.weighted ?? '', sc.scored_at ?? '']);
  }
  downloadCsv('networks.csv', rows);
});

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

const rosterOpen = new Set();  // expanded roster rows (survives re-renders)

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
      [(nets.counties || 0).toLocaleString(), 'counties in scope'],
      [(nets.states || []).length.toLocaleString()
        + (nets.states && nets.states.length ? ` <small>${nets.states.map(stateName).join(', ')}</small>` : ''),
       'states in scope'],
    ];
    strip.innerHTML = cells.map(([v, k]) =>
      `<div class="s"><div class="v">${v}</div><div class="k">${esc(k)}</div></div>`).join('');
  }

  const rail = document.getElementById('roster-rail');
  if (rail) {
    // The per-network numbers come from the server as UNIONS across the network's
    // entities (rollup.network_servicing, keyed by network id). Summing the
    // per-entity counts here would double-count every member two entities both
    // reach — the rail once read "57,367 of 41,059 members" that way.
    const agg = rollup.network_servicing || {};
    const nets = {};
    for (const r of rows) {
      for (const h of (r.networks_here || [])) {
        const b = nets[h.id] || { name: h.name, entities: 0, scored: true };
        b.entities += 1;
        if (!h.scored) b.scored = false;
        nets[h.id] = b;
      }
    }
    const ids = Object.keys(nets).sort((a, b) => nets[a].name.localeCompare(nets[b].name));
    const blocks = ids.map(id => {
      const n = nets[id], a = agg[id];
      if (!a) return `<div class="net-block"><div class="top"><span>${esc(n.name)}</span>` +
        `<b class="muted">not scored</b></div></div>`;
      const total = Number(a.members_total || 0);
      const pct = total ? Math.min(100, Math.round(100 * Number(a.served || 0) / total)) : 0;
      const memberLine = a.served_exact
        ? `${Number(a.served || 0).toLocaleString()} of ${total.toLocaleString()} members reached`
        : `≥ ${Number(a.served || 0).toLocaleString()} of ${total.toLocaleString()} members ` +
          `<span class="muted" title="Stored id sets are incomplete for this network — rescore it to compute the exact union">(union not exact)</span>`;
      return `<div class="net-block">
        <div class="top"><span>${esc(n.name)}</span><b>${Number(a.servicing || 0).toLocaleString()} <span class="muted" style="font-weight:400">servicing</span></b></div>
        <div class="sub">${memberLine}${n.scored ? '' : ' · not fully scored'}</div>
        <div class="mini-bar" title="${pct}% of members reached"><i class="${pct < 50 ? 'low' : ''}" style="width:${pct}%"></i></div>
      </div>`;
    }).join('');
    const lobEntries = Object.entries(rollup.lob_counts || {});
    const lobMax = lobEntries.reduce((m, [, v]) => Math.max(m, Number(v) || 0), 0);
    rail.innerHTML = `<div class="panel"><h3>Servicing by network</h3>` +
      (blocks || '<p class="hint">No contracted entity belongs to a network yet.</p>') +
      `<p class="hint"><strong>Servicing</strong> = records inside that network's geography and specialties ` +
      `within its radius of at least one member. <strong>Members</strong> = distinct members reached by any ` +
      `contracted entity — a union across entities, never a sum — the number that exposes a gap. ` +
      `<button class="small ghost" id="rail-open-networks">Open Networks</button></p></div>` +
      `<div class="panel"><h3>LOB mix</h3>` +
      (lobEntries.map(([k, v]) =>
        `<div class="lob-mix-row"><div class="top"><span class="muted">${esc(k)}</span><b>${v}</b></div>` +
        `<div class="mini-bar"><i style="width:${lobMax ? Math.round(100 * Number(v) / lobMax) : 0}%"></i></div></div>`).join('') ||
        '<p class="hint">no LOB tags</p>') + '</div>';
    const openNet = document.getElementById('rail-open-networks');
    if (openNet) openNet.addEventListener('click', () => {
      const nav = document.querySelector('.nav-item[data-view="networks"]');
      if (nav) nav.click();
    });
  }

  const table = document.getElementById('payer-table');
  const empty = document.getElementById('payer-empty');
  const hint = document.getElementById('payer-hint');
  const tbody = document.getElementById('payer-rows');
  table.style.display = rows.length ? 'table' : 'none';
  empty.style.display = rows.length ? 'none' : 'block';
  if (hint) hint.style.display = rows.length ? '' : 'none';
  tbody.innerHTML = '';
  for (const r of rows) {
    const editing = lobEdit && lobEdit.entity === r.entity;
    const lobCell = editing ? lobEditorHtml(r) : lobBadgesHtml(r);
    const tr = document.createElement('tr');
    const shortName = entityName(r.entity);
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
      ? (r.union_exact
        ? `${(r.members_served || 0).toLocaleString()}`
        : `≥ ${(r.members_served || 0).toLocaleString()}`)
      : '<span class="muted">—</span>';
    const memTip = (netsHere.length
      ? (r.union_exact
        ? `${(r.members_served || 0).toLocaleString()} of ${(r.members_total || 0).toLocaleString()} network members — `
        : `≥ ${(r.members_served || 0).toLocaleString()} of ${(r.members_total || 0).toLocaleString()} network members ` +
          `(stored id sets incomplete — rescore for the exact union) — `)
        + netsHere.map(h => `${h.name}: ` + (Object.entries(h.cells || {})
        .map(([k, v]) => `${k.replace('|', ' ')} ${v[0]}/${v[1]}`).join(' · ') || 'no cells scored')).join(' | ')
      : 'not a member of any network');
    const open = rosterOpen.has(r.entity);
    tr.innerHTML = `
      <td class="nm" title="${esc(r.entity)}"><button class="row-toggle" aria-expanded="${open}"
          aria-label="Toggle per-network breakdown for ${esc(shortName)}" title="Per-network breakdown"><span class="chev">⌄</span></button><strong>${esc(shortName)}</strong></td>
      <td>${lobCell}</td>
      <td class="num" title="${esc(servTip)}">${servCell}</td>
      <td class="num" title="${esc(memTip)}">${memCell}</td>
      <td>${specCellHtml(r.specialties)}</td>
      <td><span class="cnt" title="${esc((r.counties || []).map(countyName).join(' · '))}">${(r.counties || []).length}</span></td>
      <td>${netCell}</td>
      <td class="row-actions"><button class="small ghost rm-btn" data-e="${esc(r.entity)}" title="Un-contract from the payer roster">Remove</button></td>`;
    tr.querySelector('.row-toggle').addEventListener('click', () => {
      if (rosterOpen.has(r.entity)) rosterOpen.delete(r.entity); else rosterOpen.add(r.entity);
      renderPayerRoster();
    });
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
      lobEdit = null;
      const data = await api('/api/remove_roster', { entity: rm.dataset.e });
      state.log = data.log || '';
      applyState(data);
      if (!data.error) showUndoToast(`Un-contracted ${entityName(rm.dataset.e)}.`,
        () => undoUncontract(rm.dataset.e, r.lobs || []));
    });
    tbody.appendChild(tr);
    if (open) tbody.appendChild(rosterDetailRow(r, netsHere, scopeNets));
  }
}

// Expanded row: the per-network breakdown that used to be hover-only. All
// numbers come from the row payload (in_networks carries the stored
// per-network service counts; scope_networks are reach-only).
function rosterDetailRow(r, netsHere, scopeNets) {
  const dtr = document.createElement('tr');
  dtr.className = 'roster-detail';
  const memberRows = netsHere.length ? netsHere.map(h => `<tr>
      <td><strong>${esc(h.name)}</strong></td>
      <td>${h.scored ? '<span class="lob-badge">member · scored</span>' : '<span class="lob-badge" style="background:var(--warn-bg);color:var(--warn-ink);border-color:#5a4313">member · not scored</span>'}</td>
      <td class="num">${Number(h.rows || 0).toLocaleString()}</td>
      <td class="num">${h.scored ? Number(h.servicing || 0).toLocaleString() : '<span class="muted">—</span>'}</td>
      <td class="num">${h.scored ? `${Number(h.served || 0).toLocaleString()} <span class="muted">of ${Number(h.members_total || 0).toLocaleString()}</span>` : '<span class="muted">—</span>'}</td>
    </tr>`).join('')
    : '<tr><td colspan="5" class="muted">Not a member of any network yet.</td></tr>';
  const reachRows = scopeNets.length ? scopeNets.map(s => `<tr>
      <td>${esc(s.name)}</td>
      <td><span class="lob-badge reach">reaches · not in network</span></td>
      <td class="num">${Number(s.rows || 0).toLocaleString()}</td>
      <td class="num"><span class="muted">—</span></td>
      <td class="num"><span class="muted">—</span></td></tr>`).join('') : '';
  const unionNote = netsHere.length && !r.union_exact
    ? `<p class="hint">Members served is a lower bound (≥): stored id sets are incomplete for one of these networks — rescore it for the exact union.</p>` : '';
  dtr.innerHTML = `<td colspan="8"><div class="roster-detail-inner">
    <table class="payer-table"><thead><tr><th>Network</th><th>Status</th>
      <th class="num">Rows in scope</th><th class="num">Servicing providers</th>
      <th class="num">Members served</th></tr></thead>
      <tbody>${memberRows}${reachRows}</tbody></table>
    <p class="hint">Union across this entity's networks (deduplicated): <strong>${(r.servicing_providers || 0).toLocaleString()} servicing</strong> ·
      <strong>${r.union_exact ? '' : '≥ '}${(r.members_served || 0).toLocaleString()} of ${(r.members_total || 0).toLocaleString()} members</strong>.
      ${netsHere.length ? '' : 'Add this entity from a network&rsquo;s membership to start scoring it.'}</p>
    ${unionNote}</div></td>`;
  return dtr;
}

function lobBadgesHtml(r) {
  const badges = r.lobs && r.lobs.length
    ? r.lobs.map(lob => `<span class="lob-badge">${esc(lobName(lob))}</span>`).join('')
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
    `<button class="lob-pill${sel.includes(lob) ? ' on' : ''}" data-lob="${esc(lob)}">${esc(lobName(lob))}</button>`).join('');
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
      [(rollup.entities || 0).toLocaleString()
        + (rollup.entities_total && rollup.entities_total !== rollup.entities
          ? ` <small title="${(rollup.entities_total - rollup.entities).toLocaleString()} registered entities have no provider records and are excluded">of ${rollup.entities_total.toLocaleString()} registered</small>` : ''),
       'entities with provider records nationwide'],
      [(rollup.providers || 0).toLocaleString(), 'provider records nationwide'],
      [`<span class="cnt" title="${esc((rollup.specialties || []).map(specialtyName).join(' · '))}">${(rollup.specialties || []).length}</span>`, 'specialties in the data'],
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
      (rollup.specialties || []).map(s => `<option value="${esc(s)}">${esc(specialtyName(s))}</option>`).join('');
  }
  if (spSel) spSel.value = state.universe_specialty || '';
  const stSel = document.getElementById('uni-state');
  if (stSel && stSel.dataset.opts !== (rollup.states || []).join('|')) {
    stSel.dataset.opts = (rollup.states || []).join('|');
    stSel.innerHTML = '<option value="">All states</option>' +
      (rollup.states || []).map(s => `<option value="${esc(s)}">${esc(stateName(s))}</option>`).join('');
  }
  if (stSel) stSel.value = state.universe_state || '';
  const coIn = document.getElementById('uni-county');
  const coList = document.getElementById('uni-county-list');
  const counties = (state.universe_state && (rollup.counties_by_state || {})[state.universe_state]) || rollup.counties || [];
  if (coList && coList.dataset.opts !== counties.join('|')) {
    coList.dataset.opts = counties.join('|');
    coList.innerHTML = counties.map(c => `<option value="${esc(c)}">${esc(countyName(c))}</option>`).join('');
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
    const shortName = entityName(r.entity);
    const coList = (r.counties || []).map(countyName);
    const more = (r.county_total || 0) > coList.length ? ` (+${r.county_total - coList.length} more)` : '';
    tr.innerHTML = `
      <td class="nm" title="${esc(r.entity)}"><strong>${esc(shortName)}</strong></td>
      <td class="num">${r.providers.toLocaleString()}</td>
      <td>${specCellHtml(r.specialties)}</td>
      <td><span class="cnt" title="${esc(coList.join(' · '))}${more}">${(r.county_total || coList.length)}</span></td>
      <td><span class="cnt" title="${esc((r.states || []).map(stateName).join(' · '))}">${(r.states || []).length}</span></td>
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
      const data = await api('/api/remove_roster', { entity: rbtn.dataset.e });
      state.log = data.log || '';
      applyState(data);
      fetchUniverse(false);
      if (!data.error) showUndoToast(`Un-contracted ${entityName(rbtn.dataset.e)}.`,
        () => undoUncontract(rbtn.dataset.e, r.lobs || []));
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
  state.provenance = data.provenance || state.provenance;
  renderProvenance();
  render();
}

// Every filter is live: search and county debounce on input, the selects
// fetch on change. There is no Apply step — the list always reflects the
// controls as they stand.
document.getElementById('uni-specialty').addEventListener('change', () => {
  state.universe_specialty = document.getElementById('uni-specialty').value;
  fetchUniverse(true);
});
let uniCountyDebounce = null;
document.getElementById('uni-county').addEventListener('input', () => {
  clearTimeout(uniCountyDebounce);
  uniCountyDebounce = setTimeout(() => {
    state.universe_county = document.getElementById('uni-county').value.trim();
    fetchUniverse(true);
  }, 350);
});
document.getElementById('uni-state').addEventListener('change', () => {
  // state propagates to the county typeahead via renderUniverse() after the
  // refetch (and clears a county that no longer applies) — must fetch, not
  // just render, or the cached unfiltered rows stay on screen.
  state.universe_state = document.getElementById('uni-state').value;
  state.universe_county = '';
  const coIn = document.getElementById('uni-county'); if (coIn) coIn.value = '';
  fetchUniverse(true);
});
let uniDebounce = null;
document.getElementById('uni-q').addEventListener('input', () => {
  clearTimeout(uniDebounce);
  uniDebounce = setTimeout(() => {
    state.universe_q = (document.getElementById('uni-q').value || '').trim();
    fetchUniverse(true);
  }, 350);
});
document.getElementById('uni-q').addEventListener('keydown', e => { if (e.key === 'Enter') fetchUniverse(true); });
document.getElementById('uni-sort').addEventListener('change', () => {
  state.universe_sort = document.getElementById('uni-sort').value;
  fetchUniverse(true);
});
document.getElementById('uni-county').addEventListener('keydown', e => { if (e.key === 'Enter') fetchUniverse(true); });
document.getElementById('uni-reset').addEventListener('click', () => {
  state.universe_q = ''; state.universe_state = ''; state.universe_specialty = '';
  state.universe_county = ''; state.universe_sort = 'providers';
  const qIn = document.getElementById('uni-q'); if (qIn) qIn.value = '';
  const stIn = document.getElementById('uni-state'); if (stIn) stIn.value = '';
  const spIn = document.getElementById('uni-specialty'); if (spIn) spIn.value = '';
  const coIn = document.getElementById('uni-county'); if (coIn) coIn.value = '';
  const soIn = document.getElementById('uni-sort'); if (soIn) soIn.value = 'providers';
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
const netOpen = new Set();       // expanded accordion cards (survives re-renders)
const netDetailCache = {};       // id -> last /api/network_detail payload
let netNewOpen = false;          // a "New network" placeholder card is on the list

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
  return multi ? `${countyName(name)} (${stateName(st)})` : countyName(name);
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
      // Unscored splits two ways: has members but never scored, vs. no
      // membership yet — "waiting for entities" only fits the second.
      const unscoredWithMembers = nets.filter(x => !x.score && (x.entity_count || 0) > 0).length;
      const emptyNets = nets.filter(x => !x.score && !(x.entity_count || 0)).length;
      const specs = [...new Set(nets.flatMap(x => x.specialties || []))].sort();
      const anyOpenSpec = nets.some(x => !(x.specialties && x.specialties.length));
      const reach = nets.reduce((t, x) => t + Number((x.overlap || {}).providers_here || 0), 0);
      const cells = [
        [nets.length, 'networks defined'],
        [scored, `scored${unscoredWithMembers ? ` · ${unscoredWithMembers} with members, unscored` : ''}${emptyNets ? ` · ${emptyNets} with no membership yet` : ''}`],
        [`<span class="cnt" title="${esc(states.map(stateName).join(' · '))}">${states.length}</span>`, 'states in the suite'],
        [anyOpenSpec ? 'all' : `<span class="cnt" title="${esc(specs.map(specialtyName).join(' · '))}">${specs.length}</span>`,
         'specialties across the suite'],
        [reach.toLocaleString(), 'roster providers within their geographies'],
      ];
      summary.innerHTML = `<div class="strip">` + cells.map(([v, k]) =>
        `<div class="s"><div class="v">${v}</div><div class="k">${esc(k)}</div></div>`).join('') +
        `</div><p class="hint">Click a network to expand it in place — definition, membership and the stored score, all in the card. The editor opens inside the card too; there is no separate panel. An amber left border means the card has no stored score yet.</p>`;
    }
  }
  paintStatus(state.log);
  if (netNewOpen) {
    const nc = document.createElement('div');
    nc.className = 'net-card open unscored';
    nc.id = 'net-new-card';
    nc.innerHTML = `
      <div class="net-head" aria-expanded="true">
        <span class="net-dot warn"></span>
        <div class="titles"><div class="nm">New network</div>
          <div class="net-chips"><span class="net-chip">Geography, specialties, radius rule and objective — defined in the form below, inside this card.</span></div></div>
        <span class="net-chevron">⌄</span></div>
      <div class="net-expand open"><div class="net-expand-inner"><div class="net-body">
        <div class="net-editor-slot" id="net-editor-slot-new"></div>
      </div></div></div>`;
    list.appendChild(nc);
  }
  for (const n of nets) {
    const card = document.createElement('div');
    const open = netOpen.has(n.id);
    card.className = 'net-card' + (open ? ' open' : '') + (!n.score ? ' unscored' : '');
    const geoBits = Object.entries(n.geo || {}).map(([st, cos]) =>
      cos && cos.length ? `${stateName(st)} · ${cos.length} counties (${cos.map(countyName).join(', ')})` : `${stateName(st)} · all counties`);
    const r = n.radius || {};
    const w = n.weights || {};
    const adeq = w.adequacy != null ? w.adequacy : '—';
    const acc = w.access != null ? w.access : (w.distance != null ? w.distance : '—');
    const ov = n.overlap || {};
    const staleChip = (n.score && n.score.stale)
      ? `<span class="net-chip amber" title="Stored score is out of date — ${esc((n.score.stale_reasons || ['something scored has since changed']).join(' · '))}">Stale · weighted ${n.score.weighted}</span>` : '';
    const scoreRight = n.score
      ? `<div class="net-score-big"><div class="big">${n.score.weighted}</div><div class="lbl">weighted</div></div>`
      : `<span class="net-chip amber">Not scored</span>`;
    card.innerHTML = `
      <div class="net-head" data-toggle="${n.id}" role="button" tabindex="0"
           aria-expanded="${open}" aria-label="Toggle ${esc(n.name)}">
        <span class="net-dot ${n.score ? 'ok' : 'warn'}" title="${n.score ? 'Scored' : 'Not scored'}"></span>
        <div class="titles"><div class="nm">${esc(n.name)}${staleChip}</div>
          <div class="net-chips">
            <span class="net-chip" title="${esc(geoBits.join(' · ') || 'no geography yet')}">${esc(geoBits.join(' · ') || 'no geography yet')}</span>
            <span class="net-chip">${(n.specialties && n.specialties.length) ? `${n.specialties.length} specialties` : 'all specialties'}</span>
            <span class="net-chip teal" title="Target LOBs — entities added here must hold one">${(n.lobs && n.lobs.length) ? esc(n.lobs.map(lobName).join(', ')) : 'all LOBs'}</span>
            <span class="net-chip">${esc(r.short ? r.short + ' — ' + r.text : 'radius rule not set')}</span>
            <span class="net-chip" title="This network's own objective weights. There is no suite-wide objective: each network carries its own adequacy / access balance.">Objective ${adeq} / ${acc}</span>
            <span class="net-chip">Entities in network: ${n.entity_count || 0}</span>
            <span class="net-chip" title="Suite weight — how much this network counts when its score is combined with the other networks. Not the adequacy / access objective.">suite weight ×${n.suite_weight}</span>
          </div></div>
        ${scoreRight}
        <span class="net-chevron">⌄</span></div>
      <div class="net-expand${open ? ' open' : ''}"><div class="net-expand-inner"><div class="net-body">
        <div class="net-def-grid">
          <div class="net-def-cell"><div class="k">Geography</div><div class="v">${esc(geoBits.join(' · ') || 'no geography yet')}</div></div>
          <div class="net-def-cell"><div class="k">Scope</div><div class="v">${(n.specialties && n.specialties.length) ? esc(n.specialties.map(specialtyName).join(', ')) : 'All specialties'}<br>
            <span class="sub2">LOBs: ${(n.lobs && n.lobs.length) ? esc(n.lobs.map(lobName).join(', ')) : 'all LOBs'}</span></div></div>
          <div class="net-def-cell"><div class="k">Radius &amp; objective</div><div class="v">${esc(r.short ? `${r.short} — ${r.text}` : 'radius rule not set')}<br>
            <span class="sub2">Adequacy ${adeq} / access ${acc} · suite weight ×${n.suite_weight}</span></div></div>
        </div>
        <div class="net-detail" id="net-detail-${n.id}"></div>
        <div class="net-editor-slot" id="net-editor-slot-${n.id}"></div>
        <div class="net-foot">
          <button class="small" data-edit="${n.id}">Edit definition</button>
          <button class="small danger" data-del="${n.id}">Delete</button>
          <span class="muted" style="font-size:11.5px">${Number(ov.providers_here || 0).toLocaleString()} providers within scope of the payer roster here · ${ov.entities || 0} ${(ov.entities || 0) === 1 ? 'entity reaches' : 'entities reach'} it (of ${Number(ov.providers_total || 0).toLocaleString()} contracted)</span>
        </div>
      </div></div></div>`;
    const head = card.querySelector('[data-toggle]');
    head.addEventListener('click', () => toggleNetCard(n.id));
    head.addEventListener('keydown', e => {
      if (e.key === 'Enter' || e.key === ' ') { e.preventDefault(); toggleNetCard(n.id); }
    });
    card.querySelector('[data-edit]').addEventListener('click', () => openNetEditor(n));
    card.querySelector('[data-del]').addEventListener('click', async () => {
      if (!confirm(`Delete network '${n.name}'?`)) return;
      const data = await api('/api/delete_network', { id: n.id });
      state.networks = data.networks || [];
      state.log = data.log || '';
      netOpen.delete(n.id); delete netDetailCache[n.id];
      renderNetworks();
    });
    list.appendChild(card);
  }
  restoreOpenDetails();
  mountNetEditor();
  fillOptNetworkSelect();
}

function toggleNetCard(id) {
  if (netOpen.has(id)) netOpen.delete(id); else netOpen.add(id);
  renderNetworks();
}

// Repaint (or fetch) the membership detail for every open card. Called after
// every renderNetworks() so expansion survives list refreshes; cached details
// repaint without a fetch, only a first open hits /api/network_detail.
function restoreOpenDetails() {
  for (const id of netOpen) {
    const box = document.getElementById('net-detail-' + id);
    if (!box) continue;
    if (netDetailCache[id]) paintNetDetail(id, box, netDetailCache[id]);
    else renderNetDetail(id);
  }
}

// ---- network membership: entities contracted INTO one network + its stored score ----
function paintNetDetail(id, box, data) {
  const net = data.network, r = data.radius, sc = data.scope_counts || {};
  const lobText = (net.lobs && net.lobs.length) ? ' (LOB: ' + net.lobs.map(lobName).join(', ') + ')' : ' (any LOB)';
  const zero = '<span class="lob-badge" style="background:#b45309;color:#fff">0 providers within scope</span>';
  const inScope = n2 => n2 === 1 ? '1 specialty' : n2 + ' specialties';
  const mine = data.entities.map(e => `<tr>
      <td>${esc(entityName(e.name))}</td>
      <td>${(e.lobs && e.lobs.length) ? esc(e.lobs.map(lobName).join(', ')) : '—'}</td>
      <td>${e.rows_in_scope ? '<strong>' + e.rows_in_scope + '</strong> providers within scope · ' + inScope(e.specialties_in_scope) : zero}</td>
      <td><button class="small ghost" data-netrm="${id}|${e.entity_id}">Remove</button></td></tr>`).join('');
  const cand = data.candidates.map(c => `<tr>
      <td>${esc(entityName(c.name))}</td>
      <td>${c.rows_in_scope ? '<strong>' + c.rows_in_scope + '</strong> providers within scope' : zero}</td>
      <td><button class="small" data-netadd="${id}|${c.entity_id}">+ Add</button></td></tr>`).join('');
  const score = data.score;
  const scoreHtml = score
    ? `<div class="table-scroll"><table class="payer-table" style="font-size:12px;margin-top:10px">
        <thead><tr><th title="stored score: recomputed only when you ask or when membership changes">Scored (stored)</th>
          <th>Adequacy</th><th>Access</th><th>Weighted</th><th>Cells</th>
          <th title="people living in the cells this network covers — the population adequacy and access are computed over">Members (people)</th>
          <th title="provider records inside the geography and specialties this network covers">Providers within scope</th>
          <th title="entities contracted into this network">Entities in network</th></tr></thead>
        <tbody><tr><td>${esc(score.scored_at)}${score.stale ? ' · ' + esc((score.stale_reasons || ['changed since scoring']).join(' · ')) : ''}</td>
          <td><strong>${score.adequacy}</strong></td><td><strong>${score.access}</strong></td>
          <td><strong>${score.weighted}</strong></td><td>${score.cells}</td>
          <td>${Number(score.members).toLocaleString()}</td><td>${Number(score.provider_rows).toLocaleString()}</td>
          <td>${score.entities}</td></tr></tbody></table></div>`
    : '<div class="muted" style="font-size:11.5px;margin-top:8px">No stored score yet — score this network to compute adequacy / access for exactly these entities.</div>';
  box.innerHTML = `
    <div class="net-mem-grid">
      <div>
        <div class="panel-title" style="font-size:12px">Contracted into this network
          <span class="muted">(${data.entities.length})</span></div>
        <div class="table-scroll"><table class="payer-table" style="font-size:12px"><thead><tr><th>Entity</th><th>LOB</th>
          <th title="provider records this entity has inside the geography and specialties this network covers">Providers within scope <span class="muted">(geography and specialty)</span></th><th></th></tr></thead>
          <tbody>${mine || '<tr><td colspan="4" class="muted">Nothing contracted into this network yet.</td></tr>'}</tbody></table></div>
      </div>
      <div>
        <div class="panel-title" style="font-size:12px">Add from the contracted roster${esc(lobText)}</div>
        <div class="table-scroll"><table class="payer-table" style="font-size:12px"><thead><tr><th>Roster entity</th><th>Providers within scope</th><th></th></tr></thead>
          <tbody>${cand || '<tr><td colspan="3" class="muted">No roster entity matches these LOBs.</td></tr>'}</tbody></table></div>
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

// Fresh detail from a mutation (membership add/remove, rescore): cache it and
// repaint the card if it is expanded. Expansion itself is toggleNetCard().
function openNetDetailPanel(id, detail) {
  if (!detail) return;
  netDetailCache[id] = detail;
  const box = document.getElementById('net-detail-' + id);
  if (box && netOpen.has(id)) paintNetDetail(id, box, detail);
}

async function renderNetDetail(id) {
  const box = document.getElementById('net-detail-' + id);
  if (!box) return;
  box.innerHTML = '<div class="muted" style="font-size:11.5px">loading network membership…</div>';
  const res = await fetch('/api/network_detail?id=' + encodeURIComponent(id));
  const data = await res.json();
  if (data.error) { box.innerHTML = `<div class="muted">${esc(data.error)}</div>`; return; }
  netDetailCache[id] = data;
  if (netOpen.has(id)) paintNetDetail(id, box, data);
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
  netNewOpen = !n;
  if (n) netOpen.add(n.id);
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
  // Rebuild the list (new placeholder card for a create, or the expanded card
  // for an edit) — renderNetworks() mounts the editor into its slot.
  renderNetworks();
  const slotEl = document.getElementById('net-editor-slot-' + (n ? n.id : 'new'));
  const cardEl = slotEl ? slotEl.closest('.net-card') : null;
  if (cardEl) cardEl.scrollIntoView({ behavior: 'smooth', block: 'start' });
}

// The editor panel is one static node whose listeners are bound once at load.
// Moving it (appendChild) into the card's editor slot preserves them; when no
// edit is active it is parked, hidden, in #net-editor-home. Called by
// renderNetworks() after every rebuild so the editor survives re-renders.
function mountNetEditor() {
  const panel = document.getElementById('net-editor-panel');
  if (!panel) return;
  if (!netEdit) {
    const home = document.getElementById('net-editor-home');
    if (home && panel.parentElement !== home) home.appendChild(panel);
    panel.style.display = 'none';
    return;
  }
  const slot = document.getElementById('net-editor-slot-' + (netEdit.id ? netEdit.id : 'new'));
  if (!slot) return;
  if (panel.parentElement !== slot) slot.appendChild(panel);
  panel.style.display = 'block';
}

function closeNetEditor() {
  netEdit = null;
  netNewOpen = false;
  renderNetworks();  // mountNetEditor() parks the panel back home, hidden
}

function renderNetStates() {
  const chips = document.getElementById('net-state-chips');
  chips.innerHTML = netEdit.states.map(s =>
    `<button class="lob-pill on" data-s="${esc(s)}" style="margin:0 4px 3px 0">${esc(stateName(s))} ×</button>`).join('');
  chips.querySelectorAll('button').forEach(b => b.addEventListener('click', () => {
    netEdit.states = netEdit.states.filter(s => s !== b.dataset.s);
    netEdit.counties = netEdit.counties.filter(c => !String(c).startsWith(b.dataset.s + ':'));
    renderNetStates(); renderNetChips(); updateNetCountyList();
  }));
  const roll = state.universe_rollup || {};
  const list = document.getElementById('net-state-list');
  list.innerHTML = (roll.states || []).filter(s => !netEdit.states.includes(s))
    .map(s => `<option value="${esc(s)}">${esc(stateName(s))}</option>`).join('');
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
  // Specialties are stored snake_case; show them as display names.
  const display = v => key === 'specialties' ? specialtyName(v)
    : key === 'lobs' ? lobName(v) : v;
  el.innerHTML = vocab.map(v =>
    `<button class="lob-pill${netEdit[key].includes(v) ? ' on' : ''}" data-v="${esc(v)}" title="${esc(v)}" style="margin:0 4px 3px 0">${esc(display(v))}</button>`).join('');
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
document.getElementById('net-cancel').addEventListener('click', closeNetEditor);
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
  const savedId = payload.id;
  netEdit = null;
  netNewOpen = false;
  if (savedId) { netOpen.add(savedId); delete netDetailCache[savedId]; }
  renderNetworks();
});

// ── optimization (O3): suite optimization ──
let suitePlan = null;      // the last suite plan rendered — apply writes exactly this
let suiteRunning = false;  // a run is in flight: the button waits, the panel streams
let suiteTimer = null;     // the live-run poll timer

function suiteMoveTable(moves) {
  const badges = ls => (ls || []).map(l => `<span class="lob-badge">${esc(lobName(l))}</span>`).join(' ')
    || '<span class="lob-badge no-lob">none</span>';
  return '<div class="table-scroll"><table class="payer-table compact plan-table" style="font-size:12.5px"><thead><tr>'
    + '<th>#</th><th>Entity</th><th>Action</th><th>LoB</th><th class="num">Score gain</th><th class="num">Cost</th><th class="num">Net gain</th></tr></thead><tbody>'
    + moves.map((m, i) => `<tr><td>${i + 1}</td><td class="nm"><b>${planNameHtml(m.entity)}</b></td>`
      + `<td>${m.action === 'extend' ? '<span class="lob-badge">extend</span>' : '<span class="lob-badge">contract</span>'}</td>`
      + `<td>${m.lob ? badges([m.lob]) : '<span class="muted">any</span>'}</td>`
      + `<td class="num">+${Number(m.score_delta).toFixed(2)}</td><td class="num">-${Number(m.cost).toFixed(2)}</td>`
      + `<td class="num"><b>+${Number(m.gain).toFixed(2)}</b></td></tr>`).join('')
    + '</tbody></table></div>';
}

// The finished record's freshness lives on the progress envelope
// (stale / proposal_id), not inside `result` — fold it in before rendering
// so Apply disables and the stale banner shows on live and re-attached runs.
function suitePlanFrom(rec) {
  const plan = rec.result || rec;
  if (rec.stale !== undefined) plan.stale = rec.stale;
  if (rec.proposal_id !== undefined && plan.proposal_id === undefined) plan.proposal_id = rec.proposal_id;
  if (rec.searched_at !== undefined && plan.searched_at === undefined) plan.searched_at = rec.searched_at;
  return plan;
}

function renderSuitePlan(data) {
  const box = document.getElementById('suite-plan');
  const st = document.getElementById('suite-status');
  suitePlan = data.error ? null : data;
  if (!box) return;
  if (data.error) {
    if (st) st.textContent = '';
    box.innerHTML = `<div class="muted" style="margin-top:10px">${esc(data.error)}</div>`;
    updateContinueBtn();
    return;
  }
  const moves = data.moves || [];
  const nets = data.networks || {};
  const moveHtml = moves.length
    ? suiteMoveTable(moves)
    : `<div class="muted" style="padding:8px 0">No proposed contract beats its cost — the roster is already at its optimum under this cost model.</div>`;
  const netRows = Object.entries(nets).map(([id, n]) => {
    const d = Number(n.score_after) - Number(n.score_before);
    return `<tr><td><b>${esc(n.name)}</b></td><td>${Number(n.suite_weight).toFixed(1)}</td>`
      + `<td>${Number(n.score_before).toFixed(2)} → <b>${Number(n.score_after).toFixed(2)}</b></td>`
      + `<td class="num">${d >= 0 ? '+' : ''}${d.toFixed(2)}</td>`
      + `<td>${n.members_before} → ${n.members_after}</td></tr>`;
  }).join('');
  const netHtml = netRows
    ? '<div class="table-scroll"><table class="payer-table compact plan-table" style="font-size:12.5px"><thead><tr>'
      + '<th>Network</th><th>Weight</th><th>Weighted score</th><th class="num">Δ</th><th>Entities in network</th></tr></thead><tbody>'
      + netRows + '</tbody></table></div>'
    : '';
  const pills = id => {
    const f = (data.final_membership || {})[id] || (nets[id] ? nets[id].final : []) || [];
    return f.map(n => `<span class="lob-badge" title="${esc(n)}">${esc(planName(n))}</span>`).join(' ') || '<span class="muted">empty</span>';
  };
  const finalHtml = Object.entries(nets).map(([id, n]) =>
    `<div style="margin-bottom:8px"><div class="muted" style="font-size:11.5px;margin-bottom:3px">${esc(n.name)}</div><div>${pills(id)}</div></div>`).join('');
  box.innerHTML = `
    <div class="strip" style="margin-top:14px">
      <div class="s"><div class="v">${data.network_count}</div><div class="k">networks in suite</div></div>
      <div class="s"><div class="v">${data.contracted_before} → ${data.contracted_after}</div><div class="k">contracted entities if applied</div></div>
      <div class="s"><div class="v">${data.candidate_universe}</div><div class="k">candidate universe (reach-cut)</div></div>
      <div class="s" title="Weighted average on 0–100: Σ (weight × score) / Σ weights − contract costs"><div class="v">${Number(data.objective_before).toFixed(1)} → ${Number(data.objective_after).toFixed(1)}</div><div class="k">collective objective</div></div>
    </div>
    <h3 style="font-size:13px; margin:18px 0 4px">Plan — ordered contract moves</h3>
    ${moveHtml}
    <h3 style="font-size:13px; margin:18px 0 4px">Per-network outcome</h3>
    ${netHtml}
    <h3 style="font-size:13px; margin:18px 0 4px">Final membership</h3>
    ${finalHtml}
    <p style="margin-top:18px">
      <span class="muted">objective ${Number(data.objective_before).toFixed(2)} → <b>${Number(data.objective_after).toFixed(2)}</b></span>
      <button id="suite-apply" class="btn" style="margin-left:12px" ${(moves.length && !data.stale) ? '' : 'disabled'}>Apply plan</button>
      <button id="suite-export" class="btn ghost" style="margin-left:8px" ${moves.length ? '' : 'disabled'}>Download plan (CSV)</button>
      ${data.stale ? '<span class="stale-warn" style="margin-left:10px">stale — inputs changed since this plan was searched; re-run to refresh</span>' : ''}
    </p>`;
  if (st) {
    const when = data.searched_at ? ` · searched ${data.searched_at}` : '';
    st.textContent = data.stale
      ? `stale — inputs changed since this plan was searched (searched in ${data.elapsed}s${when}); re-run to refresh`
      : (data.continued_from
        ? `continuation of ${data.continued_from} — searched in ${data.elapsed}s${when}`
        : `searched in ${data.elapsed}s${when}`);
    st.className = data.stale ? 'stale-warn' : 'muted';
  }
  const applyBtn = document.getElementById('suite-apply');
  if (applyBtn) applyBtn.addEventListener('click', applySuite);
  const exportBtn = document.getElementById('suite-export');
  if (exportBtn) exportBtn.addEventListener('click', () => {
    downloadCsv('suite-plan.csv',
      [['#', 'Entity', 'Action', 'LoB', 'Score gain', 'Cost', 'Net gain']]
        .concat(moves.map((m, i) => [i + 1, entityName(m.entity), m.action,
          m.lob ? lobName(m.lob) : 'any', Number(m.score_delta).toFixed(2),
          Number(m.cost).toFixed(2), Number(m.gain).toFixed(2)])));
  });
  updateContinueBtn();
}

// The Continue button lives with the top controls: live only while a
// finished, un-applied plan with at least one move sits on the panel.
function updateContinueBtn() {
  const btn = document.getElementById('suite-continue');
  if (!btn) return;
  const ok = !suiteRunning && !!suitePlan && !!suitePlan.run_id && !suitePlan.stale
    && (suitePlan.moves || []).length > 0;
  btn.disabled = !ok;
  btn.title = ok ? 'Search the Rounds count more proposed contracts from this plan'
                 : 'Available once a plan with moves is on the panel';
}

function renderSuiteProgress(rec, baseMoves) {
  const box = document.getElementById('suite-plan');
  const st = document.getElementById('suite-status');
  if (!box) return;
  // A continuation shows the parent plan first, then appends the new moves.
  const base = (rec.base_moves && rec.base_moves.length) ? rec.base_moves
    : (baseMoves || []);
  const moves = base.concat(rec.moves || []);
  const obj = rec.objective_before != null && rec.objective_now != null
    ? `${Number(rec.objective_before).toFixed(1)} → <b>${Number(rec.objective_now).toFixed(1)}</b>`
    : (rec.objective_now != null ? `<b>${Number(rec.objective_now).toFixed(1)}</b>` : '—');
  if (st) st.textContent = rec.phase === 'preparing'
    ? 'preparing — loading the networks and cutting the candidate set…'
    : (rec.continued_from
      ? `continuing ${rec.continued_from} — ${moves.length} contract${moves.length === 1 ? '' : 's'} in the plan · ${rec.elapsed}s elapsed`
      : `searching — ${moves.length} contract${moves.length === 1 ? '' : 's'} added to the plan · ${rec.elapsed}s elapsed`);
  box.innerHTML = `
    <div class="strip" style="margin-top:14px">
      <div class="s"><div class="v">${rec.network_count}</div><div class="k">networks in suite</div></div>
      <div class="s"><div class="v">${moves.length}</div><div class="k">contracts in plan</div></div>
      <div class="s"><div class="v">${rec.candidate_universe == null ? '…' : rec.candidate_universe}</div><div class="k">candidate universe (reach-cut)</div></div>
      <div class="s" title="Weighted average on 0–100: Σ (weight × score) / Σ weights − contract costs"><div class="v">${obj}</div><div class="k">collective objective (live)</div></div>
    </div>
    <h3 style="font-size:13px; margin:18px 0 4px">Plan — builds as each contract clears its cost</h3>
    ${moves.length ? suiteMoveTable(moves)
      : '<div class="muted" style="padding:8px 0">Searching… the first contract appears here the moment its gain beats its cost.</div>'}
    <p class="muted" style="margin-top:10px; font-size:12px">The app stays responsive while this runs — this panel refreshes as the search adds each move to the plan. The full report (per-network outcome, final membership, Apply) lands when the search ends.</p>`;
}

async function startSuiteRun(body, baseMoves) {
  if (suiteRunning) return;
  const box = document.getElementById('suite-plan');
  if (!baseMoves) { suitePlan = null; if (box) box.innerHTML = ''; }
  suiteRunning = true;
  const btn = document.getElementById('suite-run');
  if (btn) { btn.disabled = true; btn.textContent = 'Optimizing…'; }
  const cb = document.getElementById('suite-continue');
  if (cb) cb.disabled = true;
  pendingAction = 'optimizing suite'; paintStatus(state.log || '');
  let start;
  try {
    const res = await fetch('/api/optimize_suite', {
      method: 'POST', headers: {'Content-Type': 'application/json'},
      body: JSON.stringify(body)});
    start = await res.json();
  } catch (e) {
    start = { error: 'could not reach the server' };
  }
  if (!start.run) {
    renderSuitePlan({ error: start.error || 'the suite optimization could not start' });
    finishSuiteRun();
    return;
  }
  if (start.already_running) {
    // A run is already in flight (another tab, or a click before a reload):
    // join its live stream instead of starting a second one.
    const st0 = document.getElementById('suite-status');
    if (st0) st0.textContent = 'joining the run already in progress…';
  }
  watchSuiteRun(start.run, baseMoves || []);
}

function watchSuiteRun(runId, baseMoves) {
  // Poll the live run: the plan renders as it builds, and the finished record
  // carries the full proposal the Apply button writes.
  const poll = async () => {
    let rec;
    try {
      const r = await fetch('/api/optimize_suite_progress?run=' + encodeURIComponent(runId));
      rec = await r.json();
    } catch (e) {
      rec = null;                          // a transient blip: keep polling
    }
    if (!rec) { suiteTimer = setTimeout(poll, 1200); return; }
    if (rec.error && rec.finished === undefined) {
      // a terminal refusal without a finished flag — e.g. 404 unknown run
      // after a server restart: stop polling and show it.
      renderSuitePlan({ error: rec.error });
      finishSuiteRun();
      return;
    }
    if (rec.finished) {
      renderSuitePlan(rec.error ? { error: rec.error } : suitePlanFrom(rec));
      finishSuiteRun();
      return;
    }
    renderSuiteProgress(rec, baseMoves);
    pendingAction = 'optimizing suite'; paintStatus(state.log || '');
    suiteTimer = setTimeout(poll, 600);
  };
  poll();
}

function suiteRounds() {
  return Math.max(1, Math.min(200, Number(document.getElementById('suite-rounds').value || 20)));
}

async function runSuite() {
  await startSuiteRun({
    contract_cost: Number(document.getElementById('suite-cost').value || 0.01),
    extend_cost: Number(document.getElementById('suite-extend-cost').value || 0.005),
    max_moves: suiteRounds(),
  }, null);
}

// Continue the displayed plan: search the Rounds count MORE contracts from
// where the parent plan left off; the merged plan keeps the parent's moves
// and appends new ones.
async function continueSuite() {
  if (suiteRunning || !suitePlan || !suitePlan.run_id) return;
  const n = suiteRounds();
  const base = (suitePlan.moves || []).slice();
  // Show the parent plan at once, then let the new contracts append to it.
  renderSuiteProgress({
    phase: 'searching', moves: [], objective_before: suitePlan.objective_before,
    objective_now: suitePlan.objective_after, network_count: suitePlan.network_count,
    candidate_universe: suitePlan.candidate_universe,
    continued_from: suitePlan.run_id, elapsed: 0,
  }, base);
  await startSuiteRun({
    contract_cost: Number(document.getElementById('suite-cost').value || 0.01),
    extend_cost: Number(document.getElementById('suite-extend-cost').value || 0.005),
    continue_from: suitePlan.run_id, max_moves: n,
  }, base);
}

// Page load: re-attach to the last run so a refresh restores the plan
// instead of blanking the panel. Active run → join and stream; finished
// un-applied run → render it with Apply and the continue control.
async function attachLatestSuiteRun() {
  let rec;
  try {
    const r = await fetch('/api/optimize_suite_latest');
    rec = await r.json();
  } catch (e) {
    return;
  }
  if (!rec || !rec.run_id) return;
  if (rec.finished) {
    if (rec.error) return;
    renderSuitePlan(suitePlanFrom(rec));
    const st = document.getElementById('suite-status');
    if (st) {
      const when = rec.searched_at ? ' · searched ' + rec.searched_at : '';
      st.textContent = rec.stale
        ? 'restored the last run — stale, inputs changed since it was searched; re-run to refresh' + when
        : 'restored the last run — searched in ' + rec.elapsed + 's' + when;
      st.className = rec.stale ? 'stale-warn' : 'muted';
    }
    return;
  }
  suiteRunning = true;
  const btn = document.getElementById('suite-run');
  if (btn) { btn.disabled = true; btn.textContent = 'Optimizing…'; }
  pendingAction = 'optimizing suite'; paintStatus(state.log || '');
  const st0 = document.getElementById('suite-status');
  if (st0) st0.textContent = 'joining the run already in progress…';
  watchSuiteRun(rec.run_id, rec.base_moves || []);
}
attachLatestSuiteRun();

function finishSuiteRun() {
  suiteRunning = false;
  if (suiteTimer) { clearTimeout(suiteTimer); suiteTimer = null; }
  const btn = document.getElementById('suite-run');
  if (btn) { btn.disabled = false; btn.textContent = 'Optimize suite'; }
  updateContinueBtn();
  pendingAction = null;
  paintStatus(state.log || '');
}

async function applySuite() {
  if (!suitePlan) return;
  if (!confirm('Apply this plan? It writes contracts and membership and rescores every network.')) return;
  const st = document.getElementById('suite-status');
  if (st) st.textContent = 'applying plan + rescore…';
  const data = await api('/api/apply_suite_plan', {
    moves: suitePlan.moves,
    final_membership: suitePlan.final_membership,
    run_id: suitePlan.run_id || null,
    proposal_id: suitePlan.proposal_id || null,
  });
  if (!data.ok) {
    if (st) st.textContent = data.error || data.message || 'apply failed';
    return;
  }
  state.log = data.message || state.log;
  suitePlan = null;
  const box = document.getElementById('suite-plan');
  if (box) box.innerHTML = '';
  updateContinueBtn();
  if (st) st.textContent = data.message || 'applied';
  await fetchNetworks();
}

document.getElementById('suite-run').addEventListener('click', runSuite);
document.getElementById('suite-continue').addEventListener('click', continueSuite);

// ── optimization (O2): per-network membership search ──
let optnetPlan = null;   // the last plan rendered — apply writes exactly this

function fillOptNetworkSelect() {
  const sel = document.getElementById('optnet-select');
  if (!sel) return;
  const prev = sel.value;
  sel.innerHTML = (state.networks || []).map(n =>
    `<option value="${n.id}">${esc(n.name)}</option>`).join('');
  if (prev && [...sel.options].some(o => o.value === prev)) sel.value = prev;
}

function renderOptPlan(data) {
  const box = document.getElementById('optnet-plan');
  const st = document.getElementById('optnet-status');
  optnetPlan = data;
  if (!box) return;
  if (data.error) {
    if (st) st.textContent = '';
    box.innerHTML = `<div class="muted" style="margin-top:10px">${esc(data.error)}</div>`;
    return;
  }
  const moves = data.moves || [];
  const moveHtml = moves.length
    ? '<div class="table-scroll"><table class="payer-table compact plan-table" style="font-size:12.5px"><thead><tr>'
      + '<th>#</th><th>Move</th><th class="num">Δ weighted</th></tr></thead><tbody>'
      + moves.map((m, i) => m.action === 'add'
          ? `<tr><td>${i + 1}</td><td class="nm"><b>Add</b> ${planNameHtml(m.entity)}</td><td class="num">+${Number(m.delta).toFixed(2)}</td></tr>`
          : `<tr><td>${i + 1}</td><td class="nm"><b>Swap</b> out ${planNameHtml(m.out)} → in ${planNameHtml(m.in)}</td><td class="num">+${Number(m.delta).toFixed(2)}</td></tr>`).join('')
      + '</tbody></table></div>'
    : `<div class="muted" style="padding:8px 0">No improving move — the current membership is already optimal within the eligible set${data.enable_swaps ? ' (adds + swaps considered)' : ' (adds only)'}.</div>`;
  const pills = ns => (ns || []).map(n => `<span class="lob-badge" title="${esc(n)}">${esc(planName(n))}</span>`).join(' ') || '<span class="muted">empty</span>';
  const delta = Number(data.score_delta || 0);
  const reach = (data.out_of_reach || []);
  box.innerHTML = `
    <div class="strip" style="margin-top:14px">
      <div class="s"><div class="v">${(data.start || []).length} → ${(data.final || []).length}</div><div class="k">entities, start → final</div></div>
      <div class="s"><div class="v">${(data.eligible || []).length}</div><div class="k">eligible (roster ∩ LOBs)</div></div>
      <div class="s"><div class="v">${moves.length}</div><div class="k">moves proposed</div></div>
      <div class="s"><div class="v">${delta >= 0 ? '+' : ''}${delta.toFixed(2)}</div><div class="k">weighted score delta</div></div>
    </div>
    <h3 style="font-size:13px; margin:18px 0 4px">Plan — ordered moves</h3>
    ${moveHtml}
    <h3 style="font-size:13px; margin:18px 0 4px">Starting membership</h3>
    <div>${pills(data.start)}</div>
    <h3 style="font-size:13px; margin:18px 0 4px">Final membership</h3>
    <div>${pills(data.final)}</div>
    ${reach.length ? `<p class="hint" style="margin-top:12px">${reach.length} eligible ${reach.length === 1 ? 'entity is' : 'entities are'} outside this network's reach — no provider within reach of a member cell: ${reach.map(n => esc(planName(n))).join(', ')}.</p>` : ''}
    <p style="margin-top:18px">
      <span class="muted">weighted ${pct(data.score_before)} → <b>${pct(data.score_after)}</b></span>
      <button id="optnet-apply" class="btn" style="margin-left:12px" ${(moves.length && !data.stale) ? '' : 'disabled'}>Apply plan</button>
      <button id="optnet-export" class="btn ghost" style="margin-left:8px" ${moves.length ? '' : 'disabled'}>Download plan (CSV)</button>
      ${data.stale ? '<span class="stale-warn" style="margin-left:10px">stale — inputs changed since this plan was searched; re-run to refresh</span>' : ''}
    </p>`;
  if (st) st.textContent = `searched in ${data.elapsed}s`;
  const applyBtn = document.getElementById('optnet-apply');
  if (applyBtn) applyBtn.addEventListener('click', applyOptNet);
  const exportBtn = document.getElementById('optnet-export');
  if (exportBtn) exportBtn.addEventListener('click', () => {
    downloadCsv('network-plan.csv',
      [['#', 'Move', 'Entity', 'Δ weighted']]
        .concat(moves.map((m, i) => m.action === 'add'
          ? [i + 1, 'Add', entityName(m.entity), Number(m.delta).toFixed(2)]
          : [i + 1, 'Swap out → in', `${entityName(m.out)} → ${entityName(m.in)}`, Number(m.delta).toFixed(2)])));
  });
}

async function runOptNet() {
  const sel = document.getElementById('optnet-select');
  const st = document.getElementById('optnet-status');
  const box = document.getElementById('optnet-plan');
  const id = sel ? sel.value : '';
  if (!id) { if (st) st.textContent = 'Save a network first.'; return; }
  optnetPlan = null;
  box.innerHTML = '';
  if (st) st.textContent = 'searching membership… (the app is busy until it returns)';
  const data = await api('/api/optimize_network', {
    id: Number(id),
  });
  renderOptPlan(data.result || data);
}

async function applyOptNet() {
  if (!optnetPlan) return;
  if (!confirm('Apply this plan? It writes the membership and rescores the network.')) return;
  const st = document.getElementById('optnet-status');
  if (st) st.textContent = 'applying plan + rescore…';
  const data = await api('/api/apply_network_plan', {
    id: optnetPlan.network_id,
    final: optnetPlan.final,
    proposal_id: optnetPlan.proposal_id || null,
  });
  if (!data.ok) {
    if (st) st.textContent = data.error || data.message || 'apply failed';
    return;
  }
  state.log = data.message || state.log;
  optnetPlan = null;
  const box = document.getElementById('optnet-plan');
  if (box) box.innerHTML = '';
  const rc = data.rescore || {};
  if (st) st.textContent = rc.error
    ? `membership applied, but the rescore failed: ${rc.error}`
    : `applied + rescored in ${rc.elapsed}s — adequacy ${pct(rc.adequacy)} · access ${pct(rc.access)} · weighted ${pct(rc.weighted)}`;
  await fetchNetworks();
}

// Page load: re-attach to the last durable per-network proposal for the
// selected network, so a refresh or a server restart restores the plan
// instead of blanking the panel.
async function attachLatestOptNet() {
  const sel = document.getElementById('optnet-select');
  const id = sel ? sel.value : '';
  if (!id) return;
  let data;
  try {
    const r = await fetch('/api/optimize_network_latest?id=' + encodeURIComponent(id));
    data = await r.json();
  } catch (e) {
    return;
  }
  if (!data || !data.network_id) return;
  renderOptPlan(data);
  const st = document.getElementById('optnet-status');
  if (st) {
    st.textContent = data.stale
      ? 'restored the last plan — stale, re-run to refresh'
      : 'restored the last plan — searched in ' + data.elapsed + 's';
    st.className = data.stale ? 'stale-warn' : 'muted';
  }
}

document.getElementById('optnet-run').addEventListener('click', runOptNet);

refresh();
fetchNetworks().then(attachLatestOptNet);
</script>
</body>
</html>
"""


# Pre-encoded shell + its ETag, computed once at import: every page load used
# to re-encode the 170 KB document and resend it whole (Cache-Control: no-store).
# Now a repeat visit revalidates with If-None-Match and gets a 304.
_HTML_BYTES = HTML.encode()
_HTML_ETAG = '"' + hashlib.sha1(_HTML_BYTES).hexdigest()[:16] + '"'


def _etag_for(data: bytes) -> str:
    return '"' + hashlib.sha1(data).hexdigest()[:16] + '"'


# The Optimization section returned with O2 (2026-12-16): per-network membership
# search (_optimize_network), plan apply (_apply_network_plan) and the two O
# endpoints, built on the per-network engine model (owner decision 2026-12-09,
# HISTORY §1; S7b stays deferred behind its triggers). The old shared-roster
# shape it replaces lived at commit dab823e: git show dab823e:src/roster_optimizer/web_app.py.
# Networks scoring (_score_network) builds its own engine per network from SQLite
# (reusing a fingerprint-keyed engine cache between rescores); the optimizer
# shares that acquisition (_acquire_network_engine) and restores the saved
# membership after every search, so a plan is a proposal and the scoring pass
# never sees search state. What remains here is the data layer: SQLite answers
# every listing.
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
                    # state/county are stored lowercase; plain GROUP BY rides the
                    # (state, county) index in order. lower(state) forced a temp
                    # B-tree over all 2.17M members (1.76 s vs 0.21 s).
                    for st, ct, n in conn.execute(
                            "SELECT state, county, COUNT(*) FROM members GROUP BY 1,2"):
                        census[(str(st).lower(), str(ct).lower())] = int(n)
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
                    entities_total = conn.execute("SELECT COUNT(*) FROM entities").fetchone()[0]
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
                self._nat_rollup = {"entities": int(entities),
                                    # entities without any provider record are
                                    # browsable in the count but never listed —
                                    # the UI says so instead of hiding the gap.
                                    "entities_total": int(entities_total),
                                    "providers": int(providers),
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
            # Stored lowercase and the param is lowercased below: plain equality
            # uses idx_providers_state_county (lower() full-scanned providers).
            where.append("p.state = ?")
            params.append(state.strip().lower())
        if specialty:
            where.append("p.specialty = ?")
            params.append(specialty)
        if county:
            where.append("p.county = ?")
            params.append(county.strip().lower())
        w = " AND ".join(where)
        order = self.UNIVERSE_SORTS.get(str(sort), self.UNIVERSE_SORTS["providers"])
        # Provider-level conditions reused for the page detail query so that when the
        # user narrows by state/county/specialty, the displayed counts+counties are the
        # matching ones (not the entity's national footprint).
        pcond, pparams = ["1=1"], []
        if state:
            pcond.append("state = ?")
            pparams.append(state.strip().lower())
        if specialty:
            pcond.append("specialty = ?")
            pparams.append(specialty)
        if county:
            pcond.append("county = ?")
            pparams.append(county.strip().lower())
        pw = " AND ".join(pcond)

        conn = sqlite3.connect(str(self.db_path))
        try:
            total = conn.execute(
                f"SELECT COUNT(DISTINCT e.id) FROM entities e "
                f"JOIN providers p ON p.entity_id = e.id WHERE {w}", params).fetchone()[0]
            # GROUP BY e.id only: name/lobs are functionally dependent on id,
            # and grouping by all three forced a temp B-tree over every entity
            # (head 1.07 s vs 0.18 s on the national DB).
            head = conn.execute(
                f"SELECT e.id, e.name, e.lobs, COUNT(*) AS n FROM entities e "
                f"JOIN providers p ON p.entity_id = e.id WHERE {w} "
                f"GROUP BY e.id ORDER BY {order} LIMIT ? OFFSET ?",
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

    def _provenance(self) -> dict:
        """Data provenance for the header / provenance line: read from
        `build_info` when the app runs on a built database, derived from
        the loaded frames otherwise. Display only — never a scoring input."""
        if self.db_path is not None:
            try:
                conn = sqlite3.connect(str(self.db_path))
                try:
                    rows = dict(conn.execute("SELECT key, value FROM build_info").fetchall())
                finally:
                    conn.close()
            except sqlite3.Error:
                rows = {}
            if rows:
                def _int(key: str, default: int = 0) -> int:
                    try:
                        return int(rows.get(key, default) or default)
                    except (TypeError, ValueError):
                        return default
                return {
                    "source": rows.get("source") or None,
                    "built_at": rows.get("built_at") or None,
                    "fingerprint": rows.get("fingerprint") or None,
                    "schema_version": rows.get("schema_version") or None,
                    "entities": _int("entities"),
                    "members": _int("members"),
                    "providers": _int("providers"),
                }
        return {
            "source": "synthetic precursor (dev build)",
            "built_at": None,
            "fingerprint": None,
            "schema_version": None,
            "entities": int(self.pool["entity"].nunique()) if self.pool is not None else 0,
            "members": int(len(self.members)) if self.members is not None else 0,
            "providers": int(len(self.pool)) if self.pool is not None else 0,
        }

    def state_json(self, log=""):
        payer_roster = []
        _lob_counts: dict[str, int] = {}
        # One roster-table read per response: the payer_roster property reloads
        # from SQLite on every access, so bind it once here.
        roster_frame = self.payer_roster
        roster_ids = [int(float(r["entity_id"])) for _, r in roster_frame.iterrows()
                      if r.get("entity_id") is not None]
        net_counts = _roster_network_counts(self.db_path, roster_ids)
        net_ids = sorted({i["id"] for rec in net_counts.values() for i in rec["in_networks"]})
        # The rail's per-network numbers are unions across the network's entities,
        # computed here from the stored id sets — never sums of per-entity counts.
        net_servicing = _network_service_aggregates(self.db_path, net_ids)
        for _, r in roster_frame.iterrows():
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
            "network_servicing": {str(k): v for k, v in sorted(net_servicing.items())},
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
            "provenance": self._provenance(),
            "log": log,
        }


def _scope_signature(scope: dict | None) -> tuple:
    """(states, counties, pairs, whole_states) as stored: two scopes mean the
    same data load iff these match. `None` counties means every county in
    those states; the pair form is authoritative when present."""
    if not scope:
        return ((), (), frozenset(), frozenset())
    counties = scope.get("counties")
    return (tuple(sorted(scope.get("states") or [])),
            None if not counties else tuple(sorted(counties)),
            frozenset(scope.get("pairs") or ()),
            frozenset(scope.get("whole_states") or ()))


class OptimizerHandler(BaseHTTPRequestHandler):
    server_version = "RosterOptimizer/1.0"
    protocol_version = "HTTP/1.1"

    def log_message(self, format, *args):  # noqa: A002
        return  # keep console clean

    # ---- plumbing ----

    @property
    def app_state(self) -> _State:
        return self.server.app_state  # type: ignore[attr-defined,no-any-return]

    @property
    def lock(self) -> threading.Lock:
        return self.server.app_lock  # type: ignore[attr-defined,no-any-return]

    def _send_bytes(self, status: int, body: bytes, content_type: str,
                    cache_control: str = "no-store", etag: str | None = None):
        """Send raw bytes, gzip-compressed when the client accepts it.

        With an `etag`, a matching If-None-Match answers 304 with no body —
        the app shell and docs assets are static, so repeat visits cost one
        header round-trip instead of the full (170 KB) document. API JSON
        stays no-store and etag-free.
        """
        if etag and self.headers.get("If-None-Match") == etag:
            self.send_response(304)
            self.send_header("ETag", etag)
            self.send_header("Cache-Control", cache_control)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        if (status == 200 and len(body) > 1024
                and "gzip" in (self.headers.get("Accept-Encoding") or "")):
            body = gzip.compress(body, compresslevel=6)
            encoding = "gzip"
        else:
            encoding = None
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        if encoding:
            self.send_header("Content-Encoding", encoding)
        if etag:
            self.send_header("ETag", etag)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", cache_control)
        self.end_headers()
        self.wfile.write(body)

    def _send_json(self, status: int, payload: dict):
        self._send_bytes(status, json.dumps(payload).encode(), "application/json")

    def _send_html(self, status: int, html: str):
        self._send_bytes(status, html.encode(), "text/html; charset=utf-8")

    def _read_body(self) -> dict:
        length = int(self.headers.get("Content-Length", "0") or 0)
        if length <= 0:
            return {}
        raw = self.rfile.read(length)
        try:
            return json.loads(raw)  # type: ignore[no-any-return]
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
            self._send_bytes(200, _HTML_BYTES, "text/html; charset=utf-8",
                             cache_control="no-cache", etag=_HTML_ETAG)
            return
        if path == "/docs":
            # The standalone explainer was retired 2026-12-01: Documentation now
            # lives in the app (Hardware Stack / Data Layer sub-tabs).
            self.send_response(302)
            self.send_header("Location", "/#docs")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        if path == "/assets/architecture":
            data = architecture_html_bytes()
            if data is None:
                self._send_json(404, {"error": "docs asset not installed",
                                      "path": "docs/assets/architecture_diagram.html"})
                return
            self._send_bytes(200, data, "text/html; charset=utf-8",
                             cache_control="public, max-age=86400", etag=_etag_for(data))
            return
        if path == "/assets/engine-tour":
            data = engine_tour_html_bytes()
            if data is None:
                self._send_json(404, {"error": "docs asset not installed",
                                      "path": "docs/learning/engine_tour.html"})
                return
            self._send_bytes(200, data, "text/html; charset=utf-8",
                             cache_control="public, max-age=86400", etag=_etag_for(data))
            return
        if path == "/assets/parallel-sections":
            data = parallel_sections_html_bytes()
            if data is None:
                self._send_json(404, {"error": "docs asset not installed",
                                      "path": "docs/learning/parallel_sections.html"})
                return
            self._send_bytes(200, data, "text/html; charset=utf-8",
                             cache_control="public, max-age=86400", etag=_etag_for(data))
            return
        if path == "/assets/search-strategy":
            data = search_strategy_html_bytes()
            if data is None:
                self._send_json(404, {"error": "docs asset not installed",
                                      "path": "docs/learning/search_strategy.html"})
                return
            self._send_bytes(200, data, "text/html; charset=utf-8",
                             cache_control="public, max-age=86400", etag=_etag_for(data))
            return
        if path == "/assets/demo-agenda":
            data = demo_agenda_md_bytes()
            if data is None:
                self._send_json(404, {"error": "docs asset not installed",
                                      "path": "docs/presentation_agenda_2027-01-06.md"})
                return
            self._send_bytes(200, data, "text/markdown; charset=utf-8",
                             cache_control="public, max-age=86400", etag=_etag_for(data))
            return
        if path == "/assets/agenda-opener":
            data = agenda_opener_svg_bytes()
            if data is None:
                self._send_json(404, {"error": "docs asset not installed",
                                      "path": "docs/assets/agenda_opener.svg"})
                return
            self._send_bytes(200, data, "image/svg+xml; charset=utf-8",
                             cache_control="public, max-age=86400", etag=_etag_for(data))
            return
        if path == "/api/state":
            with self.lock:
                self._send_json(200, self.app_state.state_json())
            return
        if path == "/api/table_counts":
            # Live row counts for the Data Layer docs tab — read at request
            # time, never hardcoded (the tab once showed '—' for 10 tables).
            db_path = getattr(self.server, "app_db_path", None)
            counts: dict[str, int] = {}
            schema_version = None
            if db_path:
                conn = sqlite3.connect(str(db_path))
                try:
                    present = {r[0] for r in conn.execute(
                        "SELECT name FROM sqlite_master WHERE type = 'table'")}
                    for name in _TABLE_COUNTS:
                        if name in present:
                            counts[name] = int(conn.execute(
                                f"SELECT COUNT(*) FROM \"{name}\"").fetchone()[0])
                    row = conn.execute(
                        "SELECT value FROM build_info WHERE key = 'schema_version'"
                    ).fetchone()
                    schema_version = row[0] if row else None
                except sqlite3.Error:
                    counts = {}
                finally:
                    conn.close()
            self._send_json(200, {"counts": counts,
                                  "schema_version": schema_version})
            return
        if path == "/api/learn_fragment":
            # One of the three learning pages, extracted for inline mounting
            # in the Documentation body (CSS scoped, scripts returned for
            # in-place execution). The /assets/* full-page routes remain.
            slug = parse_qs(urlparse(self.path).query).get("slug", [""])[0]
            frag = _learning_fragment(slug)
            if frag is None:
                self._send_json(404, {"error": "unknown learning fragment"})
            else:
                self._send_json(200, frag)
            return
        if path == "/api/optimize_suite_latest":
            # Re-attach on page load: the newest run (active, or the newest
            # finished un-applied one) so a refresh restores the last plan
            # instead of blanking the panel. Outside the request lock, like
            # the progress poll — it reads the ephemeral registry first and
            # falls back to the durable `proposals` table after a restart.
            self._send_json(200, _suite_latest(self.server.app_db_path) or {})  # type: ignore[attr-defined]
            return
        if path == "/api/optimize_network_latest":
            # Re-attach on page load: the newest un-applied per-network
            # proposal for this network, from the durable table.
            qs = parse_qs(urlparse(self.path).query)
            try:
                nid = int((qs.get("id") or ["0"])[0])
            except ValueError:
                nid = 0
            payload = _latest_network_proposal(self.server.app_db_path, nid) if nid else None  # type: ignore[attr-defined]
            self._send_json(200, payload or {})
            return
        if path == "/api/optimize_suite_progress":
            # Live progress for a suite run. Deliberately OUTSIDE the request
            # lock: the poll must keep flowing while other handlers work. It
            # reads only the ephemeral run registry, under the registry lock.
            qs = parse_qs(urlparse(self.path).query)
            run_id = (qs.get("run") or [""])[0]
            payload = _suite_progress(run_id, self.server.app_db_path)  # type: ignore[attr-defined]
            if payload is None:
                self._send_json(404, {"error": f"unknown run '{run_id}'"})
            else:
                self._send_json(200, payload)
            return
        if path == "/api/universe":
            qs = parse_qs(urlparse(self.path).query)
            try:
                offset = int((qs.get("offset") or ["0"])[0] or 0)
                limit = int((qs.get("limit") or ["50"])[0] or 50)
            except ValueError:
                self._send_json(400, {"error": "offset and limit must be integers"})
                return
            with self.lock:
                self._send_json(200, self.app_state.universe_query(
                    q=(qs.get("q") or [""])[0],
                    specialty=(qs.get("specialty") or [""])[0],
                    county=(qs.get("county") or [""])[0],
                    state=(qs.get("state") or [""])[0],
                    offset=offset,
                    limit=limit,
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

            # POST surface = the data layer plus the O2 optimizer. The data
            # handlers write SQLite and return; /api/optimize_network runs the
            # membership search on the network's engine and writes nothing (a
            # plan is a proposal), and /api/apply_network_plan writes the
            # membership and rescores through the standard scoring pass.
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
                try:
                    nid = int(nid)
                except (TypeError, ValueError):
                    self._send_json(400, {"error": "bad id"})
                    return
                db_path = self.server.app_db_path  # type: ignore[attr-defined]
                result = _score_network(db_path, nid)
                self._send_json(200 if "error" not in result else 500,
                                {"result": result,
                                 "detail": _network_detail_safe(db_path, int(nid), state.payer_roster)})
                return
            if path == "/api/optimize_network":
                nid = body.get("id")
                if not nid:
                    self._send_json(400, {"error": "missing id"})
                    return
                db_path = self.server.app_db_path  # type: ignore[attr-defined]
                try:
                    result = _optimize_network(
                        db_path, int(nid),
                        enable_swaps=bool(body.get("enable_swaps", False)))
                except Exception as e:
                    self._send_json(500, {"error": f"optimization failed: {e}"})
                    return
                self._send_json(200 if "error" not in result else 500,
                                {"result": result})
                return
            if path == "/api/apply_network_plan":
                nid, final = body.get("id"), body.get("final")
                if not nid or not isinstance(final, list):
                    self._send_json(400, {"error": "missing id or final membership"})
                    return
                db_path = self.server.app_db_path  # type: ignore[attr-defined]
                try:
                    ok, msg, rescore = _apply_network_plan(
                        db_path, int(nid), final,
                        proposal_id=body.get("proposal_id"))
                except Exception as e:
                    self._send_json(500, {"error": f"apply failed: {e}"})
                    return
                payload = {"ok": ok, "message": msg,
                           "detail": _network_detail_safe(db_path, int(nid), state.payer_roster)}
                if rescore is not None:
                    payload["rescore"] = rescore
                self._send_json(200 if ok else 400, payload)
                return
            if path == "/api/optimize_suite":
                db_path = self.server.app_db_path  # type: ignore[attr-defined]
                # Start a run on a worker thread and answer immediately — the
                # search publishes its plan live at /api/optimize_suite_progress
                # instead of holding the request (and the whole app) for its
                # duration. The response carries no proposal: that lands in the
                # finished run record.
                run_id, err = _suite_start_run(db_path, body)
                if err and not run_id:
                    self._send_json(400, {"error": err})
                    return
                payload = {"run": run_id}
                if err:
                    # One run at a time: hand back the ACTIVE run's id so the
                    # UI joins its live stream instead of showing a dead end.
                    payload["already_running"] = True
                self._send_json(200, payload)
                return
            if path == "/api/apply_suite_plan":
                if not body.get("proposal_id") \
                        and not isinstance(body.get("final_membership"), dict):
                    self._send_json(400, {"error": "missing final_membership"})
                    return
                db_path = self.server.app_db_path  # type: ignore[attr-defined]
                try:
                    ok, msg, rescores = _apply_suite_plan(db_path, body)
                except Exception as e:
                    self._send_json(500, {"error": f"apply failed: {e}"})
                    return
                if ok and body.get("run_id"):
                    # Mark the run applied so a later page load does not
                    # re-attach to a plan that is already in the tables.
                    with _suite_runs_lock:
                        r = _suite_runs.get(str(body["run_id"]))
                        if r is not None:
                            r["applied"] = True
                self._send_json(200 if ok else 400,
                                {"ok": ok, "message": msg, "rescores": rescores})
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
                        # Un-contracting also clears the entity's LOB tags, so an
                        # uncontracted entity never carries stale contract tags.
                        conn.execute("UPDATE entities SET lobs = '[]' WHERE id = ?",
                                     (entity_id,))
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
