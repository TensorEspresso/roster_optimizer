"""The Documentation figures' county maps draw from a content asset.

The Scoring Engine tab draws two county panels (one Wayne, one Washtenaw
cardiology cell) from coordinate arrays. That data used to be a 31,485-character
literal inside the single-page HTML, so every page load carried analysis no page
listing depends on, and `web_app.py` carried it too. It now lives in
`docs/assets/geo_figure.json` and is fetched by the one tab that draws it.

Extracting data from a renderer is only safe if the contract between them is
pinned, so these tests assert the shape the renderers read, not just that the
file exists.
"""

from __future__ import annotations

import json

from roster_optimizer.web_app import DOCS_ASSETS, HTML, geo_figure_bytes

# what tile() and geoPanel() reach for on each county
PANEL_FIELDS = {"c", "covIn", "covOut", "covState", "hh", "hw", "members", "noncov", "roster", "stats"}
STAT_FIELDS = {"county", "spec", "r", "rho", "reach", "members", "reach_providers", "covering"}


def test_the_asset_is_installed_and_parses():
    raw = geo_figure_bytes()
    assert raw, f"missing asset: {DOCS_ASSETS / 'geo_figure.json'}"
    assert raw == (DOCS_ASSETS / "geo_figure.json").read_bytes()


def test_the_asset_carries_what_the_renderers_read():
    """A renamed field would blank the maps with no error anywhere."""
    raw = geo_figure_bytes()
    assert raw
    data = json.loads(raw)
    assert set(data) == {"wayne", "washtenaw"}, sorted(data)
    for county, panel in data.items():
        missing = PANEL_FIELDS - set(panel)
        assert not missing, f"{county}: renderers need {sorted(missing)}"
        absent = STAT_FIELDS - set(panel["stats"])
        assert not absent, f"{county}.stats missing {sorted(absent)}"
        # every drawn point is a [lon, lat] pair. covState is legitimately empty:
        # at r 15 no other state's provider reaches either cell, which is the
        # point the legend makes.
        for field in ("members", "covIn", "covOut", "noncov", "roster"):
            pts = panel[field]
            assert isinstance(pts, list) and pts, f"{county}.{field} is empty"
        for field in ("members", "covIn", "covOut", "covState", "noncov", "roster"):
            for p in panel[field]:
                assert len(p) == 2 and all(isinstance(x, float) for x in p), \
                    f"{county}.{field}: not [lon, lat] pairs"
        assert panel["hw"] > 0 and panel["hh"] > 0, f"{county}: zero map extent"


def test_the_page_no_longer_carries_the_blob():
    assert "const GEO = {" not in HTML
    assert '"washtenaw":{"stats"' not in HTML
    # the win, pinned: 152,837 bytes with the literal inlined, ~121,000 without.
    # 2026-12-08: the six native toy SVG builders added ~19 KB (dc6d97c); the
    # blob assertions above are the real guard, this number is the tripwire.
    assert len(HTML) < 150_000, f"page grew to {len(HTML)} bytes — a blob went back inline"


def test_the_client_fetches_it_and_waits_for_it():
    """The page warms the asset, and the figure renderer refuses to draw without it."""
    js = HTML[HTML.rindex("<script>"):]
    assert "fetch('/assets/geo-figure.json')" in js
    assert "loadGeoFigure();" in js, "nothing asks for the figure data"
    body = js[js.index("function renderDocScoring() {"):]
    body = body[:body.index("\n}") if "\n}" in body else len(body)]
    assert "if (!GEO)" in body, "the Scoring tab draws county maps it does not have"
    assert "loadGeoFigure();" in body, "the Scoring tab never asks for what it is missing"
    assert "Loading figure data" in body, "the tab paints nothing while the asset is in flight"
