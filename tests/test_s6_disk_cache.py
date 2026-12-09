#!/usr/bin/env python3
"""S6 disk-cache gate: a serialized engine must score identically to a build.

Loads a real slice, builds an engine, saves the roster-independent state to a
bundle, loads it back, replays the roster, and requires identical scores for
coverage, distance, weighted and candidate. Also checks the failure paths:
a truncated buffer and a missing bundle must degrade to a rebuild, not a
crash, and add order must not matter after load.

Usage: .venv/bin/python tests/test_s6_disk_cache.py
"""
from __future__ import annotations

import pickle
import shutil
import sys
import tempfile
from pathlib import Path

import pandas as pd

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

from roster_optimizer.database import load_all  # noqa: E402
from roster_optimizer.fast_engine import NativeEngine  # noqa: E402

DB = ROOT / "data" / "roster_real.db"
SCOPE = {"id": "se-michigan", "label": "SE Michigan · 3 counties",
         "states": {"mi"}, "counties": {"wayne", "oakland", "macomb"}, "enabled": True}


def subsample(pool: pd.DataFrame, entities: int, prov_per_entity: int) -> pd.DataFrame:
    pool = pool.copy()
    pool["entity"] = pool["entity"].astype(str).str.lower()
    counts = pool.groupby("entity")["id"].size().sort_values(ascending=False)
    keep = list(counts.index[:entities])
    parts = [g.head(prov_per_entity) for _, g in pool[pool["entity"].isin(keep)].groupby("entity")]
    return pd.concat(parts, ignore_index=True)


def main() -> int:
    if not DB.exists():
        print("SKIP: roster_real.db not present")
        return 0
    pool, members, thresholds, _ = load_all(DB, scope=SCOPE)
    pool = pool[pool["county"].isin(SCOPE["counties"])]
    pool = subsample(pool, 120, 8)
    print(f"providers={len(pool)} entities={pool['entity'].nunique()} members={len(members)}")

    eng = NativeEngine(members, pool, thresholds)
    names = eng.entity_list
    picks = sorted(names[:: max(1, len(names) // 6)][:6])
    for nm in picks:
        assert eng.add(nm), f"failed to add {nm}"
    eng.set_objective({"effectiveness": 0.15}, 0.3)
    base = (eng.score(), eng.distance_score(), eng.weighted_score())
    cand = next(nm for nm in names if nm not in set(picks))
    base_cand = eng.weighted_score_candidate(cand)

    with tempfile.TemporaryDirectory() as td:
        bundle = Path(td) / "bundle"
        bundle.mkdir()
        eng.save(bundle / "engine.bin")
        meta = {"members": members, "thresholds": thresholds,
                "metrics": eng._requested_metrics, "radius_text": "gate"}
        with open(bundle / "meta.pkl", "wb") as f:
            pickle.dump(meta, f)

        # A: loaded engine, same add order, identical scores.
        eng_b = NativeEngine.load(bundle / "engine.bin", meta, pool)
        for nm in picks:
            assert eng_b.add(nm)
        eng_b.set_objective({"effectiveness": 0.15}, 0.3)
        got = (eng_b.score(), eng_b.distance_score(), eng_b.weighted_score())
        got_cand = eng_b.weighted_score_candidate(cand)
        ok_a = got == base and got_cand == base_cand
        print(f"A same-order round trip: base {base} loaded {got} cand "
              f"{base_cand} -> {got_cand}  {'OK' if ok_a else 'FAIL'}")

        # B: reversed add order must land on the same scores.
        eng_c = NativeEngine.load(bundle / "engine.bin", meta, pool)
        for nm in reversed(picks):
            assert eng_c.add(nm)
        eng_c.set_objective({"effectiveness": 0.15}, 0.3)
        got_c = (eng_c.score(), eng_c.distance_score(), eng_c.weighted_score())
        ok_b = got_c == base
        print(f"B reversed-order round trip: {got_c}  {'OK' if ok_b else 'FAIL'}")

        # C: remove back to empty must match a fresh empty load.
        for nm in picks:
            eng_c.remove(nm)
        eng_d = NativeEngine.load(bundle / "engine.bin", meta, pool)
        eng_d.set_objective({"effectiveness": 0.15}, 0.3)
        ok_c = eng_c.score() == eng_d.score() and eng_c.distance_score() == eng_d.distance_score()
        print(f"C removal parity: removed {eng_c.score():.6f} fresh {eng_d.score():.6f}  "
              f"{'OK' if ok_c else 'FAIL'}")

        # D: truncated buffer must raise, not crash.
        raw = (bundle / "engine.bin").read_bytes()
        bad = Path(td) / "bad.bin"
        bad.write_bytes(raw[: len(raw) // 2])
        try:
            NativeEngine.load(bad, meta, pool)
            ok_d = False
        except ValueError:
            ok_d = True
        print(f"D truncated buffer raises ValueError: {'OK' if ok_d else 'FAIL'}")

        # E: web_app bundle loader degrades to None on corrupt and missing.
        from roster_optimizer.web_app import _load_disk_bundle
        corrupt = Path(td) / "corrupt"
        corrupt.mkdir()
        shutil.copy(bundle / "meta.pkl", corrupt / "meta.pkl")
        (corrupt / "engine.bin").write_bytes(raw[: len(raw) // 2])
        ok_e = (_load_disk_bundle(corrupt, pool) is None
                and _load_disk_bundle(Path(td) / "gone", pool) is None)
        print(f"E loader returns None on corrupt/missing: {'OK' if ok_e else 'FAIL'}")

        # F: half-written bundle (engine.bin but no meta) degrades to rebuild.
        half = Path(td) / "half"
        half.mkdir()
        shutil.copy(bundle / "engine.bin", half / "engine.bin")
        ok_f = _load_disk_bundle(half, pool) is None
        print(f"F half bundle returns None: {'OK' if ok_f else 'FAIL'}")

        # G: a failed save leaves no bundle and no temp dirs behind.
        class _Boom:
            _requested_metrics = None

            def save(self, path):
                raise OSError("disk full")

        nb = Path(td) / "never"
        from roster_optimizer import web_app as _wa
        _wa._save_disk_bundle(nb, _Boom(), members, thresholds, "gate")
        left = [p.name for p in Path(td).iterdir() if p.name.startswith("never")]
        ok_g = not nb.exists() and left == []
        print(f"G failed save leaves nothing behind: {'OK' if ok_g else 'FAIL'} ({left})")

        # H: an existing stale bundle directory is replaced, not skipped.
        # A version-mismatched or corrupt bundle must not strand its dir:
        # the next cold build saves over it.
        stale = Path(td) / "stale"
        stale.mkdir()
        (stale / "engine.bin").write_bytes(b"not an engine")
        _wa._save_disk_bundle(stale, eng, members, thresholds, "gate")
        ok_h = _load_disk_bundle(stale, pool) is not None
        print(f"H stale bundle replaced on save: {'OK' if ok_h else 'FAIL'}")

    ok = ok_a and ok_b and ok_c and ok_d and ok_e and ok_f and ok_g and ok_h
    print("PASS" if ok else "FAIL")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
