# UX plan — tidying the four working sections

> **DONE — shipped 2026-12-02.** Every item landed; §8 is the shipped record with measured
> results. The mock files this plan references (`docs/mock_*.html`) were added 2026-12-02
> (`be7037e`) and removed the same day (`7ea4f93`) — the real page superseded them. The test
> suite this plan grew up beside ("30 passed" then) is 50 now. Read as a record, not a plan.

Audited 2026-12-02 from real renders (chrome-headless-shell on the live server at
`:8797`, one screenshot + DOM dump per view), not from memory. Documentation is
out of scope by request. Mocks live next to this file: `docs/mock_{roster,networks,
optimization,universe}.html` (generated from the live API payloads, same CSS).

## 1. What the audit measured

| Section | Visible text | Tables | Rows in DOM | Buttons | Problem class |
|---|---|---|---|---|---|
| Roster | 756 ch | 1 | 3 | 4 | too little content, wrong emphasis |
| Networks | 2,100 ch | 1 | 3 | 9 | same network drawn twice |
| Optimization | 144,868 ch | 4 | 2,004 | 6 | density + duplicate vocabulary |
| Healthcare Universe | 15,308 ch | 1 | 51 | 54 | inline lists eat every row |

Optimization ships **1,999 collapsed pool rows** in the DOM under
"All pool entities (top 1999 by impact)". Universe draws 8 specialties and
~10 counties *inline per row*, so a 1440×1000 screen fits **9 rows**.

## 2. Cross-cutting problems

1. **Two scoring stories on one app.** Optimization hero shows the legacy
   demo-scope numbers (99.61 / 99.76) from `/api/state`; Networks shows the
   stored network score (67.35 / 88.8 / 73.78). A user cannot tell which is real.
2. **Two scope stories.** Roster's "Providers (here · total)" is the demo
   geography scope (**109** for Michigan); Networks' "providers within scope" is
   network geography + specialties (**139** for Test MI Comm). Same words, two filters.
3. **Vocabulary drift at the data layer.** Stored network weights are
   `{"adequacy": 0.7, "distance": 0.3, "columns": {}}` — `access` is stored as
   `distance`, and `columns` is dead. In the objective UI the read-only row is
   `data-key="access"` but labelled **Adequacy — remainder**, and the sliders offer
   **Efficiency / Effectiveness**, which the network model no longer has.
4. **Prose in prime position.** Every view opens with a bordered paragraph box that
   explains the view; the header subtitle already says the same thing.
5. **Stat cards that are not stats.** Card #4/#5 on Roster wraps a 94-county list;
   on Universe card #3 lists 8 specialties; on Optimization card 4 is
   "ROSTER — 0 SET ASIDE · 11344 PROVIDERS". Numeric cards next to paragraph cards.
6. **Run-on lists instead of counts.** Specialties and counties are printed inline
   across Roster, Networks, Universe and the Optimization roster table — the single
   biggest cause of row height.
7. **Duplicate representation.** Networks renders a summary table *and* a card per
   network, with objective, geography and weight repeated in both.
8. **Dark blocks used decoratively.** Status log (empty) and final-line occupy a
   full panel width for one sentence.

## 3. Design system (small, additive)

| Token/component | Rule |
|---|---|
| `.strip` | one compact metric band per view — value 19px + sentence-case label, hairline dividers, never a list, max 5 cells |
| `.split` + `.rail` | two columns ≥1180px: work area left, score/scope rail right (sticky); single column below |
| `.defline` | a network definition reads as one sentence: `mi · washtenaw, wayne · 2 specialties · commercial · Network radius 15 mi — every cell · adequacy 0.7 / access 0.3` |
| `.cnt` | long lists become a count with the full list in `title` (hover) |
| `.tabs` | sibling tables (plan / roster / set-asides / candidates) become tabs, not stacked `<details>` |
| `.status` | engine state lives in the header right, one line: `scored 2026-12-02 01:56:21 · engine 1.8 s` |
| `ⓘ` (`button.infobtn`) | view explanation moves out of the paragraph box into a tooltip |
| `.mini` / `.pri` | one primary action per view, everything else ghost; destructive stays ghost + confirm |
| table `.t` | 32px rows, ellipsis + `title` on name cells, tabular numerals, right-aligned numbers |

Nothing here needs a framework: it is ~60 lines of CSS on top of the existing
`app.css`, and the views stay server-rendered JSON + template strings.

## 4. Per-section plan

### Roster — kill the intro, keep one strip
- Replace the 5 cards with one `.strip`: 2 entities · 1,719 providers · 1 in a network ·
  51,290 members · 94 counties (count, tooltip).
- Table: Entity (id → tooltip), LOB, In network · total, Specialties `8 sp`, Counties `82 co`,
  **Network** (which network claims this entity) — that column is what makes the
  section mean something; today nothing links the roster to the networks.
- Right rail: the selected network's stored score, plus an action for an unscored
  network ("Contract entities"). The prose box moves to `ⓘ`.
- Fix the 109-vs-139 mismatch by computing this column from the network definition.

### Networks — one card per network, not table + card
- Delete the summary table; each network is one card: name, `.defline`,
  `Members (n)` + "n providers within scope · m roster entities reach this geography",
  inline score line (`adequacy 67.35 · access 88.8 · weighted 73.78 · membership 3895a2d0`).
