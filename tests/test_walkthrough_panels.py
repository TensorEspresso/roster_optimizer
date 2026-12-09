"""Gate: the six toy-example panels exist, the page references them, and the
asset route serves only known panels."""
from pathlib import Path

import roster_optimizer.web_app as wa

ROOT = Path(__file__).resolve().parents[1]
PANELS = ROOT / "docs" / "assets" / "scoring_engine_walkthrough" / "panels"


def test_panels_exist():
    for i in range(1, 7):
        f = PANELS / f"toy{i}.png"
        assert f.exists() and f.stat().st_size > 10_000, f


def test_page_references_panels():
    src = (ROOT / "src" / "roster_optimizer" / "web_app.py").read_text()
    assert "/assets/walkthrough/toy${n}.png" in src
    assert "WALKTHROUGH_PANELS" in src


def test_route_set_matches_files():
    assert wa.WALKTHROUGH_PANELS == frozenset(f"toy{i}.png" for i in range(1, 7))