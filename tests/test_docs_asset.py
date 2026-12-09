"""Gates on the docs page: lean, one example only, and the Engine Tour tab wired.

The Scoring Engine tab used to carry a real-network fixture snapshot (network 7
"Test MI Comm") plus the geo coordinate asset. Both are gone: the toy network is
the single example on the tab, and Part B numbers name their measured scope.
The Engine Tour sub-tab (added 2026-12-09) embeds docs/learning/engine_tour.html
at /assets/engine-tour — same fixed-name, read-once contract as the architecture
diagram; the tour's own gates live with it in docs/learning/.
"""

from roster_optimizer.web_app import HTML, engine_tour_html_bytes


def test_page_carries_one_example():
    assert "Test MI Comm" not in HTML
    assert "const N7" not in HTML
    assert "/assets/geo-figure" not in HTML


def test_page_size_tripwire():
    # 152,837 bytes with the geo literal inlined; ~121,000 without. The six
    # native toy SVG builders add ~19 KB. The one-example assertions above are
    # the real guard; this number is the tripwire.
    assert len(HTML) < 150_000, f"page grew to {len(HTML)} bytes"


def test_engine_tour_tab_is_wired():
    """The Engine Tour sub-tab exists and points at the fixed-name asset route."""
    assert "{ id: 'tour'" in HTML, "DOC_TABS lost the Engine Tour entry"
    assert "function renderDocTour" in HTML, "renderDocTour is missing"
    assert 'src="/assets/engine-tour"' in HTML, "the tour iframe lost its asset route"


def test_engine_tour_asset_is_installed():
    """docs/learning/engine_tour.html is present and is really the tour."""
    data = engine_tour_html_bytes()
    assert data is not None, "docs/learning/engine_tour.html is missing"
    assert b"The Native Scoring Engine" in data
    assert b"__ENGINE_TOUR__" in data, "the served file is not the tour with its simulator"
