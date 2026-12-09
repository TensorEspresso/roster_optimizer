#!/usr/bin/env python3
"""S3 gate: the incremental adequacy union equals a from-scratch roster.

Builds the same roster two ways — one engine folding an entity in and back
out (add, add, remove), another built fresh with the reduced roster — and
requires identical scores, candidate scores, and a clear()+re-add round trip.
Also checks delta_candidate == score_candidate - score.
"""

import subprocess
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from roster_optimizer.database import load_all
from roster_optimizer.fast_engine import NativeEngine


def main() -> int:
    repo = Path(__file__).resolve().parent.parent
    with tempfile.TemporaryDirectory() as tmp:
        db = Path(tmp) / "roster.db"
        result = subprocess.run(
            [sys.executable, str(repo / "tools" / "build_database.py"), "--output", str(db),
             "--layout", "se_michigan"],
            capture_output=True, text=True,
        )
        if result.returncode != 0:
            print(f"database build failed:\n{result.stdout}\n{result.stderr}")
            return 1
        return _run(db)


def _run(db: Path) -> int:
    pool, members, thresholds, _ = load_all(db)
    eng0 = NativeEngine(members, pool, thresholds)
    names = eng0.entity_list
    picks = [names[i] for i in range(0, len(names), 30)][:4]
    rest = [e for e in names if e not in set(picks)]
    extra, cand = rest[0], rest[1]
    print(f"roster: {picks}  extra: {extra}  cand: {cand}")

    def fresh(roster):
        e = NativeEngine(members, pool, thresholds)
        for r in roster:
            assert e.add(r)
        return e

    # A: incremental adds
    a = NativeEngine(members, pool, thresholds)
    for p in picks:
        assert a.add(p)
    score_a = a.score()
    cand_a = a.score_candidate(cand)

    # B: same roster reached by folding an entity in and back out
    b = NativeEngine(members, pool, thresholds)
    for p in picks:
        assert b.add(p)
    assert b.add(extra)
    assert b.remove(extra)
    score_b = b.score()
    cand_b = b.score_candidate(cand)

    # C/R: the fold is order-independent — same roster added forward vs reversed
    c = fresh(picks[:3])
    r = NativeEngine(members, pool, thresholds)
    for p in reversed(picks[:3]):
        assert r.add(p)
    score_c, score_r = c.score(), r.score()

    # D/E: a removal must leave the roster matching the smaller fresh roster
    d = fresh(picks[:3])
    assert d.remove(picks[2])
    score_d = d.score()
    score_e = fresh(picks[:2]).score()

    # G/H: removing the FIRST pick (a different specialty slot) must also match
    # a fresh roster without it — exercises another m1n specialty column
    g = fresh(picks[:3])
    assert g.remove(picks[0])
    score_g = g.score()
    score_h = fresh([picks[1], picks[2]]).score()

    # F: clear() then re-add reproduces the incremental score
    f = NativeEngine(members, pool, thresholds)
    for p in picks:
        f.add(p)
    f.clear()
    for p in picks:
        assert f.add(p)
    score_f = f.score()

    diffs = [abs(score_a - score_b), abs(cand_a - cand_b), abs(score_c - score_r),
             abs(score_d - score_e), abs(score_a - score_f), abs(score_g - score_h)]
    delta_ok = abs(a.delta_candidate(cand) - (cand_a - score_a)) < 1e-9
    print(f"score A={score_a:.6f} B={score_b:.6f} C={score_c:.6f} R={score_r:.6f} "
          f"D={score_d:.6f} E={score_e:.6f} F={score_f:.6f} G={score_g:.6f} H={score_h:.6f}")
    print(f"candidate A={cand_a:.6f} B={cand_b:.6f}")
    print(f"max diff: {max(diffs):.2e}  delta consistency: {delta_ok}")
    passed = max(diffs) < 1e-9 and delta_ok
    print("PASS" if passed else "FAIL")
    return 0 if passed else 1


if __name__ == "__main__":
    raise SystemExit(main())
