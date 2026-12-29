"""Markup structure guards for the single-page UI.

Three bug classes these catch, all of which shipped silently at some point:

1. A view div accidentally nested inside another view. The views are toggled with
   `.view { display: none } / .view.active { display: block }`, so a view nested
   inside a *hidden* view renders blank with no JS error -- the two-column split on
   Optimization once swallowed Universe and Documentation this way.
2. JS reaching for an element that the markup no longer has. `getElementById(x)` on
   a removed node throws and aborts the rest of the render pass; deleting the
   Optimization card hero and status log without updating `render()` is that shape.
3. Half of a removed section left behind. The old shared-roster Optimization UI
   was removed in one move (view, wiring, endpoints); a stray lookup or a restored
   id re-opens the gap between what the page declares and what its script assumes.
   O2 returned the section (2026-12-16) as the per-network membership optimizer
   under new `optnet-*` ids — see test_optimization_section_is_live.
"""

import re
from html.parser import HTMLParser

from roster_optimizer.web_app import HTML

VIEWS = {"roster", "networks", "optimization", "universe", "docs"}

# The old shared-roster Optimization UI's elements (tabled 2026-12-02). They must
# stay absent from the markup AND unreferenced by the client script: a page that
# reaches for a node it never created is the bug class, in either direction. O2's
# per-network optimizer (2026-12-16) uses new `optnet-*` ids, so none of these
# may reappear.
TABLED_IDS = [
    "opt-strip", "opt-tabs", "optimize-btn", "optimizing", "objective-rows",
    "scope-rail-lines", "roster-table", "roster-rows", "roster-empty",
    "roster-count", "aside-table", "aside-rows", "aside-empty", "aside-count",
    "pool-count", "pool-rows", "plan-table", "plan-rows", "plan-count",
    "plan-hint", "plan-final", "plan-updating", "uni-inscope",
]


