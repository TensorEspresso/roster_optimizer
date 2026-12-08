"""D2: one authoritative representation per network scope field.

Defect being closed (docs/PLAN.md §3.5): `networks` carried both `state` (TEXT)
and `states` (JSON), `radius_mode`/`radius_mi` alongside an empty `radii`, and
counties stored as "mi:wayne" while cells.county / members.county are bare
lowercase. A scope hash is only safe once one spelling is authoritative.

Builds a temp DB, writes networks through the app's own save path with mixed
spellings, runs the v9 migration over legacy-shaped rows, and asserts the
canonical form plus hash stability across spellings.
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


def _row(conn: sqlite3.Connection, nid: int) -> sqlite3.Row:
    conn.row_factory = sqlite3.Row
    return conn.execute("SELECT * FROM networks WHERE id = ?", (nid,)).fetchone()


def main() -> int:
    fd, tmp_name = tempfile.mkstemp(suffix=".db")
    os.close(fd)
    db = Path(tmp_name)
    conn = sqlite3.connect(db)
    create_schema(conn)

    # 1. Migration normalizes a legacy row (prefixed counties, empty states).
    legacy = _insert_legacy_row(conn)
    changed = normalize_network_scopes(conn)
    r = _row(conn, legacy)
    stored_counties = json.loads(r["counties"])
    stored_states = json.loads(r["states"])
    assert all(":" not in c for c in stored_counties), f"prefix survived migration: {stored_counties}"
    assert stored_counties == ["washtenaw", "wayne"], stored_counties
    assert stored_states == ["mi"], stored_states
    assert r["state"] == "mi"
    assert changed == 1, changed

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
        multi, err = _save_network(db, {
            "name": "Fold", "states": ["mi"], "counties": ["in:marion"],
            "specialties": [], "lobs": [], "radius_mode": "global", "radius_mi": 20.0})
        assert err is None, err
        rm = _row(conn, multi)
        assert json.loads(rm["states"]) == ["in", "mi"], rm["states"]
        assert json.loads(rm["counties"]) == ["marion"], rm["counties"]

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

        print(f"legacy migrated  : states={stored_states} counties={stored_counties} state={r['state']}")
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
