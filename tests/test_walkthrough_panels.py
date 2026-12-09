"""Gate: the toy examples live in native page style, not as pasted images.

The six toy figures are inline SVG builders (toySvg1..toySvg6) in the scoring
renderer. The PNG pipeline (panels directory, /assets/walkthrough route) is gone.
"""
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SRC = (ROOT / "src" / "roster_optimizer" / "web_app.py").read_text()


def test_toy_figures_are_native_builders():
    for n in range(1, 7):
        assert f"toySvg{n}" in SRC, f"missing toySvg{n}"


def test_png_pipeline_is_gone():
    assert "/assets/walkthrough/" not in SRC
    assert "WALKTHROUGH_PANELS" not in SRC
    panels = ROOT / "docs" / "assets" / "scoring_engine_walkthrough" / "panels"
    assert not panels.exists()
