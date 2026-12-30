"""Gates on the docs page: lean, one example only, and the Engine Tour tab wired.

The Scoring Engine tab used to carry a real-network fixture snapshot (network 7
"Test MI Comm") plus the geo coordinate asset. Both are gone: the toy network is
the single example on the tab, and Part B numbers name their measured scope.
The three learning sub-tabs render inline in the Documentation body (2026-12-27,
replacing iframes): the server extracts each docs/learning/*.html page's
<style>, body and <script>s (CSS scoped under .learn-<slug>) via
/api/learn_fragment, and the client mounts it in place. The standalone
/assets/engine-tour, /assets/parallel-sections and /assets/search-strategy
routes still serve the files (same fixed-name, read-once contract as the
architecture diagram); the tour's own gates live with it in docs/learning/.
"""

from pathlib import Path

from roster_optimizer.web_app import (
    HTML,
    _learning_fragment,
    _scope_css,
    agenda_opener_svg_bytes,
    demo_agenda_md_bytes,
    engine_tour_html_bytes,
    parallel_sections_html_bytes,
    search_strategy_html_bytes,
)

WEB_APP = Path(__file__).resolve().parents[1].joinpath(
    "src/roster_optimizer/web_app.py").read_text()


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
    # 182,192 bytes after the P0-3/4/5 polish (2026-12-27): one display
    # casing formatter set, mobile table-scroll wraps, provenance line.
    # 191,679 bytes after the P1 polish: onboarding empty state, CSV
    # export + undo toast, live universe filters, a11y + print CSS.
    # 199,440 bytes after the Networks accordion (variant A): whole-card
    # expansion, definition grid, detail cache, editor mounted inside the
    # card instead of a separate panel.
    # 206,322 bytes after the UI consistency pass: shared header spacing,
    # Roster row expansion + rail bars, Optimization control widths,
    # Universe pager grouping, Docs segmented tab bar.
    # 211,335 bytes after the Demo Agenda tab: /assets/demo-agenda route,
    # in-place Markdown renderer, agenda light-paper CSS.
    # The one-example assertions above are the real guard; this number is
    # the tripwire against unreviewed growth.
    assert len(HTML) < 215_000, f"page grew to {len(HTML)} bytes"


def test_demo_agenda_tab_is_wired():
    """The Demo Agenda tab renders the .md file in place (single source)."""
    assert "{ id: 'agenda'" in HTML, "DOC_TABS lost the Demo Agenda entry"
    assert "function renderDocAgenda" in HTML, "renderDocAgenda is missing"
    assert "async function mountAgenda" in HTML, "mountAgenda is missing"
    assert "fetch('/assets/demo-agenda')" in HTML, "agenda must fetch the served file"
    assert "def demo_agenda_md_bytes" in WEB_APP, "loader is missing"
    assert 'path == "/assets/demo-agenda"' in WEB_APP, "route is missing"
    data = demo_agenda_md_bytes()
    assert data and b"# Demo Agenda" in data, "agenda file not installed"


def test_demo_agenda_opener_figure_is_wired():
    """The opener figure renders as <img> and is served as an SVG asset."""
    assert 'path == "/assets/agenda-opener"' in WEB_APP, "opener route is missing"
    assert "def agenda_opener_svg_bytes" in WEB_APP, "opener loader is missing"
    assert "agendaInline" in HTML and "imgs.push" in HTML, "agenda renderer lost image support"
    assert b"![One tile at a time" in demo_agenda_md_bytes(), "agenda lost the opener figure"
    svg = agenda_opener_svg_bytes()
    assert svg and svg.startswith(b"<svg") and b"SHARED ROSTER" in svg, "opener figure not installed"


def test_engine_tour_tab_is_wired():
    """The Engine Tour sub-tab renders inline (no iframe), mounted in place."""
    assert "{ id: 'tour'" in HTML, "DOC_TABS lost the Engine Tour entry"
    assert "function renderDocTour" in HTML, "renderDocTour is missing"
    assert 'data-learn="tour"' in HTML, "renderDocTour lost its mount point"
    assert 'src="/assets/engine-tour"' not in HTML, "the tour must not be an iframe"
    assert "async function mountLearn" in HTML, "mountLearn is missing"


def test_learning_fragment_extraction():
    """Fragments carry scoped CSS, script-free markup, and the page's scripts."""
    frag = _learning_fragment("tour")
    assert frag is not None
    assert frag["css"].startswith(".learn-tour {"), "CSS must be scoped to the wrapper"
    assert ".learn-tour body" not in frag["css"]
    assert "<script" not in frag["html"], "scripts must ship separately"
    assert frag["scripts"], "the tour simulator script was not extracted"
    assert "The Native Scoring Engine" in frag["html"]
    assert _learning_fragment("nope") is None


def test_scope_css_scopes_selectors():
    css = _scope_css("body { margin: 0 } :root { --x: 1 } .a, #b:hover { color: red }"
                     " @media (max-width: 600px) { body { margin: 1px } }", ".learn-x")
    assert ".learn-x { margin: 0 }" in css
    assert ".learn-x { --x: 1 }" in css
    assert ".learn-x .a, .learn-x #b:hover { color: red }" in css
    assert "@media (max-width: 600px)" in css and ".learn-x { margin: 1px }" in css


def test_engine_tour_asset_is_installed():
    """docs/learning/engine_tour.html is present and is really the tour."""
    data = engine_tour_html_bytes()
    assert data is not None, "docs/learning/engine_tour.html is missing"
    assert b"The Native Scoring Engine" in data
    assert b"__ENGINE_TOUR__" in data, "the served file is not the tour with its simulator"


def test_parallel_sections_tab_is_wired():
    """The Parallel Sections sub-tab renders inline (no iframe), mounted in place."""
    assert "{ id: 'parallel'" in HTML, "DOC_TABS lost the Parallel Sections entry"
    assert "function renderDocParallel" in HTML, "renderDocParallel is missing"
    assert 'data-learn="parallel"' in HTML, "renderDocParallel lost its mount point"
    assert 'src="/assets/parallel-sections"' not in HTML, "must not be an iframe"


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
    """The Search Strategy sub-tab renders inline (no iframe), mounted in place."""
    assert "{ id: 'search'" in HTML, "DOC_TABS lost the Search Strategy entry"
    assert "function renderDocSearch" in HTML, "renderDocSearch is missing"
    assert 'data-learn="search"' in HTML, "renderDocSearch lost its mount point"
    assert 'src="/assets/search-strategy"' not in HTML, "must not be an iframe"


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
