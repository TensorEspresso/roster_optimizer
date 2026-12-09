#!/usr/bin/env python3
"""Tests for contract-level LOB tags.

- tags can be set before contracting and survive the contract
- contracting an untagged entity defaults it to commercial, never overwriting
- the data layer rejects bad input the same way the handlers used to
"""

from __future__ import annotations

import json
import sqlite3
import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "src"))

from roster_optimizer.web_app import _contract_entity, _set_entity_lobs  # noqa: E402


def _build(db_path: Path) -> None:
    cmd = [sys.executable, str(REPO / "tools" / "build_database.py"),
           "--output", str(db_path), "--layout", "se_michigan"]
    r = subprocess.run(cmd, capture_output=True, text=True)
    assert r.returncode == 0, f"build failed:\n{r.stdout}\n{r.stderr}"


def _two_entities(db_path: Path) -> tuple[str, str]:
    with sqlite3.connect(str(db_path)) as conn:
        rows = conn.execute(
            "SELECT e.name FROM entities e JOIN providers p ON p.entity_id = e.id "
            "GROUP BY e.id ORDER BY e.id LIMIT 2").fetchall()
    assert len(rows) == 2, "need two provider entities for the gate"
    return str(rows[0][0]), str(rows[1][0])


def _lobs_of(db_path: Path, name: str) -> list:
    with sqlite3.connect(str(db_path)) as conn:
        row = conn.execute("SELECT lobs FROM entities WHERE lower(name) = lower(?)",
                           (name,)).fetchone()
    assert row is not None
    return json.loads(row[0] or "[]")


def test_precontract_tag_survives_contract(tmp_path):
    db = tmp_path / "roster.db"
    _build(db)
    tagged, plain = _two_entities(db)
    code, msg = _set_entity_lobs(db, tagged, ["Medicare", "medicare"])
    assert code == 200, msg
    assert _lobs_of(db, tagged) == ["medicare"]
    code, msg = _contract_entity(db, tagged)
    assert code == 200, msg
    assert "commercial" not in msg
    assert _lobs_of(db, tagged) == ["medicare"]


def test_contract_defaults_untagged_entity_to_commercial(tmp_path):
    db = tmp_path / "roster.db"
    _build(db)
    tagged, plain = _two_entities(db)
    assert _lobs_of(db, plain) == []
    code, msg = _contract_entity(db, plain)
    assert code == 200, msg
    assert "commercial" in msg
    assert _lobs_of(db, plain) == ["commercial"]


def test_data_layer_rejects_bad_input(tmp_path):
    db = tmp_path / "roster.db"
    _build(db)
    assert _set_entity_lobs(db, None, ["x"])[0] == 400
    assert _set_entity_lobs(db, "nobody", ["x"])[0] == 404
    assert _contract_entity(db, "nobody")[0] == 404


def test_clearing_lobs_is_allowed(tmp_path):
    db = tmp_path / "roster.db"
    _build(db)
    tagged, plain = _two_entities(db)
    assert _set_entity_lobs(db, tagged, ["medicare"])[0] == 200
    code, msg = _set_entity_lobs(db, tagged, [])
    assert code == 200 and "cleared" in msg
    assert _lobs_of(db, tagged) == []
