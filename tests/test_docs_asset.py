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
    # 170,278 bytes after the Background & Motivation sections were
    # integrated inline on the Motivations page (2026-12-26, replacing the
    # embedded asset). 175,083 bytes after the 2026-12-27 audit fixes
    # (hash routing, live table counts, suite staleness, display names).
    # The one-example assertions above are the real guard; this number is
    # the tripwire against unreviewed growth.
    assert len(HTML) < 178_000, f"page grew to {len(HTML)} bytes"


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


def test_background_sections_are_inline_on_motivations():
    """The Background & Motivation story renders inline on the Motivations
    page (2026-12-26), like the other inline tabs — no iframe, no asset.
    The hero renders first, then sections 01-05 in order."""
    assert 'src="/assets/background-motivation"' not in HTML, \
        "the background story must not come back as an embedded asset"
    assert "background_motivation.html" not in HTML, \
        "the standalone background asset was retired"
    assert "function renderDocMotivations" in HTML
    assert "Why this project — the three motivations" in HTML, \
        "the inline three-motivation hero was removed"
    assert "return fig('Why this project — the three motivations', svg) + note + s1 + s2 + s3 + s4 + s5" in HTML, \
        "the return must render hero, then sections 01-05"
    assert "bm-stats" not in HTML, \
        "the disconnected stats strip was removed 2026-12-26"
    for heading in ["The shared stock QES does not have",
                    "Try the collective objective",
                    "Two mornings, one loop",
                    "Reach, not filing",
                    "What the model does not claim yet"]:
        assert heading in HTML, f"background section missing: {heading}"
    assert "function wireDocMotivations" in HTML, \
        "the interactive demos need their wiring function"
    assert "wireDocMotivations()" in HTML, \
        "renderDocs must wire the Motivations demos after render"
    for control in ["bm-contractBtn", "bm-extendBtn", "bm-resetBtn",
                    "bm-btnQ", "bm-btnA", "bm-btnCounty", "bm-btnReach"]:
        assert f'id="{control}"' in HTML, f"demo control missing: {control}"


def test_background_motivation_reach_geometry():
    """Every reach ball must actually reach: it must contain at least one
    member dot, cross the Wayne rect, stay inside the viewBox, and sit on
    an outside provider. Guards the 2026-12-26 fix where all four balls
    missed Wayne by 40-80 px."""
    import math
    import re

    # The circles are built by JS helpers inside renderDocMotivations, so
    # parse the helper call sites in HTML, not rendered output. The
    # reachBall helper hardcodes r="115".
    assert 'r="115"' in HTML, "reachBall helper must draw r=115 balls"
    circles = {}
    for helper, cx, cy in re.findall(
        r'\b(reachBall|outProv|inProv|member)\((\d+), (\d+)\)', HTML
    ):
        role = {"reachBall": "reach-ball", "outProv": "provider-outside",
                "inProv": "provider-inside", "member": "member"}[helper]
        circles.setdefault(role, []).append((int(cx), int(cy), 115 if role == "reach-ball" else 9))
    assert len(circles.get("reach-ball", [])) == 4, "expected 4 reach balls"
    assert len(circles.get("member", [])) >= 4, "expected member dots"
    wayne = (360, 70, 600, 270)  # x0, y0, x1, y1
    for cx, cy, r in circles["reach-ball"]:
        assert cx - r >= 0 and cx + r <= 960 and cy - r >= 0 and cy + r <= 380, \
            f"reach ball at ({cx},{cy}) r={r} leaves the 960x380 viewBox"
        dx = max(wayne[0] - cx, 0, cx - wayne[2])
        dy = max(wayne[1] - cy, 0, cy - wayne[3])
        assert math.hypot(dx, dy) < r, f"reach ball at ({cx},{cy}) never enters Wayne"
        assert any(math.hypot(cx - mx, cy - my) < r - 2
                   for mx, my, _ in circles["member"]), \
            f"reach ball at ({cx},{cy}) contains no member dot"
    for cx, cy, _ in circles["provider-outside"]:
        assert not (wayne[0] < cx < wayne[2] and wayne[1] < cy < wayne[3]), \
            f"outside provider at ({cx},{cy}) is inside Wayne"
    for cx, cy, _ in circles["provider-inside"]:
        assert wayne[0] < cx < wayne[2] and wayne[1] < cy < wayne[3], \
            f"inside provider at ({cx},{cy}) is outside Wayne"


def test_search_strategy_asset_is_installed():
    """docs/learning/search_strategy.html is present and is really the explainer."""
    data = search_strategy_html_bytes()
    assert data is not None, "docs/learning/search_strategy.html is missing"
    assert b"Steepest-Ascent Local Search" in data
    assert b"The suite loop" in data, "the suite-loop (outer/inner) section is missing"
    assert b"One click of" in data, "the one-click suite figure is missing"