class _DivWalker(HTMLParser):
    """Track div nesting depth. html.parser keeps <script>/<style> bodies as raw
    text, so markup inside JS template literals does not count."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.depth = 0
        self.view_depths = {}

    def handle_starttag(self, tag, attrs):
        if tag != "div":
            return
        attrs = dict(attrs)
        cls = (attrs.get("class") or "").split()
        if "view" in cls:
            self.view_depths[attrs.get("data-view")] = self.depth
        self.depth += 1

    def handle_endtag(self, tag):
        if tag == "div":
            self.depth -= 1


def test_views_are_siblings_not_nested():
    w = _DivWalker()
    w.feed(HTML)
    assert set(w.view_depths) == VIEWS, f"view divs: {sorted(w.view_depths)}"
    depths = set(w.view_depths.values())
    assert len(depths) == 1, f"views at differing div depths: {w.view_depths}"
    # Any depth is fine as long as they all share it; a shared non-zero depth means
    # every view sits in one common container rather than inside each other.
    assert w.depth == 0, f"unbalanced div tags: depth {w.depth} at end of document"


def test_no_static_id_referenced_by_js_is_missing():
    """Every literal getElementById('x') target must exist as id="x" somewhere.

    A quoted prefix (getElementById('tab-' + name)) is legal, but it has to match at
    least one id the page really declares. There is no exemption list: the page that
    is served is the page the script runs against.
    """
    js = HTML[HTML.rindex("<script>"):]
    looked_up = set(re.findall(r"getElementById\(\s*['\"]([A-Za-z0-9_-]+)['\"]", js))
    assert looked_up, "no literal element ids found in the client script"
    # declared ids, including ids assembled at runtime: the value is cut at the
    # quote or at the start of the expression (id="net-detail-${n.id}")
    present = set(re.findall(r"\bid=[\"']([A-Za-z0-9_-]+)", HTML))

    prefixes = {x for x in looked_up if x.endswith("-")}
    static = looked_up - prefixes

    missing = {x for x in static if x not in present}
    assert not missing, f"JS looks up ids the page never creates: {sorted(missing)}"

    dangling = {p for p in prefixes if not any(x.startswith(p) for x in present)}
    assert not dangling, f"JS builds ids from a prefix nothing matches: {sorted(dangling)}"


def test_tabled_section_is_absent_from_markup_and_script():
    """The old shared-roster Optimization UI stays tabled: no ids, no lookups.

    Its code lives at commit dab823e (`git show dab823e:src/roster_optimizer/web_app.py`).
    O2 returned the section as the per-network membership optimizer under new
    `optnet-*` ids (test_optimization_section_is_live) — none of the old ids may
    reappear, in the markup or in the script.
    """
    js = HTML[HTML.rindex("<script>"):]
    present = set(re.findall(r"\bid=[\"']([A-Za-z0-9_-]+)", HTML))
    declared = [x for x in TABLED_IDS if x in present]
    assert not declared, f"tabled ids back in the markup: {sorted(declared)}"
    wired = [x for x in TABLED_IDS
             if re.search(rf"getElementById\(\s*['\"]{re.escape(x)}['\"]", js)]
    assert not wired, f"the script still reaches for tabled elements: {sorted(wired)}"


def test_display_casing_goes_through_one_formatter_set():
    """Stored values are machine-cased (ALL-CAPS / lowercase / snake_case);
    every view must display them via the shared formatters so the same
    record reads the same everywhere (P0-4, 2026-12-27)."""
    js = HTML[HTML.rindex("<script>"):]
    for fn in ("function entityName(", "function stateName(",
               "function countyName(", "function specialtyName(",
               "function lobName("):
        assert fn in js, f"display formatter missing: {fn}"
    assert "split(' (Organization-')" not in js, \
        "a view still strips entity names by hand instead of entityName()"
    assert "264,731 entities · 2.17M members" not in HTML, \
        "header counts must derive from /api/state provenance, not hard-code"


def test_p1_workflow_guards():
    """P1 polish (2026-12-27): CSV export + undo toast wired, Apply
    confirms before writing, universe filters are live (no Apply step)."""
    js = HTML[HTML.rindex("<script>"):]
    for marker in ("function downloadCsv(", "function showUndoToast(",
                   "id=\"payer-export\"", "id=\"net-export\"",
                   "id=\"suite-export\"", "id=\"optnet-export\""):
        assert marker in HTML, f"missing workflow marker: {marker}"
    assert "uni-apply" not in HTML, "the Apply button should be gone — filters are live"
    assert "Apply this plan? It writes contracts" in js
    assert "Apply this plan? It writes the membership" in js


def test_universe_state_filter_refetches():
    """Choosing a state must refetch, not just re-render cached rows.

    Regression (2026-12-27): the uni-state change handler called
    renderUniverse() only, which redraws state.universe_rows from the last
    fetch — the unfiltered nationwide page stayed on screen and the county
    typeahead was the only thing that reacted. Every filter is live; the
    state handler must fetch like the specialty/sort handlers do.
    """
    js = HTML[HTML.rindex("<script>"):]
    handler = re.search(
        r"getElementById\('uni-state'\)\.addEventListener\('change'.*?\}\);",
        js, re.S)
    assert handler, "uni-state change handler missing"
    assert "fetchUniverse(true)" in handler.group(0), \
        "uni-state handler must refetch with a reset offset"
    assert "renderUniverse();" not in handler.group(0), \
        "renderUniverse() alone repaints cached rows — fetchUniverse renders after fetch"


def test_provenance_line_is_wired():
    assert 'id="provenance"' in HTML
    js = HTML[HTML.rindex("<script>"):]
    assert "function renderProvenance()" in js
    assert "state.provenance = data.provenance" in js


def test_optimization_section_is_live():
    """O2 returned the Optimization section (2026-12-16): live view, no parked seam.

    The nav entry lost its "soon" badge and the view is the per-network
    membership optimizer — a network picker, a run control, a status line and a
    plan area, all wired by the script. The marker comment that keeps the view
    divs siblings (test_views_are_siblings_not_nested) must stay.
    """
    nav = re.search(r'<a class="nav-item" data-view="optimization".*?</a>', HTML, re.S)
    assert nav, "no Optimization entry in the sidebar"
    assert "soon" not in nav.group(0), "the parked badge is back"
    panel = re.search(r'<div class="view" data-view="optimization">(.*?)</div><!-- /view\[optimization\] -->',
                      HTML, re.S)
    assert panel, "the optimization view div is missing or its marker comment moved"
    body = panel.group(1)
    for el_id in ("optnet-select", "optnet-run", "optnet-status", "optnet-plan"):
        assert f'id="{el_id}"' in body, f"the optimizer view lost #{el_id}"
    js = HTML[HTML.rindex("<script>"):]
    for el_id in ("optnet-select", "optnet-run"):
        assert re.search(rf"getElementById\(\s*['\"]{el_id}['\"]", js), \
            f"the script no longer wires #{el_id}"
