"""Gates on the docs page: lean, one example only, and the Engine Tour tab wired.

The Scoring Engine tab used to carry a real-network fixture snapshot (network 7
"Test MI Comm") plus the geo coordinate asset. Both are gone: the toy network is
the single example on the tab, and Part B numbers name their measured scope.
The Engine Tour sub-tab (added 2026-12-09) embeds docs/learning/engine_tour.html
at /assets/engine-tour — same fixed-name, read-once contract as the architecture
diagram; the tour's own gates live with it in docs/learning/. The Parallel
Sections sub-tab (added 2026-12-13) embeds docs/learning/parallel_sections.html
at /assets/parallel-sections on the same contract. The Search Strategy sub-tab
(added 2026-12-21) embeds docs/learning/search_strategy.html at
/assets/search-strategy on the same contract.
"""

from roster_optimizer.web_app import (
    HTML,
    engine_tour_html_bytes,
    parallel_sections_html_bytes,
    search_strategy_html_bytes,
)


def test_page_carries_one_example():
    assert "Test MI Comm" not in HTML
    assert "const N7" not in HTML
    assert "/assets/geo-figure" not in HTML


def test_page_size_tripwire():
    # 147,630 bytes before the Motivations tab (2026-12-18); that tab adds ~3 KB.
    # The one-example assertions above are the real guard; this number is the
    # tripwire against unreviewed growth.
    assert len(HTML) < 155_000, f"page grew to {len(HTML)} bytes"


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


def test_parallel_sections_tab_is_wired():
    """The Parallel Sections sub-tab exists and points at the fixed-name asset route."""
    assert "{ id: 'parallel'" in HTML, "DOC_TABS lost the Parallel Sections entry"
    assert "function renderDocParallel" in HTML, "renderDocParallel is missing"
    assert 'src="/assets/parallel-sections"' in HTML, "the parallel-sections iframe lost its asset route"


def test_parallel_sections_asset_is_installed():
    """docs/learning/parallel_sections.html is present and is really the guide."""
    data = parallel_sections_html_bytes()
    assert data is not None, "docs/learning/parallel_sections.html is missing"
    assert b"Three Parallel Sections" in data
    assert b"__PARALLEL_SECTIONS__" in data, "the served file is not the guide with its simulators"


def test_motivations_tab_is_first_and_wired():
    """The Motivations page is the first Documentation tab and the default."""
    assert "{ id: 'motivations'" in HTML, "DOC_TABS lost the Motivations entry"
    assert "function renderDocMotivations" in HTML, "renderDocMotivations is missing"
    assert HTML.index("{ id: 'motivations'") < HTML.index("{ id: 'hardware'"), \
        "the Motivations tab is no longer first in DOC_TABS"
    assert "let docTab = 'motivations'" in HTML, "the default Documentation tab changed"


def test_search_strategy_tab_is_wired():
    """The Search Strategy sub-tab exists and points at the fixed-name asset route."""
    assert "{ id: 'search'" in HTML, "DOC_TABS lost the Search Strategy entry"
    assert "function renderDocSearch" in HTML, "renderDocSearch is missing"
    assert 'src="/assets/search-strategy"' in HTML, "the search-strategy iframe lost its asset route"


def test_search_strategy_asset_is_installed():
    """docs/learning/search_strategy.html is present and is really the explainer."""
    data = search_strategy_html_bytes()
    assert data is not None, "docs/learning/search_strategy.html is missing"
    assert b"Steepest-Ascent Local Search" in data
    assert b"The suite loop" in data, "the suite-loop (outer/inner) section is missing"
    assert b"One click of" in data, "the one-click suite figure is missing"
