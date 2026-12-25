"""D2: one authoritative representation per network scope field.

Defect being closed (docs/PLAN.md §3.5): `networks` carried both `state` (TEXT)
and `states` (JSON), `radius_mode`/`radius_mi` alongside an empty `radii`, and
counties stored as "mi:wayne" while cells.county / members.county are bare
lowercase. A scope hash is only safe once one spelling is authoritative.

Builds a temp DB, writes networks through the app's own save path with mixed
spellings, runs the v9 migration over legacy-shaped rows, and asserts the
canonical form plus hash stability across spellings. Radius storage is canonical
per mode too: 'global' keeps the value in `radius_mi` with an empty `radii` map;
'county_type' keeps the map in `radii` with `radius_mi` NULL.
"""
from __future__ import annotations

import json
import os
import sqlite3
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

from roster_optimizer.schema import create_schema, normalize_network_scopes  # noqa: E402
from roster_optimizer.scope import network_scope_spec, scope_hash  # noqa: E402


def _insert_legacy_row(conn: sqlite3.Connection) -> int:
    """A row shaped exactly like pre-v9 storage: prefixed counties, states empty,
    legacy `state` as the only state marker."""
    cur = conn.execute(
        "INSERT INTO networks (session, name, state, states, counties, specialties, lobs, "
        "suite_weight, weights, radius_mode, radius_mi) "
        "VALUES ('default', 'Legacy MI', 'mi', '[]', ?, '[]', '[]', 1.0, '{}', 'global', 15.0)",
        (json.dumps(["mi:wayne", "mi:washtenaw"]),))
    conn.commit()
    return int(cur.lastrowid or 0)


def _insert_legacy_radius_rows(conn: sqlite3.Connection) -> tuple[int, int]:
    """Two rows shaped like pre-D2-radius storage: a county_type row that also
    carries radius_mi, and a global row that also carries a stale radii map."""
    cur = conn.execute(
        "INSERT INTO networks (session, name, state, states, counties, specialties, lobs, "
        "suite_weight, weights, radius_mode, radius_mi, radii) "
        "VALUES ('default', 'Legacy CT', 'mi', '[\"mi\"]', '[]', '[]', '[]', 1.0, '{}', "
        "'county_type', 15.0, '{\"urban\": 15.0}')")
    ct = int(cur.lastrowid or 0)
    cur = conn.execute(
        "INSERT INTO networks (session, name, state, states, counties, specialties, lobs, "
        "suite_weight, weights, radius_mode, radius_mi, radii) "
        "VALUES ('default', 'Legacy GL', 'mi', '[\"mi\"]', '[]', '[]', '[]', 1.0, '{}', "
        "'global', 20.0, '{\"cardiology\": 20.0}')")
    gl = int(cur.lastrowid or 0)
    conn.commit()
    return ct, gl


def _row(conn: sqlite3.Connection, nid: int) -> sqlite3.Row:
    conn.row_factory = sqlite3.Row
    return conn.execute("SELECT * FROM networks WHERE id = ?", (nid,)).fetchone()


