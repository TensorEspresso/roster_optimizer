#!/usr/bin/env python3
"""Tests for the servicing metric (schema v8) and cross-network unions.

- a record inside the geography + specialty scope but outside the radius of every
  member does NOT service anyone (this is the whole point of the distance test)
- members beyond the radius of every record of the entity are not "served"
- a record in a scoped county that holds no members services nobody
- union across networks dedupes: one record or member shared by two networks is
  counted once, never summed
- the network-level rail number is a union across the network's entities, never
  a sum — and a row whose id sets were dropped (id cap) degrades it to a lower
  bound, flagged, instead of dressing a sum up as a count
"""

from __future__ import annotations

import sqlite3
import sys
from pathlib import Path

import pandas as pd

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "src"))

from roster_optimizer.schema import create_schema  # noqa: E402
from roster_optimizer.web_app import (  # noqa: E402
    _entity_service,
    _network_service_aggregates,
    _roster_network_counts,
)

POOL_COLS = ["id", "entity", "specialty", "lat", "lon", "state", "county",
             "effectiveness", "efficiency"]
MEM_COLS = ["id", "state", "county", "lat", "lon"]


def _pool(rows):
    return pd.DataFrame(rows, columns=POOL_COLS)


def _members(rows):
    return pd.DataFrame(rows, columns=MEM_COLS)


TH = {"mi": {"wayne": {"cardiology": 15.0}, "oakland": {"cardiology": 15.0}}}


def test_distance_decides_servicing_not_geography():
    # member 1 at the provider, member 2 ~3.7 mi away, member 3 ~29 mi east.
    pool = _pool([
        [1, "Alpha", "cardiology", 42.330, -83.050, "mi", "wayne", 0.0, 0.0],   # at member 1
        [2, "Alpha", "cardiology", 42.330, -83.630, "mi", "wayne", 0.0, 0.0],   # ~29 mi west
    ])
    members = _members([
        [10, "mi", "wayne", 42.330, -83.050],
        [11, "mi", "wayne", 42.280, -83.100],
        [12, "mi", "wayne", 42.330, -82.630],
    ])
    rows = _entity_service(pool, members, TH, [(1, "Alpha")])["rows"]
    assert len(rows) == 1
    _eid, scope_rows, servicing, served, total, detail = rows[0]
    assert scope_rows == 2          # both records are inside the cells
    assert servicing == 1           # only the near one reaches a member
    assert served == 2              # members 10 and 11 are inside 15 mi
    assert total == 3
    import json
    d = json.loads(detail)
    assert d["provider_ids"] and len(d["provider_ids"]) == 1
    assert sorted(d["member_ids"]) == [10, 11]


def test_scoped_county_without_members_services_nobody():
    pool = _pool([[1, "Beta", "cardiology", 42.460, -83.140, "mi", "oakland", 0.0, 0.0]])
    members = _members([[10, "mi", "wayne", 42.330, -83.050]])
    _eid, scope_rows, servicing, served, _total, _detail = _entity_service(
        pool, members, TH, [(2, "Beta")])["rows"][0]
    assert scope_rows == 1      # the record is in a scoped cell
    assert servicing == 0       # but that cell holds no members
    assert served == 0


def test_out_of_scope_specialty_is_not_counted_at_all():
    pool = _pool([[1, "Gamma", "pediatrics", 42.330, -83.050, "mi", "wayne", 0.0, 0.0]])
    members = _members([[10, "mi", "wayne", 42.330, -83.050]])
    _eid, scope_rows, servicing, _served, _total, _detail = _entity_service(
        pool, members, TH, [(3, "Gamma")])["rows"][0]
    assert (scope_rows, servicing) == (0, 0)


def _db_with_two_networks(tmp_path):
    """One entity in two networks whose cells overlap; the same record and member
    appear in both, so the roster number must be the union, not the sum."""
    import json
    db = tmp_path / "u.db"
    conn = sqlite3.connect(str(db))
    create_schema(conn)
    conn.execute("INSERT INTO entities (id, name, lobs, kind, npi_org) "
                 "VALUES (1, 'Alpha', '[]', 'Organization', 'x')")
    for nid in (1, 2):
        conn.execute(
            "INSERT INTO networks (id, session, name, state, counties, specialties, lobs, "
            "suite_weight, weights, radius_mode, radius_mi, states, radii) "
            "VALUES (?, 'default', ?, 'mi', '[\"mi:wayne\"]', '[\"cardiology\"]', '[]', '{}', "
            "'{}', 'global', 15.0, '[\"mi\"]', '{}')", (nid, f"Net {nid}"))
        conn.execute("INSERT INTO network_entities (network_id, entity_id) VALUES (?, 1)", (nid,))
        for _pid, _mid in ((100, 10), (101, 11)):
            conn.execute("INSERT OR IGNORE INTO network_entity_service (network_id, entity_id, "
                         "scope_rows, servicing_providers, members_served, members_total, detail, "
                         "membership_hash) VALUES (?, 1, 2, 2, 2, 5, ?, 'h')",
                         (nid, json.dumps({"provider_ids": [100, 101], "member_ids": [10, 11]})))
    conn.commit()
    conn.close()
    return db