- Keep the membership panel exactly as it now works (contracted entities + add from
  roster + Rescore) — it was rebuilt this week and reads correctly.
- One strip: networks · counties · specialties · objective · scored/unscored.

### Optimization — the plan is the page
- Left: plan table with tabs (Plan · Current roster · Set asides · Candidates), the
  `.planbar` final line under it. Right rail: weighted score (big), weights as two
  bars that mirror the **network** weights, scope in force.
- Remove the 3 sliders (Efficiency/Effectiveness/remainder) — weights live on the
  network; one "Re-optimize this network" button here.
- Drop the Status log panel; status is the header line.
- Drop the 1,999 collapsed pool rows: candidates come from the Universe search,
  filtered to the selected network.
- Hero numbers switch to the stored network score.
- Per-step Δ stays `—` until the rescore path reports per-entity deltas.

### Healthcare Universe — counts, not lists
- Columns: Entity (ellipsis + id tooltip) · Providers · Δ impact · `8 sp` · `140 co` ·
  scope badge · Add. 32px rows ⇒ ~18 rows per screen instead of 9.
- Toolbar: live search (no Apply), state / specialty / county filters, sort select,
  **In network scope only** toggle (backed by `out_of_scope`), pager.
- Needs one API addition: `states` per row (today `/api/universe` returns counties
  only, so the state column is impossible).

## 5. Data-layer corrections the audit surfaced

| Finding | Evidence | Fix |
|---|---|---|
| weights store `distance`, UI says `access` | `/api/networks` → `{"adequacy":0.7,"distance":0.3}` | rename key with a read-both migration (S1 already plans one) |
| read-only objective row labelled Adequacy carries `data-key="access"` | `web_app.py:2006-2008` | fix label/key pairing |
| `columns: {}` carried in stored weights | same payload | drop |
| `networks.counties` stores `state:county` | `['mi:washtenaw','mi:wayne']` | keep the prefix internally, strip at display |
| universe rows have no state | `/api/universe` row keys | add `states` to the row payload |
| two "scope" counts (109 vs 139) | Roster rollup vs `network_detail` | one scope: the network definition |

## 6. Sequence

| Step | Work | Acceptance |
|---|---|---|
| U3.1 | design tokens + `.strip`/`.split`/`.cnt` in `app.css`; status line in header | headless render of all four views, zero clipped cells |
| U3.2 | Roster strip + Network column + network-derived counts | 109/139 contradiction gone; DOM probe |
| U3.3 | Networks single-card list, table removed | card count = network count, one score line each |
| U3.4 | Optimization tabs + rail + weights from network, log gone | hero = stored network score; sliders removed; `pytest tests` green |
| U3.5 | Universe counts + live filter + scope toggle + `states` field | ≥16 rows above the fold at 1440×1000 |
| U3.6 | vocabulary sweep: `distance` → `access`, `columns` dropped | `grep -c distance` on UI strings = 0 |

Each step ends with the standing QA loop: served-bytes JS parse, DOM probe for the
new strings, headless screenshot + vision read of the numbers.

## 7. What does not change

Sidebar navigation, the four endpoints' contracts (except the added `states` field),
the DB, and the scoring engine. No new dependencies, no framework.

## 8. Shipped (2026-12-02)

Density, measured from the rendered DOM (dump after JS), before → after:

| Section | Rows in DOM | Visible text | Note |
|---|---|---|---|
| Roster | 3 → 3 | 756 → 852 ch | +Network column, +per-network rail |
| Networks | 3 → **0** | 2,100 → 1,669 ch | summary table deleted, one card each |
| Optimization | **2,004 → 5** | 144,868 → **1,302** ch | candidates render only when that tab opens |
| Universe | 51 → 51 | 15,308 → **4,036** ch | counts + tooltips; 9 → 13 rows above the fold |

Acceptance from §6, checked: hero carries the stored score in the header, status log
gone, one score line per network, ≥13 rows above the fold (target was 16 — the extra
toolbar row costs two; the table itself is denser), `grep` finds no
`providers in geography` / `rows in scope` / `Access (travel distance)` in served
bytes, `pytest tests` 30 passed.

Two regressions this work created, both caught by render QA rather than by reading
code, both now guarded by `tests/test_markup_structure.py`:

1. **Universe and Documentation rendered completely blank.** The two-column split
   added to Optimization left its wrapper `div` unclosed, so both later views were
   *nested inside* the hidden Optimization view. `showView()` set `.active` on them
   happily; the parent's `display:none` won. A DOM dump looks correct — only a
   screenshot shows it.
2. **The new `in_scope` toggle used the wrong definition of scope.** It matched
   county *names*, so SE Michigan returned **5,298** entities — 407 of them in other
   states' Wayne counties (NC 254, OH 215, NY 152, IN 150, MS 11 …). The geography
   the engine scores is a set of **(state, county)** cells: 11,344 providers /
   **4,891** entities. Fixed by filtering against a temp table of the pool's pairs;
   `tests/test_universe_scope.py` plants a North-Carolina-Wayne decoy and asserts the
   filtered total equals the pool, and that no in-scope row is later labelled
   "outside scored geography".

Also fixed on the way: `1 entities reach it` → `1 entity reaches it`; the duplicated
objective total line removed; the Networks intro that still claimed "per-network
scoring arrives with the engine cache (Phase 2)" replaced by an accurate ⓘ tip.