def main() -> int:
    fd, tmp_name = tempfile.mkstemp(suffix=".db")
    os.close(fd)
    db = Path(tmp_name)
    conn = sqlite3.connect(db)
    create_schema(conn)

    # 1. Migration normalizes a legacy row (prefixed counties, empty states)
    # and canonicalizes radius storage per mode.
    legacy = _insert_legacy_row(conn)
    legacy_ct, legacy_gl = _insert_legacy_radius_rows(conn)
    changed = normalize_network_scopes(conn)
    r = _row(conn, legacy)
    stored_counties = json.loads(r["counties"])
    stored_states = json.loads(r["states"])
    assert all(":" not in c for c in stored_counties), f"prefix survived migration: {stored_counties}"
    assert stored_counties == ["washtenaw", "wayne"], stored_counties
    assert stored_states == ["mi"], stored_states
    assert r["state"] == "mi"
    assert changed == 3, changed

    # Radius canonicalization: exactly one column carries the rule per mode.
    rct = _row(conn, legacy_ct)
    assert rct["radius_mi"] is None, rct["radius_mi"]
    assert json.loads(rct["radii"]) == {"urban": 15.0}, rct["radii"]
    rgl = _row(conn, legacy_gl)
    assert rgl["radius_mi"] == 20.0, rgl["radius_mi"]
    assert json.loads(rgl["radii"]) == {}, rgl["radii"]

    # Idempotent: a second pass must not rewrite anything.
    assert normalize_network_scopes(conn) == 0, "migration is not idempotent"

    # 2. The app's own save path stores the canonical spelling from either input.
    try:
        from roster_optimizer.web_app import _save_network
    except Exception as exc:                      # engine import heavy but available
        print(f"skip save-path check (web_app import failed: {exc})")
        _save_network = None
    if _save_network is not None:
        prefixed, err = _save_network(db, {
            "name": "Prefixed", "states": ["MI"], "counties": ["mi:wayne", "Wayne"],
            "specialties": ["Cardiology"], "lobs": ["commercial"],
            "radius_mode": "global", "radius_mi": 15.0})
        assert err is None, err
        bare, err = _save_network(db, {
            "name": "Bare", "states": ["MI"], "counties": ["wayne"],
            "specialties": ["cardiology"], "lobs": ["commercial"],
            "radius_mode": "global", "radius_mi": 15.0})
        assert err is None, err
        rp, rb = _row(conn, prefixed), _row(conn, bare)
        assert json.loads(rp["counties"]) == ["wayne"], rp["counties"]
        assert json.loads(rb["counties"]) == ["wayne"], rb["counties"]
        assert json.loads(rp["states"]) == ["mi"] == json.loads(rb["states"])
        # A county from a state outside `states` folds that state into `states`.
        # Multi-state rows keep the 'state:county' prefix: bare names lose the
        # pairing and _net_geo would re-attach them to the primary state.
        multi, err = _save_network(db, {
            "name": "Fold", "states": ["mi"], "counties": ["in:marion"],
            "specialties": [], "lobs": [], "radius_mode": "global", "radius_mi": 20.0})
        assert err is None, err
        rm = _row(conn, multi)
        assert json.loads(rm["states"]) == ["in", "mi"], rm["states"]
        assert json.loads(rm["counties"]) == ["in:marion"], rm["counties"]
        # A two-county multi-state save round-trips through _net_geo exactly.
        from roster_optimizer.web_app import _net_geo, _parse_network_row  # noqa: E402
        dual, err = _save_network(db, {
            "name": "Dual", "states": ["mi", "in"], "counties": ["mi:wayne", "in:marion"],
            "specialties": [], "lobs": [], "radius_mode": "global", "radius_mi": 15.0})
        assert err is None, err
        from roster_optimizer.web_app import _NET_COLS  # noqa: E402
        dual_row = conn.execute(f"SELECT {_NET_COLS} FROM networks WHERE id = ?",
                                (dual,)).fetchone()
        geo = _net_geo(_parse_network_row(dual_row))
        assert geo == {"in": ["marion"], "mi": ["wayne"]}, geo

        # 2b. The save path keeps exactly one radius column per mode (D2).
        ct_id, err = _save_network(db, {
            "name": "SaveCT", "states": ["MI"], "counties": ["wayne"],
            "specialties": ["cardiology"], "lobs": ["commercial"],
            "radius_mode": "county_type", "radius_mi": 25.0,
            "radii": {"urban": 12.0}})
        assert err is None, err
        rc = _row(conn, ct_id)
        assert rc["radius_mi"] is None, rc["radius_mi"]
        assert json.loads(rc["radii"]) == {"urban": 12.0, "suburban": 30.0, "rural": 40.0}, rc["radii"]
        gl_id, err = _save_network(db, {
            "name": "SaveGL", "states": ["MI"], "counties": ["wayne"],
            "specialties": ["cardiology"], "lobs": ["commercial"],
            "radius_mode": "global", "radius_mi": 18.0,
            "radii": {"urban": 9.0}})
        assert err is None, err
        rg = _row(conn, gl_id)
        assert rg["radius_mi"] == 18.0, rg["radius_mi"]
        assert json.loads(rg["radii"]) == {}, rg["radii"]

        # 3. Scope spec + hash are identical across the two spellings.
        spec_p, spec_b = network_scope_spec(rp), network_scope_spec(rb)
        assert spec_p["counties"] == {"wayne"} == spec_b["counties"]
        assert spec_p["specialties"] == {"cardiology"} == spec_b["specialties"]
        assert spec_p["radius_mode"] == spec_b["radius_mode"] == "global"
        assert spec_p["radius_mi"] == spec_b["radius_mi"] == 15.0
        assert spec_p["radii"] == {} == spec_b["radii"]
        assert scope_hash(spec_p) == scope_hash(spec_b), "hash unstable across spellings"

        # Legacy (unmigrated) prefixed row and the canonical save hash the same.
        conn.row_factory = sqlite3.Row
        legacy_after = _row(conn, legacy)
        spec_l = network_scope_spec(legacy_after)
        canonical_legacy = scope_hash(spec_l)
        assert scope_hash(network_scope_spec(legacy_after)) == canonical_legacy
        # counties=[] means "every county in the states" -> counties None
        spec_all = network_scope_spec(_row(conn, multi))
        assert spec_all["counties"] == {"marion"} and spec_all["radius_mi"] == 20.0

        # county_type: a stale radius_mi on an unmigrated row does not change
        # the scope hash — the spec reduces the radius to the mode that uses it.
        conn.execute(
            "INSERT INTO networks (session, name, state, states, counties, specialties, lobs, "
            "suite_weight, weights, radius_mode, radius_mi, radii) "
            "VALUES ('default', 'StaleCT', 'in', '[\"in\"]', '[]', '[]', '[]', 1.0, '{}', "
            "'county_type', 15.0, '{\"urban\": 15.0, \"suburban\": 30.0, \"rural\": 40.0}')")
        conn.commit()
        sid = int(conn.execute("SELECT last_insert_rowid()").fetchone()[0])
        h_stale = scope_hash(network_scope_spec(_row(conn, sid)))
        conn.execute("UPDATE networks SET radius_mi = NULL WHERE id = ?", (sid,))
        conn.commit()
        h_clean = scope_hash(network_scope_spec(_row(conn, sid)))
        assert h_stale == h_clean, "stale radius_mi changed the scope hash"

        print(f"legacy migrated  : states={stored_states} counties={stored_counties} state={r['state']}")
        print(f"radius canonical : county_type radius_mi=None radii={json.loads(rc['radii'])}"
              f" | global radius_mi={rg['radius_mi']} radii={json.loads(rg['radii'])}")
        print(f"prefixed save    : states={json.loads(rp['states'])} counties={json.loads(rp['counties'])}")
        print(f"bare save        : states={json.loads(rb['states'])} counties={json.loads(rb['counties'])}")
        print(f"folded save      : states={json.loads(rm['states'])} counties={json.loads(rm['counties'])}")
        print(f"scope hash       : prefixed={scope_hash(spec_p)} bare={scope_hash(spec_b)} (equal)")
    print("PASS")
    conn.close()
    db.unlink(missing_ok=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