def test_union_across_networks_is_deduplicated(tmp_path):
    db = _db_with_two_networks(tmp_path)
    rec = _roster_network_counts(db, [1])[1]
    assert [n["name"] for n in rec["in_networks"]] == ["Net 1", "Net 2"]
    assert rec["union_exact"] is True
    assert rec["servicing_providers"] == 2      # 2 records, shared by both networks
    assert rec["members_served"] == 2           # 2 members, shared by both networks
    assert rec["members_total"] == 5


def test_reach_without_membership_is_reported_separately(tmp_path):
    db = _db_with_two_networks(tmp_path)
    conn = sqlite3.connect(str(db))
    conn.execute("INSERT INTO cells (state, county, specialty, radius_mi) VALUES ('mi','wayne','cardiology',15.0)")
    conn.execute("INSERT INTO entities (id, name, lobs, kind, npi_org) "
                 "VALUES (7, 'Delta', '[]', 'Organization', 'y')")
    conn.execute("INSERT INTO providers (id, entity_id, specialty, state, county, lat, lon, "
                 "effectiveness, efficiency, npi, location_confidence) "
                 "VALUES (900, 7, 'cardiology', 'mi', 'wayne', 42.33, -83.05, 0.0, 0.0, 'n', 'site')")
    conn.commit()
    conn.close()
    rec = _roster_network_counts(db, [7])[7]
    assert rec["in_networks"] == []                    # not a member anywhere
    assert {s["name"] for s in rec["scope_networks"]} == {"Net 1", "Net 2"}  # but reached
    assert rec["servicing_providers"] == 0


def test_id_cap_flags_the_row_and_keeps_counts_final():
    # Over the id cap the sets are dropped, but the counts are final and the row
    # says so — a union over capped rows must degrade to a lower bound, never a
    # sum of overlapping sets.
    pool = _pool([[1, "Alpha", "cardiology", 42.330, -83.050, "mi", "wayne", 0.0, 0.0]])
    members = _members([[10, "mi", "wayne", 42.330, -83.050]])
    rows = _entity_service(pool, members, TH, [(1, "Alpha")], cap=0)["rows"]
    import json
    d = json.loads(rows[0][5])
    assert d["member_ids"] is None and d["provider_ids"] is None
    assert d["ids_capped"] is True
    assert d["truncated"] is False     # pair budget untouched — the counts are final
    assert rows[0][3] == 1             # the served count survives the cap


def _db_one_network_two_entities(tmp_path):
    """One network, two entities; member 11 is reached by both, so the network
    number must be the union (3 members), never the sum (4)."""
    import json
    db = tmp_path / "agg.db"
    conn = sqlite3.connect(str(db))
    create_schema(conn)
    conn.execute("INSERT INTO entities (id, name, lobs, kind, npi_org) "
                 "VALUES (1, 'Alpha', '[]', 'Organization', 'x')")
    conn.execute("INSERT INTO entities (id, name, lobs, kind, npi_org) "
                 "VALUES (2, 'Beta', '[]', 'Organization', 'y')")
    conn.execute(
        "INSERT INTO networks (id, session, name, state, counties, specialties, lobs, "
        "suite_weight, weights, radius_mode, radius_mi, states, radii) "
        "VALUES (1, 'default', 'Net 1', 'mi', '[\"mi:wayne\"]', '[\"cardiology\"]', '[]', '{}', "
        "'{}', 'global', 15.0, '[\"mi\"]', '{}')")
    for eid, pids, mids in ((1, [100, 101], [10, 11]), (2, [102], [11, 12])):
        conn.execute("INSERT OR IGNORE INTO network_entity_service (network_id, entity_id, "
                     "scope_rows, servicing_providers, members_served, members_total, detail, "
                     "membership_hash) VALUES (1, ?, ?, ?, ?, 5, ?, 'h')",
                     (eid, len(pids), len(pids), len(mids),
                      json.dumps({"provider_ids": pids, "member_ids": mids})))
    conn.commit()
    conn.close()
    return db


def test_network_aggregate_unions_members_across_entities(tmp_path):
    db = _db_one_network_two_entities(tmp_path)
    agg = _network_service_aggregates(db, [1])[1]
    assert agg["entities"] == 2
    assert agg["served"] == 3            # union {10, 11, 12}, not the sum 4
    assert agg["served_exact"] is True
    assert agg["servicing"] == 3         # records are disjoint across entities: 2 + 1
    assert agg["members_total"] == 5


def test_network_aggregate_degrades_to_lower_bound_when_ids_missing(tmp_path):
    import json
    db = _db_one_network_two_entities(tmp_path)
    conn = sqlite3.connect(str(db))
    # The second entity's row loses its id sets (id cap / legacy) but keeps its count
    conn.execute("UPDATE network_entity_service SET detail = ? WHERE entity_id = 2",
                 (json.dumps({"provider_ids": [102], "member_ids": None,
                              "ids_capped": True}),))
    conn.commit()
    conn.close()
    agg = _network_service_aggregates(db, [1])[1]
    assert agg["served_exact"] is False
    assert agg["served"] == 2            # lower bound: max(known union {10, 11}, count 2)
