# Roster Optimizer — History (the decision log)

> **Historical record.** The chronological log of decisions, measurements and shipped work,
> moved out of `docs/PLAN.md` on 2026-12-09 so the plan stays forward-looking. Entries are
> dated and were accurate when written; where an entry conflicts with `docs/PLAN.md` or the
> code, PLAN.md and the code win. Stale counts, retired file names and pre-shelve UI
> descriptions inside these entries are part of the record, not errors to fix.

---

## 1. The decision log (2026-12-01 → 2026-12-08)

- `docs/AUDIT.md` (2026-05-27) — pre-refactor audit; most findings since fixed. Record.
- `docs/network_report.md` (2026-06-01) — the June 2026 result report. Historical.
- `docs/PLAN.md` (May-2026 and Nov-29 editions) — superseded by the consolidated plan; preserved in git.
- `docs/PLAN_sqlite-national-scale.md` — removed from the tree 2026-11-30 (Phase 0 done, later
  phases folded into the consolidated plan); full text in git at 6293d26.
- `docs/PLAN_national_real_data.md` (2026-11-30) — merged into the consolidated plan; file removed.
- `docs/ASSESSMENT_npd_qhp_data_layer.md` — evidence/measurement reference (not a plan).
- `AGENTS.md` — agent-facing commands/architecture; refreshed at the end of each session.
- `docs/architecture.svg` + `docs/architecture.png` — deleted 2026-12-01 (orphaned drawings, no
  references anywhere in the repo; the in-app Hardware Stack tab supersedes them). Recover with
  `git show c15b43e^:docs/architecture.svg`.
- `src/roster_optimizer/explainer.html` + `tools/build_explainer.py` — **retired 2026-12-01**: the
  standalone explainer duplicated the in-app Documentation sub-tabs and had gone stale — it describes
  the synthetic dataset as the data layer (9 "synthetic" mentions, zero references to
  `roster_real.db` or any real row count) and predates the LOB/roster model. `/docs` now 302s to
  `/#docs`. Full text in git at `82304c6`.
- **Engine nomenclature locked 2026-12-01** (owner): coverage-scoring was called *access* in the
  engine/Python and *adequacy* in the UI + `networks.weights`. Locked as **adequacy** (pass/fail
  radius test) and **access** (graded mean nearest-provider distance) under **scoring**, with
  **geometry** as the shared substrate below it and **objective** as the combiner; bounds are
  **adequacy_reach** (derived) and **access_clamp** (chosen). Sub-names are sections of one
  `libengine`, not separate engines. Supersedes "distance score" and the
  distance-engine/optimization-engine phrasing. Code rename (~90 sites) was drafted (§3 below)
  but **not executed in code** — the public vocabulary governs the UI, prose and the stored
  weights key; the C ABI and `SearchResult` keep the historical names.
- **Measured cost baseline 2026-12-01** — pair tests and hot-state bytes per scope (§4 below), obtained
  by replaying the reach sweep in numpy over `data/roster_real.db` (27 s for all 25,136 cells).
  This replaces the arithmetic estimates in the 2026-11-30 plan and corrects two of my own figures:
  the national entity×member store is 4.54 TB not 4.5 PB, and the 8.3× was an entity×cells ratio
  rather than a work ratio. Same numbers shipped as the Documentation → **Scoring Engine** sub-tab
  (three figures: the two journeys, the budget, the CPU plan), now the default doc tab, deep-linked
  at `#docs/scoring`. Rebuilt the same day as a narrative: a journey strip plus six step figures
  (network → cells → members/providers/radius → bitsets → score arithmetic → cost → hardware),
  all tied to one real network, replacing the three text-card figures.
- **Worked fixture 2026-12-01 — network 7 (`Test MI Comm`).** The sub-tab now follows this network
  end to end, and it was the intended fixture for S1–S9. Definition: state `mi`, counties
  washtenaw+wayne, specialties cardiology+family_medicine, LOB commercial, `radius_mode=global`
  r=15 (the build radii for those cells are 45/30/30/15 — the network radius overrides them),
  weights 0.7 adequacy / 0.3 access. It resolves to **4 cells**, 10,231 members, **20,462
  member-visits**, universe 817 entities / 3,165 provider rows. Per cell (r=15): wayne×cardiology
  371 in-county providers, 718 within r+ρ, 709 covering, **338 of them outside the county**;
  washtenaw×cardiology 138 / 605 / 358 with 220 outside. Score replay, same cells, two rosters:
  **adequacy 70.51 for the single entity 2092 (Regents of Michigan) vs 99.93 for the full universe**,
  raw access 9.57 mi vs 1.79 mi. Cost: today 12.31M cell scans + 35.90M max_distance haversines
  = 48.21M, planned 23.55M chord² tests (2.05×); planned hot state **0.13 MB** — inside one core's
  L2. Access normalization was deliberately not replayed, so no graded access value is claimed.
  The fixture no longer exists in the database (fixtures come and go with it); the numbers stay as
  the record of the measurement.
- **App shape recorded 2026-12-01** (owner): App → Sections / Data layer / Scoring Engine /
  Optimization Engine, with Adequacy Score · Access Score · Weighted Score as the public score
  names, and the Optimization Engine's search space = Universe with the Roster as incumbent.
  2026-12-01 (same day): PLAN.md restructured around that shape; work items renumbered S#/O#/D#/U#.
- **Network membership + stored per-network score 2026-12-02** (owner: *"All we need is an interface
  that shows the entities in the roster for them to manually add them to the networks"*, and scoring
  is **stored, re-scored only when membership changes**). Two new tables in `roster_real.db`:
  `network_entities(network_id, entity_id, added_at)` — entities contracted *into* a network, which is
  not the payer `roster` — and `network_scores(network_id, scored_at, membership_hash, entities,
  provider_rows, members, cells, adequacy, access, weighted, radius_mode, radius_text, detail)`, one
  row per network. A stored row is `stale` when `membership_hash` no longer matches the entity set.
  Endpoints: `GET /api/network_detail?id=`, `POST /api/network_add_entity`,
  `POST /api/network_remove_entity`, `POST /api/network_rescore`; `/api/networks` rows carry
  `entity_count`, `radius` (the one rule in force) and `score`. The Networks view lists contracted
  entities with their providers within scope (amber `0 providers within scope` badge when an entity has
  none in that geography/specialty set), the payer-roster entities available to add, Remove, and
  Rescore. Network 7 after the change: 1 entity (2092, **139 providers within scope** across its 2
  specialties), 4 cells, 10,231 members, 1,755 providers in scope in the pool, rescore 1.8 s.
- **Vocabulary: providers, not rows (owner, 2026-12-02).** *"instead of rows, we should say providers
  within scope (geography and specialty)"*. User-facing count is **providers within scope**, defined as
  provider records inside the geography **and** specialty set the network declares — the same filter the
  score uses (`_network_detail.in_scope`: `state/county` + `specialty IN (...)`), not a distance test and
  not a membership flag. Shipped in the Networks view (column header carries the
  `(geography and specialty)` gloss, candidate column header, the zero badge) and in the Scoring Engine
  step-1 card and step-4 caption. "Row" survives only where a row is literally a database row (Data
  Layer schema figure). Worked example on Test MI Comm: entity 2092 has 1,315 provider records across
  27 states → 1,176 in Michigan → 969 in wayne+washtenaw → **139 within scope** (89 cardiology + 50
  family_medicine); entity 56440 has 404 records in 15 states, **0 in Michigan** → 0 within scope.
- **UX audit + redesign plan (2026-12-02).** Four working sections rendered headlessly and measured;
  plan and mocks in `docs/UX_PLAN.md` + `docs/mock_*.html`. Findings that are data problems, not style:
  Optimization shows legacy demo-scope scores (99.61 / 99.76) while Networks shows the stored network
  score (67.35 / 88.8 / 73.78); Roster counts 109 providers "in scope" from the demo geography while
  Networks counts 139 for Test MI Comm; stored network weights use the key `distance` where the UI says
  *access* and carry a dead `columns: {}`; the read-only objective row is labelled **Adequacy —
  remainder** but carries `data-key="access"` (`web_app.py:2006`); the Optimization view ships 1,999
  collapsed `<tr>` pool rows in the DOM; Universe prints 8 specialties and ~10 counties inline per row
  (9 rows above the fold); `/api/universe` rows carry no state, so a state column is impossible today.
  - **UX redesign shipped (U3, 2026-12-02).** All four sections rebuilt to the approved mocks: header
  status line (`Test MI Comm 73.78 · scored …`) so the stored score is visible everywhere; Roster gains
  a per-network scope column and rail (**109-vs-139 contradiction gone** — Roster now shows 139 with
  the per-network breakdown); Networks loses its duplicate summary table for one card per network with a
  definition line and its stored score line; Optimization becomes tabs (Plan / On roster / Set asides /
  Candidates) + a right rail, status log deleted, zero-weight objectives collapsed to enable buttons;
  Universe shows counts with tooltips and gains sort, live search and an *In scored geography* toggle.
  Measured rendered DOM: Optimization **2,004 → 5 `<tr>`** and 144,868 → 1,302 chars (candidates render
  only when their tab opens), Universe 15,308 → 4,036 chars and 9 → 13 rows above the fold, Networks
  table gone. Server side: `_normalize_weights` read-both (`distance` → `access`, `columns` dropped),
  `/api/universe` gains `states`/`sort`/`in_scope`, payer rows gain `providers_in_networks` +
  `networks_here`. Verified by CDP-driven clicks (tab switch, weight enable → `{'efficiency':0.1}`,
  Members panel, sort/search/toggle round-trips, zero JS exceptions), not by reading code.
  **Two regressions this created, both caught by screenshot QA and now test-guarded:**
  (a) the new split left its wrapper `div` unclosed, so **Universe and Documentation nested inside the
  hidden Optimization view and rendered blank** — `showView()` set `.active`, the parent's `display:none`
  won, and a DOM dump looks fine; `tests/test_markup_structure.py` now asserts all five views share one
  div depth and that every literal `getElementById` target exists.
  (b) the new `in_scope` filter matched **county names**, returning **5,298** entities for SE Michigan —
  407 of them in other states' Wayne counties (nc 254, oh 215, ny 152, in 150, ms 11 …), because a
  geography is a set of **(state, county)** cells, not counties. Correct total **4,891** = the engine
  pool (11,344 providers). Now filtered through a temp table of the pool's pairs and guarded by
  `tests/test_universe_scope.py`, which plants a North-Carolina-Wayne decoy and asserts no in-scope row
  is later labelled *outside scored geography*. Lesson: any new scope predicate must be (state, county).
- **Counts are bare numbers in table cells (owner, 2026-12-02).** *"in any tables for entities and the
  columns that show specialties, counties, or states, you show 'sp', 'co', and 'st' inside the cell.
  Can you delete those? I think only the number is important"*. The column headers already carry the
  meaning, so the suffixes were noise; the full specialty/county/state list stays in the hover tooltip
  (dotted underline on `.cnt` marks a hoverable count).
- **Servicing providers / members served (owner, 2026-12-02, schema v8).** The owner asked for
  "Servicing Providers": *how many providers are within servicing distance of at least 1 member of a
  network that entity is in*, and flagged the multi-network case. Measured before building:
  the provider-side count is **saturated** on this member sample — REGENTS 139/139 and IU Health
  337/337 at *every* radius from 1 to 25 mi, nearest-member p50 0.14 mi / max 0.75 mi — because a
  dense sample makes "within r of some member" almost always true (Wayne: 8,762 members ≈ 7/sq mi ⇒
  ~22 members expected inside a 1 mi circle). The same relation counted from the member side does
  discriminate, so the Roster now shows **both**: `SERVICING` (139 of 1,315 records) and
  `MEMBERS SERVED` (5,554 of 10,231). Per-cell detail in the tooltip exposed a real hole the old
  number hid: REGENTS covers Washtenaw cardiology 1,465/1,469 and Washtenaw family medicine
  1,465/1,469, Wayne cardiology 4,089/8,762, and **Wayne family medicine 0/8,762** — it has no
  family-medicine record in Wayne at all (72 cardio Washtenaw + 17 Wayne, all 50 FM Washtenaw).
  Rules: **membership, not reach** (`network_entities`); the radius in force is the *network's*;
  a record in a scoped county holding no members services nobody; small networks (≤32 cells) also
  report cells the entity leaves empty. Multi-network entities are a **union deduplicated by record
  id and by member id, never a sum** — the id sets are stored for exactly this. Reach-without-
  membership is shown as a dashed network chip with `?` (IU Health: reached by Test IN Comm, a member
  of nothing → servicing 0). Computed inside the rescore pass (network 7: +0 s measurable; the pass
  itself 1.9 s) with a pair budget (`_SERVICE_PAIR_BUDGET`) that flags `truncated` instead of
  reporting a partial count as final; network 8 (736 cells, 41,059 members) rescores in 61.8 s, which
  is where a native port would pay. Side-effect fix in the same pass: a network with no entities no
  longer stores a 0.00 score row, so the UI keeps saying *not scored — add entities*.
  Guarded by `tests/test_network_service.py` (far record services nobody; scoped county with no
  members; out-of-scope specialty not counted; union across two overlapping networks is 2 not 4;
  reach ≠ membership). Width regression this created (NETWORK/Remove pushed behind the rail at
  1440 px) fixed by narrowing the rail to 262 px, allowing numeric headers to wrap, and moving the
  members denominator into the tooltip.
- **Two networks, two objectives; entities are not members (owner, 2026-12-02).** The Networks suite
  strip displayed `0.7 / 0.3` under the label *objective · adequacy / access*, which reads as a
  suite-wide objective function. There isn't one: `networks.weights` is per-network, and the strip
  only collapsed them because both happened to match (it would have printed `varies`). The stat is
  gone — the strip now reports a genuine suite fact (`specialties across the suite`) — and each card
  states its own: `objective: adequacy 0.7 / access 0.3` with a tooltip saying each network carries
  its own balance. The card header's number was renamed `weight ×1` → **`suite weight ×1`** (its
  share when network scores are combined), because it was being read as an objective weight.
  Related surface, found while fixing this: the Optimization rail's sliders post to
  `/api/set_weights`, i.e. they drive the **live roster in the current scope**, not any network — so
  the panel is now titled *Objectives — live roster* with that stated in the hint. The Networks page
  intro no longer says `× objective`; it says each network has its own. (`/api/set_weights` itself
  was removed with the Optimization section on 2026-12-02 — the sliders went with it.)
- **Vocabulary: "members" = people, never entities (owner, 2026-12-02).** The Networks card button
  read `Members (1)` while the score table two rows below had a `Members` column meaning 10,231
  people. Now: **`Entities in network (1)`**, score table `Members (people)` and
  `Entities in network`, scope line `4 cells · 10,231 members (people)`, and staleness wording
  `membership changed` → `entities in this network changed since scoring`. `tests/test_terminology.py`
  forbids the old forms (`>Members (${`, `<th>Members</th>`, `<th>Entities</th>`, the suite-wide
  objective label, `membership changed`) and requires the new ones, so the collision cannot drift
  back.
- **Engine correctness fix 2026-12-02 — adequacy ignored specialty inside a cell.**
  `engine.cpp` gated a (county, specialty) cell on "this entity has ≥1 provider of that specialty"
  and then tested **every** provider of that entity for coverage, so a contracted entity's other
  specialties counted as access for this cell. Only visible when one entity has pooled providers in
  more than one specialty, which is why the parity suite missed it (single-specialty fixtures).
  Measured on network 7 (r=15, entity 2092, county-scoped pool): adequacy **73.25 → 67.35**; the
  wayne×family_medicine cell went **0.4687 → 0.2327** (its 0 in-county family doctors were being
  served by the entity's cardiology rows). Fixed by bucketing providers per (entity, specialty) and
  building each cell's mask from its own bucket — which also removes those haversines. The fix then
  reproduced the numpy oracle exactly (the reference path has since been retired, 2026-12-08).
  Regression: `tests/test_specialty_scope.py` — proven to fail against the pre-fix build
  (a family-medicine-only cell scored 100.0 instead of 0.0) and green after. The same entity-level
  gate still shaped the **access** path until S4 (2026-12-08).
- **Docs wording 2026-12-02** (owner: *"the network box should just say the network name, 7 means
  nothing"*, *"You can't have both"* radii): every user-facing figure now names the network
  (`Test MI Comm`), never its id; step 1 shows **one** radius rule — the network radius in force —
  with the per-cell build radii only in the Data Layer figure where they are produced; and the
  step-1 card lists the entities actually contracted into the network, their in-scope provider rows
  and the stored score, with the universe (817 entities / 3,165 rows) demoted to a one-line note
  that it is the search space, not the network.
- **Docs + UI revision 2026-12-01 (owner review of the step figures).** Doc tab strip reordered to
  Hardware Stack → Data Layer → **Scoring Engine** (still the default selection). Step 1 uses
  **network radius** vs **build radius** and glosses *universe* (817 entities that could be
  contracted = the search space), *provider rows* (3,165 NPD records, ≈3.9 per entity) and *roster*
  (the contracted subset). Step 2 prints the bound names on the circles and states which score reads
  what: **adequacy = the pass/fail bit, access = the nearest distance**, one sweep feeding both.
  Step 2 now overlays the **roster as dark squares on the universe pool** — measured: one-entity
  roster (2092) covers Wayne × cardiology with 104 providers → **4,431 / 8,762 members, mean 13.93
  mi** vs the universe's 8,762 / 8,762 at 1.49 mi; Washtenaw × cardiology 105 providers →
  1,465 / 1,469 at 4.28 mi. App-wide: the network editor's radius options are now *Build radii* /
  *Network radii per specialty* / *Network radius*, the network list prints `network radius 15 mi`
  or `build radii (per cell)`, and the Data Layer schema figure annotates
  `cells.radius_mi = the build radius`.
- **Optimization section tabled (owner decision, 2026-12-02).** The roster/network/universe data
  layer comes first. The Optimization view, its client wiring and the in-process scoring engine it
  drove were removed from the working app; they return as one change from commit `dab823e`
  (`git show dab823e:src/roster_optimizer/web_app.py`). The sidebar entry carries a `soon` badge and
  no endpoint behind it is open. `/api/set_weights` went with the removed sliders.
- **Purity pass (2026-12-02).** Nothing is held in memory as a second copy of the tables: no working
  roster, no candidate list, no set-asides, no scoring window. SQLite answers every request. The only
  engine user is `_score_network`, which builds one engine per network from SQL and stores the result
  in `network_scores`; a small warm-engine LRU (plus the scope DataFrames that built it) and a
  per-network service-row validity record are derived state, keyed by database-file birthtime and a
  fresh county-type read — score writes never invalidate them.
- **Geography picker dropped (2026-12-02, commit 425e30e).** `geography.py` removed; the networks
  table is the only scope source. An ad-hoc geography is a saved network. References removed from
  PLAN.md the same day.
- **Scoring Engine rework S1–S9 (2026-12-08).** All nine items shipped in one day except S7b, which
  was deferred (owner decision — see §2). Details and measurements in §2 below.
- **Parity gates retired (2026-12-08, `d09df97`, owner decision: keep it simple).** The pure-numpy
  reference (`scoring.py`) and the tests that compared the native engine to it
  (`test_native_parity.py`, `test_real_distance_parity.py`, `test_reach_prune_parity.py`,
  `test_specialty_scope.py`) are deleted. The native engine is now the only scoring implementation.
  What still guards it: the incremental-union gate (S3), the scale and monotonicity gates (S8), the
  disk-cache gates (S6), and the membership / roster / LOB gates — 50 tests. The historical parity
  numbers in this log stay as records; nothing in the current tree reproduces them.
- **Hygiene pass (2026-12-09, `132eca6`).** ruff 103 → 0, mypy 9 → 0, pytest 50/50, figure-script
  output byte-identical, boot smoke green. Per-file ruff ignores with rationale comments
  (`draw_scoring_walkthrough.py` style) and a mypy pandas override landed in `pyproject.toml`.
- **Docs cleanup (2026-12-09, this file).** PLAN.md split: the forward-looking plan stays in
  `docs/PLAN.md`; the chronological record moved here. Dead artifacts removed: `scripts/demo.py`
  (broken since `d09df97` — imported `compute_coverage`, which died with `scoring.py`),
  `notebooks/dev.ipynb` + `notebooks/test_optimizer.ipynb` (imported modules that exist nowhere in
  the repo: `synthetic_data_generators`, `network_optimizer`), `notebooks/visualization.svg`
  (orphaned since May 2026, zero references). `.pytest_cache/` moved from the local
  `.git/info/exclude` into `.gitignore`.
- **Servicing math fixed (2026-12-09).** The "Servicing by network" rail summed per-entity
  `members_served`; member sets overlap across entities, so it reported impossible numbers —
  "57,367 of 41,059 members" (IN), "602,114 of 339,939" (TX). The rail now reads per-network
  UNIONS computed server-side from the stored member-id sets (`_network_service_aggregates`):
  IN 25,233 of 41,059, TX 251,040 of 339,939 — both exact, both cross-checked against
  independent SQL over the stored sets. Servicing-provider counts stay sums: provider records
  are disjoint across entities, so a sum there IS the union. Two supporting fixes:
  `_SERVICE_ID_CAP` 20,000 → 1,000,000 (the TX entities each serve 185K–219K members; over the
  old cap their id sets were dropped while `truncated` stayed False — that flag only tracked the
  pair budget), and dropped sets are now flagged `ids_capped`: counts stay final, a union over
  capped rows degrades to a true lower bound ("≥" in the UI), never to a sum. The per-entity
  cross-network fallback changed sum → max for the same reason, and a single-network entity is
  exact by construction (nothing to dedupe across). Suite 50 → 53.
- **Engine eligible-list store removed (2026-12-09).** The S7b assessment (what a shared build
  would cost) measured the engine's largest per-build copy and found it dead: `eligible_of_cell[c]`
  copied each specialty's full entity list into every cell — 736 cells (IN) / 2,032 (TX), an
  average of 38,787.5 entities per cell, identical on both networks — while only 8 distinct
  lists (~1.2 MB) exist. No scoring path reads the store: `mask_for` uses the reach index,
  `union_apply` and the distance loops use `entity_can_serve`. It cost 114 MB (IN) / 315 MB
  (TX) of RAM, and the serializer flattened the same copies into the bundle — 81% of the TX
  bundle. Removed: cells now carry specialty counts; `eligible_pairs` survives as a computed
  diagnostic (engine_stats ABI unchanged). Serialize version 1 → 2, so old bundles are cleanly
  rejected and replaced on the next save. Measured: bundles IN 174 → 63 MB, TX 398 → 79 MB;
  RSS with both networks resident 1,586 → 1,172 MB; scores bit-identical; warm-disk rescore
  3.5 s / 8.2 s. Two supporting fixes: `_save_disk_bundle` skipped an existing bundle directory,
  stranding version-mismatched bundles forever — it now removes the stale dir before the atomic
  rename (S6 gate H covers it); and `tests/conftest.py` redirects `_DISK_CACHE_DIR` to a
  per-test temp dir, because every pytest run that scored a network leaked bundles and pool
  pickles into the real `engine/cache/` (71 stale entries swept; cache 476 → 225 MB). S7b's
  full Build/View split stays deferred behind its three triggers (first overlapping network
  pair; suite > ~8 engines or ~2 GB resident; a surface needing ad-hoc geography < 2 s); O2
  ships on the current per-network engine model. Suite stays 53; S6 gates A–H pass.
- **O1 search mechanics shipped (2026-12-16, `a8b182c`).** Sub-numbered because the O1 spec had
  three mechanics and two shipped. **O1.1 roster bookkeeping:** the entity-name set is the source
  of truth and the provider-row DataFrame is materialized from the pool on demand (cached,
  invalidated on every add/remove) — the seventh defect (the quadratic per-add pandas
  filter+concat, `_add_entity`) is gone; entity matching is case-insensitive. **O1.2 upper-bound
  prefilter:** additive ABI `engine_touchable_entities` exports the build-time reach-index
  contributor set (lazy, cached natively, survives the S6 disk round-trip); `_candidates` skips
  non-contributors only when every metric weight is 0 — the guard is exactness: a non-contributor's
  weighted delta is exactly 0 only when the objective has no metric term (a metric weight shifts
  the normalized sums even with zero geographic reach). Real-data proof, network 32 (IN
  statewide): 261,965 → 20,051 candidates per sweep (92.3% cut); exactness gate max |delta|
  0.000e+00. 8 gate tests (`test_search_mechanics.py`, `test_touchable_prefilter.py`); suite
  57 → 65. **Open from the O1 spec:** lazy greedy with cached marginal gains and top-K swap
  ranking (`gain(out) − loss(in)`) — the shipped loops still recompute candidates per round and
  evaluate all swap pairs.
- **O2 network-scoped search shipped (2026-12-16).** The Optimization section returned from its
  2026-12-02 parking as the **per-network membership optimizer** (owner decision 2026-12-09: ships
  on the per-network engine model; S7b stays deferred behind its three triggers — networks 32/33 do
  not overlap). The candidate set is (payer roster ∩ network target LoB ∩ reach) — subset selection,
  since membership is chosen, not derived. Mechanism: `RosterOptimizer` gained an `eligible_entities`
  gate; `_score_network`'s engine acquisition was extracted to `_acquire_network_engine` (shared
  warm cache, fingerprint-keyed); `_optimize_network` runs the scoped search and returns a
  **proposal** — it restores the saved membership before returning and writes nothing;
  `_apply_network_plan` is the sole writer (membership edits + rescore, keeping the roster-master
  gate: no un-contracted entity, ever). Endpoints `POST /api/optimize_network` and
  `POST /api/apply_network_plan`. The view returns under new `optnet-*` ids — the old shared-roster
  UI at `dab823e` stays tabled, so the `TABLED_IDS` guards remain meaningful. Real-data proof
  (read-only, proposal invariant held on both): net 33 TX 3→5 members (9.78→9.83), net 32 IN 5→6
  (17.95→18.35). Apply is not exercised against the real DB (it writes). 5 gate tests
  (`test_network_optimize.py`); the parked-seam markup test became `test_optimization_section_is_live`;
  suite 65 → 70. **Not in O2:** the collective objective and extension economics (O3, needs the
  entity-identity decision) and the measured O4 baselines.
- **O3 design settled (2026-12-17, owner discussion — design only; no code yet).** The owner framed
  O3 concretely: start from an empty roster and two empty networks (a broad Michigan statewide and a
  regional one) and optimize the **whole suite** at once, adding entities to the roster to maximize
  the combined objective. Decisions: **cost model** — contracting costs, extending costs less than a
  fresh contract (the "cheaper amendment"; recommended extend = 0.5 × contract), membership is free;
  costs sit on the objective scale (Σ suite_weight × score), so a contract is added only when
  (gain − cost) > 0; removal is free (it never helps under adequacy/access). Magnitudes are tuning
  knobs, to calibrate against real runs. **Membership is chosen by the objective** — not derived, not
  cost-gated. **Search: greedy roster-first** — add the entity with the largest net gain, re-derive
  membership, repeat (the Phase 1 greedy-add lifted to the suite objective); joint optimization is a
  later upgrade if greedy leaves value on the table. **Entity identity (closes §2's open decision):**
  contract a single org-NPI record; do not merge by name (names are fuzzy; ~700 same-named
  "ABILITY NETWORK" records are distinct registrations); a family counted as one is an explicit,
  manual grouping. **Narrow-vs-broad:** a per-network linear size penalty — subtract λ × (entities in
  the network); assign an entity only when its score gain beats λ — shaped into the objective now,
  switched on later. **S7b stays deferred:** the per-network engine is parallel-friendly (independent
  instances; the CDLL bridge releases the GIL; ThreadingHTTPServer), so a small suite scores each
  network in parallel with no shared state; one engine instance is single-threaded by design, so
  parallelism is across networks, not concurrent calls into one instance. Search space = the universe
  cut by reach (O1.2 touchable prefilter). Build needs: LOB visible to the engine + the per-LoB
  contract representation in the move set. Captured in PLAN §5.2 (O3) and §2 (entity identity).
- **Collective objective normalized to the 0–100 scale (2026-12-18, owner decision).** The owner
  asked for the suite objective to "sum to 100": the collective is now the weight-normalized
  average, (Σ suite_weight × score) / Σ suite_weight − costs, so it sits on the same scale as a
  single network's weighted score and stays comparable as the suite grows or shrinks; an
  all-zero weight set contributes 0 for the score part. Costs subtract on that same scale, so the
  cost knob keeps its meaning. The move ranking inside a run is unchanged (Σw is constant during
  a run, so the normalization is a monotone rescale); the per-move score part is divided by Σw
  too, so the plan table and the objective card read on one scale. The trade the owner accepted:
  no breadth reward — a second network that scores below the first dilutes the average. Gates:
  `test_collective_objective_is_a_weighted_average` (weights 1/3 on disjoint counties) plus the
  `collective_objective` unit gates in `test_suite_objective.py`, incl. the zero-weight guard.

---

## 2. Scoring Engine S1–S9 — status as shipped (2026-12-08)

- **S1 — measure first.** `tools/bench_scoring_engine.py` — per-network phase timings for
  load/build/score/add/remove against the real database; verifies stored `network_scores` against
  the current code. Baseline: `engine/bench/baseline_2026-12-08.txt`. The C++ bench binary (the plan
  called for `engine/bench/`) remains open — the Python bench covers the need.
- **S2 — locality.** County-local lazy masks shipped (masks materialized per (entity, cell) on first
  request, distance capped at the county's largest cell radius); squared-chord pass/fail test shipped
  in `mask_for` — build-time unit vectors per member and provider, dot product per pair, and a
  `kChordBand` (1e-12 slack) boundary fallback to haversine so every mask bit is bit-identical to the
  old gate. The adequacy_reach (r + ρ) prune shipped the same day: one dot product per provider against
  the county centroid unit vector, cosine-form bound cos((r+ρ)/R) with the kChordBand margin; reach
  resolves lazily from unit vectors instead of a stored provider×county matrix (~16 GB at national
  scale). SE-Michigan measured: coverage path 1.00 → 0.28 ms/candidate, score 16× faster, identical
  scores; mask bytes down ~25×. Build cost grows by one trig set per point (SE-MI build 0.05 → 0.28 s).
  Gate `tests/test_reach_prune_parity.py` (wayne+isabella scope where the bound fires).
- **S3 — adequacy incremental.** Union + refcounts in `engine.cpp`: per-cell roster union with uint8
  refcounts per (cell, member-in-bucket); add/remove folds one entity's masks; score reads cached
  counts; candidate = one popcount of (cand & ~union). Gate `tests/test_s3_union_parity.py`:
  add/remove round-trip, forward-vs-reversed order, removal == smaller fresh roster, clear+re-add —
  max diff 0.00e+00. Score phase 0.013 → <0.001 s (MI), TX deltas 13.6 → 3.8 ms/cand; stored scores
  unchanged on all five networks. Remove still paid the distance-state recompute (CA 24.9 s) — that
  was S4's scope.
- **S4 — access proper.** Scoped removal shipped: `remove_roster_state` + `recompute_m1n_scoped`
  recompute only the (county, specialty) pairs the leaving entity served. The persistent clamped
  distance cache shipped the same day: entries are uint16 hundredths of a mile, clamped at each
  county's largest cell radius; the prune inside dist_for is now a roster-independent relevance bound
  (provider_relevant), so the cache survives add/remove and a removal recompute reads cached arrays
  instead of haversine. Measured: remove_one 24.9 s → 0.006 s (CA), 11.1 s → 0.006 s (TX),
  0.28 s → 0.001 s (MI); stored 2-decimal match holds on all five networks; quantization
  (≤ 0.005 mi) left every parity gate inside tolerance. Specialty scoping shipped the same day:
  dist_for is keyed (entity, county, specialty) and loops the specialty bucket, fixing the
  entity-level gate that inflated access until now. Access moved monotonically down (MI 13.70 → 5.14,
  IN 26.05 → 8.79, TX 29.18 → 10.89, CA 52.01 → 25.32, FL 51.64 → 25.42); adequacy unchanged; stored
  rows re-scored and matching on all five networks. **The no-access sentinel (the plan's third
  sub-item) was not implemented** — nothing in engine.cpp distinguishes "no provider of this
  specialty exists" from "absurdly far"; revisit only if O3 needs that distinction, otherwise drop it.
- **S5 — providers by reach, not county.** Engine holds a build-time reach index: (county, specialty,
  entity) → providers whose metric ball can touch the county (adequacy_reach bound with the kChordBand
  margin). mask_for and dist_for loop only providers in reach; the per-mask prune dot product is gone.
  `load_pool` never strips providers geographically; the env flag RO_PROVIDERS_BY_REACH was removed
  after review, so providers-by-reach is unconditional. Move against the county-stripped pool,
  adequacy/access: MI 9.30/5.14 → 9.37/5.16, IN 22.70/8.79 → 23.80/9.13, TX 26.59/10.89 → 26.75/10.93,
  CA 43.02/25.32 → 43.13/25.35, FL 49.34/25.42 → 49.50/25.50. Monotonic up as expected (pool is a
  superset); IN moves most (border counties). Cost: load ~4 s (national pool), build 3.5–5.5 s (index
  over 837k providers), deltas 1.5–4.4 ms/cand. Stored rows re-scored under the new default; the
  baseline in `engine/bench/baseline_2026-12-08.txt` carries the new values and matches on all five
  networks.
- **S6 — cache + retrigger semantics.** The engine serializes its roster-independent build state (reach
  index, coverage masks, distance cache) into `engine/cache/<sha1-of-build-key>/engine.bin` beside a
  `meta.pkl` holding the members/pool/thresholds frames. Atomic temp-dir + rename write; a failed or
  half write degrades to a rebuild, never a crash. `_score_network` loads the bundle before touching
  SQLite. The bundle key is a stable hashlib digest — the build key used to carry a per-process
  salted `hash()`, which made every app process mint its own bundle. Roster state is never cached: it
  is replayed as an add-list after load. Load reads the buffer and memcpy-deserializes into
  engine-owned arrays (mmap deferred — the buffer is read once either way). Measured: MI cold
  11.0 s → disk-hit 3.7 s; CA cold 30.8 s → 14.0 s, where ~10 s of the residue is roster replay
  (`add` over six entities) — S7 territory; load itself is ~3 s (pickle 0.5 s + deserialize/prepare
  2.5 s). Gates: bit-identical scores on same-order and reversed round trips, removal parity to empty,
  truncated buffer raises, half/corrupt/missing bundle degrades to None, failed save leaves nothing
  behind — `tests/test_s6_disk_cache.py` PASS.
- **S7a — shared pool pickle.** The national pool is scope-independent, so one shared pickle per
  database (`engine/cache/pool/<key>.pkl` plus a process-level cache) replaces the per-network copy.
  Bundle metas dropped from ~80 MB to ~204 KB; a second network in the same process loads its pool in
  0.5 s instead of a SQL pass (net 30: 30.8 s → 25.6 s). Scores bit-identical.
- **S7b — per-network views. DEFERRED (owner decision, 2026-12-08).** Per-network view state over one
  shared build needs a C++ state refactor (union masks, refcounts and m1n are per-roster today) and a
  memory budget: per-view m1n costs members × specialties × 8 bytes per network. No saved network pair
  shares geography today, so the payoff lands when real overlapping suites exist — i.e. it rides with
  O2/O3.
- **S8 — gates.** `tests/test_network_scale.py` — warm-switch budget (< 1 s), SE-MI build ≤ 15 s,
  Michigan statewide ≤ 60 s single-threaded, reach-pool adequacy monotonicity (reach-pool ≥
  county-scoped). All green on the real database 2026-12-08: warm switch 0.02 s on both scale
  networks; SE-MI build 3.0 s; Michigan statewide 3.8 s; reach-pool adequacy ≥ county-scoped on SE-MI
  (87.479795 vs 87.479795, non-vacuous roster). **Fixture note:** the script is manual (`main()`; not
  collected by pytest) and its network ids (27 two-counties, 28 = 736 cells Indiana statewide) belong
  to the 2026-12-08 database; the current database holds different saved networks (32/33), so
  re-point the ids before re-running. The PLAN's original networks 7/8 fixtures no longer exist.
- **S9 — threading.** The reach-index build now runs in parallel over (entity, specialty) work items;
  each item writes only reach keys carrying its own pair, so per-thread buffers merge without a lock
  and per-key provider order is preserved. Michigan statewide build 3.84 s → 3.31 s; the wall is now
  dominated by the pandas `_prepare` (~2.5 s), which is Python-side and outside S9. The unit-vector
  trig loops stay serial: a parallel attempt broke coverage and was reverted (measured cost negligible,
  ~0.2 s). ThreadSanitizer cannot run on this host ("interceptors not installed"), so races were
  checked by determinism stress instead: 5× native parity identical at 0.0001 pt and 3× scale
  identical at 87.479795.
- **D2 closure (2026-12-08) — data layer.** Counties bare lowercase + `states` authoritative (v9
  migration); radius canonical per mode — `global` keeps `radius_mi` with `radii='{}'`, `county_type`
  keeps `radii` with `radius_mi` NULL (the startup migration and the save path each enforce one column
  per mode); `state` survives only as derived `states[0]`; `network_scope_spec`/`scope_hash` read the
  canonical form and ignore the unused radius column. This unblocked S2 and S6.

---

## 3. The drafted rename map (2026-12-01 — NOT executed in code)

Drafted to land with S1; S1 shipped the bench but the code-level rename did not happen. The public
vocabulary (adequacy / access / objective) governs the UI, prose and the `networks.weights` key
(migrated read-both: `distance` → `access`, dead `columns` dropped — that part shipped). The C ABI
keeps `engine_score` (adequacy), `engine_score_distance` (access), `engine_set_objective(…,
distance_weight)`; `SearchResult` keeps the legacy `access_score` / `distance_score` fields; the
`networks.radius_mode` value `'dataset'` was never seen in a database (current modes: `global`,
`county_type`), so that rename row is moot. The map, for the record:

| drafted (2026-12-01) | became in practice |
|---|---|
| `engine_score` / `engine_score_candidate` → `engine_adequacy_score` / `_candidate` | not executed — `engine_score` still means adequacy |
| `engine_coverage` → `engine_adequacy_mask` | not executed |
| `engine_score_distance` / `_candidate` → `engine_access_score` / `_candidate` | not executed — `engine_score_distance` still means access |
| `engine_distance` → `engine_access_min_table` | not executed |
| `engine_score_weighted` / `_candidate` → `engine_weighted_score` / `_candidate` | not executed |
| `engine_set_objective(weights, distance_weight)` → `(…, access_weight)` | not executed — `distance_weight` is the public access weight |
| oracle `access_score()` *(= coverage)* → `adequacy_score()` | oracle retired 2026-12-08 (`d09df97`) |
| oracle `distance_score()` *(= graded)* → `access_score()` | oracle retired 2026-12-08 |
| `NativeScorer.score` / `.distance_score()` → `.adequacy_score` / `.access_score` | class never shipped under that name; `NativeEngine.score()` / `.distance_score()` kept |
| `SearchResult.access_score` / `.distance_score` → `.adequacy_score` / `.access_score` | not executed — legacy fields kept |
| `networks.weights` key `"distance"` → `"access"` | **executed** (read-both on load, rewrite on save; `_normalize_weights`) |
| `networks.radius_mode` value `'dataset'` → `'build'` | moot — no database ever stored `'dataset'` |
| `cells.radius_mi` called "dataset radius" in UI/prose → **build radius** | **executed** (vocabulary lock; "dataset radius" banned) |
| `networks.radius_mi` (`radius_mode='global'`) → **network radius** | **executed** (vocabulary lock) |
| log `Final Score: … (access: …)` → `(adequacy: …)` | not executed |

Lifecycle names stayed as-is throughout (`engine_build/free/add/remove/clear_roster/set_aside/
is_in_roster/entity_count/cell_count`) — they belong to no scoring section. The engine.h comment
"access (remainder) + distance (distance_weight) + weighted metric means" uses the internal names:
engine *access* = the binary-coverage remainder (public **adequacy**), engine *distance* = the
graded term (public **access**).

---

## 4. Pre-S1 cost model and defect list (2026-12-01 — historical)

Distance computations per engine build, and the hot-state bytes each layout needed (county centroid
+ ρ per county), measured by replaying the reach sweep in numpy over `roster_real.db`:

| Scope | then: trig calcs | chord² tests | ratio | hot bytes then | hot bytes chord² |
|---|---|---|---|---|---|
| SE-Michigan | 296,808,270 | 207,354,444 | 1.43× | 0.72 GB | 1.64 MB |
| Michigan | 1,965,123,500 | 417,796,491 | 4.70× | 4.50 GB | 4.73 MB |
| National | 2,381,769,251,160 | 24,387,738,430 | 97.7× | 4.54 TB | 187 MB |

- **then** = the `max_distance` provider×member scan + the entity×member matrix, both haversine with
  trig. 71% of Michigan's trig work was that one scan — 1.40B of 1.97B calcs — existing to produce a
  single scalar. Deleting it was the largest measured win available before any cleverness.
- **Two earlier figures were wrong and were corrected:** the national entity×member store is
  **4.54 TB**, not 4.5 PB; and **8.3× was an entity×cells ratio, not a work ratio** — measured
  pair-test ratios are 1.43× / 4.70× / 97.7×, because reach circles overlap heavily in dense
  counties. So at state scope reach pruning is a **memory + correctness** change (providers by
  reach, not county); at **national** scope it is an existence proof (97.7×).
- The full-space bitset store was the reason county-local indexing mattered: `E × C × ⌈M/64⌉ × 8` =
  **46.7 GB virtual at Michigan** (alive only on untouched zero pages) vs **0.05 MB** for county-local
  masks. Michigan's whole planned hot state — 4.73 MB — fits inside this box's **9 MB L3**; the
  national 187 MB does not, which is what per-network views (S7b, deferred) solve.

Optimizer preview **4.2 s** at SE-Michigan and `/api/state` **0.6 s** (that call evaluated ~2,000
candidate deltas); app ready ~100 s after launch. **Both describe the pre-purity-pass app** (live
in-process engine, `/api/state` full-state call) — the 2026-12-02 purity pass removed both shapes.

Defects with locations in `engine/native/engine.cpp` as it stood 2026-12-01 (661 lines,
single-threaded; the file is 1,531 lines after the rework):

| Defect (2026-12-01) | Fixed by |
|---|---|
| `:170` `cell_covered_count` re-ORs every in-roster entity's mask per call and allocates a temp `std::vector<uint64_t>` per cell → every score/candidate is `R × C × words` | S3 (cached counts; candidate = one popcount) |
| `:220` `recompute_m1n` re-scans all providers per entity; `:394` builds `providers_of_entity` then discards it | S4 (scoped recompute) |
| `:431` `max_distance` computed by a full P×M haversine scan, used as penalty constant + init value + normalization scale | S4 (scan deleted; clamped uint16 cache) |
| `:403` per-entity loop over **all** specialty-matched cells (83 at MI scope) | S2/S5 (county-local masks; reach index) |
| `:616` `engine_remove` triggers a full `recompute_distance_state()` — why `enable_swaps=False` was not a preference | S4 (remove_one 24.9 s → 0.006 s) |
| `search.py:149` — pandas filter + concat per add, quadratic in pool size | **open — that is O1** (`_add_entity`, `search.py:146–152`) |

Current measured performance (the successor to every number above):
`engine/bench/baseline_2026-12-08.txt` — five real networks; candidate deltas 1.5–4.5 ms end-to-end
through the Python bridge; add/remove ~0.001–0.010 s; MI statewide build 3.3 s; warm switch 0.0 s.

---

## 5. Phase 1 narrative — real data layer (DONE 2026-11-30)

Result: `data/roster_real.db` — providers 837,621 (the 8 benchmark specialties; 80% exact site
coords, 20% ZIP-centroid fallback), entities 264,731 (107,295 orgs + 157,436 solos), members
2,166,060 (QHP exact), cells 25,136, roster starts empty. UI conformance live: `/api/universe`
server-side search/filter/pagination, capped `state_json`, SQL-light roll-ups. Acceptance verified
at michigan scope (4m build, cardiology×washtenaw search, real entity adds move the score): search
the real universe, **Add real entities through the UI**, watch them appear in Roster with LOB
badges; the roster starts empty and grows through the app.

The geography presets are gone — `geography.py` was dropped 2026-12-02; an ad-hoc geography is a
saved network, and the networks table is the only scope source. On the real DB the shapes stay the
same: a `michigan` network = 83 real counties, `se-michigan` = real Wayne/Oakland/Macomb.

Measured cost (better than feared): scope engine builds are one-off per scope — SE-Michigan ready
~100 s, full Michigan **4m07s** (vs the 25–35 min feared); after that, search/Add/remove are
interactive. Add/remove themselves never rebuild; only scope/selection changes do. S6 makes even
the build warm. (Both paragraphs describe the pre-purity-pass app shape; the engine side was
reworked by S1–S9 on 2026-12-08 — see §2.)

---

## 6. Post-Phase-1 UI semantics (2026-11-30, as shipped)

| Change | Semantics |
|---|---|
| Universe un-scoped (owner decision) | Search/filter ALL entities from any scope; engine/scoring stays geography-scoped. Rows outside the scope carry `out_of_scope` + no Δ (they score once a geography covers them). |
| State filter + county cascade | State select narrows the county typeahead via server-provided `counties_by_state`. With filters active, counts / sort order / county lists are computed **over the matching providers**, not the entity's national footprint. |
| Roster provider counts | "X of Y" = providers here (current scope) · total everywhere — resolves the 713-vs-3 confusion. |
| Remove from roster | `POST /api/remove_roster`; Remove buttons on both the Roster table and Universe rows (badge flips via re-fetch). DB row + live engine + roll-ups stay consistent. |
| Action latency | Add/Remove return in ~0.8–0.9 s — the POST response IS the full state (no re-fetch). The optimizer preview was debounced (700 ms) and client-serialized — that preview belonged to the pre-shelve Optimization UI, removed 2026-12-02. |

**Standing rule (from Phase 1.3):** every table in Roster and Universe is server-side
paginated + searched (name / specialty / county) with roll-ups from SQL aggregates
(`COUNT`/`GROUP BY`) — these tables hold hundreds of thousands to millions of rows, so no
full-pool Python renders. Add-to-roster semantics unchanged (tag `commercial`, mirror into the
roster table) but entity lookups are server-side.

---

## 7. Retirements of 2026-12-09 (the docs-cleanup pass)

- `scripts/demo.py` — deleted. Broken since `d09df97` (imported `compute_coverage`, which died with
  the numpy reference); no test, route or script referenced it.
- `notebooks/dev.ipynb`, `notebooks/test_optimizer.ipynb` — deleted. Both imported modules that
  exist nowhere in the repo (`synthetic_data_generators`, `network_optimizer`); neither had run in
  years. Git history preserves them.
- `notebooks/visualization.svg` — deleted. Orphaned since May 2026; zero references anywhere.
- `.pytest_cache/` — moved from the local `.git/info/exclude` into `.gitignore` so the exclusion
  travels with clones.
- Kept, flagged: `docs/assets/scoring_engine_walkthrough/` (the draw script + PNG the in-app panels
  grew from) — unreferenced since `dc6d97c` removed the PNG pipeline, but small and historical.

---

- **O3.1 — cost model + collective objective shipped (2026-12-17, `ff0200e`).** New
  `suite.py`: `CostModel` (contract cost, extend cost locked cheaper than a fresh contract at
  0.5 ×, per-network size-penalty slot λ default off), `contract_cost`, and
  `collective_objective` — initially Σ (suite_weight × score) − contract cost − size penalties.
  Costs live on the objective scale, so a contract is added only when its gain − cost > 0;
  membership stays free. 7 gate tests (`test_suite_objective.py`); suite 70 → 77.
- **O3.2 — greedy roster-first suite optimizer shipped (2026-12-17, `dde8823`).** New
  `suite_optimizer.py`: `SuiteNetwork` (one network's engine + scoped pool/members/thresholds +
  target LOBs + objective), `SuiteMove`/`SuiteResult`, and `optimize_suite()` — the greedy
  roster-first loop from PLAN §5.2. Each round estimates every candidate's net gain (Σ
  suite_weight × the engine's candidate delta − `CostModel.contract`), commits the best
  positive-net contract, then re-derives every network's membership by re-running the O2 scoped
  search (exact, owner decision 2026-12-17). Entity identity is the single org-NPI record. The
  whole run is a proposal — engines restore to the membership they were acquired with.
  Fixture shape (se_michigan): 20 contracts, collective objective 7.82 → 91.18. 2 gate tests
  (`test_suite_optimize.py`); suite 77 → 79.
- **O3.3 — per-LoB contract recommendation + LOB tag lifecycle shipped (2026-12-17,
  `202c638`, `d3d040d`).** The suite optimizer's move set is per (entity, LoB): a fresh pair
  contracts at `contract` cost; adding a LoB to an already-contracted entity is the cheaper
  `extend` amendment. The plan shows Action + LoB per move. An entity with no tags gets one
  "any" move, eligible only for networks without a target LoB. Un-contracting (`remove_roster`)
  now clears `entities.lobs`, so an uncontracted entity never carries stale tags (18 stray tags
  cleared in `data/roster_real.db`). The LoB eligibility gate was then dropped — the LoB is a
  contract decision, not an eligibility filter. Web wiring: `POST /api/optimize_suite` runs on a
  worker thread with live progress (`GET /api/optimize_suite_progress`), continuation from a
  finished plan (`continue_from`), and re-attach on page load (`GET /api/optimize_suite_latest`);
  `POST /api/apply_suite_plan` is the sole suite writer (one transaction: contract the plan's
  moves, then diff each network's membership; rescore after commit). Gate: +1 per-LoB test (a
  commercial-only network never contracts medicare); suite 82.
- **Collective objective normalized to the 0–100 scale (2026-12-20, `e30d0b1`).** The owner
  asked for the suite objective to "sum to 100": the collective is now the weight-normalized
  average, (Σ suite_weight × score) / Σ suite_weight − costs, on the same scale as a single
  network's weighted score. Costs subtract on that same scale, so the cost knob keeps its
  meaning. The move ranking inside a run is unchanged (Σw is constant during a run, so the
  normalization is a monotone rescale). Gates: `test_collective_objective_is_a_weighted_average`
  plus the `collective_objective` unit gates in `test_suite_objective.py`, incl. the zero-weight
  guard. Suite 82 → 90.

## 8. Steepest-ascent default + the Search Strategy docs tab (2026-12-21)

The same day the tab gained a "Suite loop — outer and inner" section: the nested contract /
membership loops, what commit does and does not mean (exact deltas, current-membership baseline,
contracted-set-only writes), a three-round toy walkthrough, and the inner loop's quality lever.
The walkthrough's toy figure was integrated light-themed into the same section the same day.

- **`search_mode` default flipped to `steepest`** (`config.py`). The shipped algorithm is now
  unambiguously steepest-ascent local search in every phase. Phase 1 selected identically under
  both modes (the candidate list arrives delta-sorted), so the flip only changes Phase 2 (swaps,
  off by default in the app): steepest scans every (insider, outsider) pair and commits the best
  improvement instead of the first improving pair. `first_improvement` remains an optional variant.
- **Candidate ties now break by entity name** (`search.py — _candidates()` sorts by
  (−delta, name)). Set-iteration order is hash-randomized per process, so tied picks used to be
  able to flip across restarts; plans are now a pure function of the database state.
- **Suite optimizer relabelled** (`suite_optimizer.py`): its roster-first loop evaluates every
  candidate contract and commits the largest net gain — steepest ascent over the contract layer.
- **New Documentation tab: Search Strategy** — `docs/learning/search_strategy.html` served at
  `/assets/search-strategy`, deep-linked `/#docs/search`: the loop, the selection rule per layer,
  the local-optimum trap, and the greedy-vs-non-greedy comparison. Two gate tests added
  (suite 90 → 92). AGENTS.md / README / PLAN §5 conformed to the steepest-ascent label.
## 9. Durable proposals (2026-12-23)

Un-applied optimization plans were ephemeral: the suite plan lived only in the
in-memory `_suite_runs` registry (page reload re-attached, a server restart
lost it, and a continuation died with the registry), and the per-network plan
lived only in a JS variable (refresh lost it). Owner chose durable storage.

- **`proposals` table (schema v11)**: `kind` (suite|network), `network_id`,
  `run_id`, JSON `payload`, `inputs_hash`, `params`, `status`
  (proposed|applied|superseded), `parent_id`. `_optimize_network` and the
  suite worker (and the synchronous `_optimize_suite`) record each finished
  proposal; newest 4 un-applied per kind/network kept, older ones superseded.
- **Fingerprint**: `_proposal_inputs_hash` over DB-file identity
  (`_db_fingerprint`), contracted roster (entity + LOBs), network
  definition(s) (`scope_hash` + LOBs/weight/objective), and search params.
  Recomputed on re-attach and on apply; a mismatch marks the plan stale,
  disables Apply in the UI, and apply-by-`proposal_id` refuses it. Apply
  uses the stored payload, never the caller's copy; the row is marked
  applied in the same transaction as the membership write.
- **Re-attach**: `_suite_latest(db_path)` falls back to the table when the
  registry is empty (fresh process); new `GET /api/optimize_network_latest`.
  Continuation resolves its parent from the table by `run_id` first, so it
  survives a restart.
- Gates: `tests/test_proposals_durable.py` (8). Suite 92 → 100. Verified
  live on `:8797` (schema migrated to v11 on restart) and by a fresh-process
  re-attach on a DB copy.

## 10. D1 dropped (2026-12-23)

County↔coords sanity check in the builder: **not necessary** (owner decision,
demo data). The mismatch is data-layer only (NPD role-location coords vs
ZIP-majority county, mixed at assembly) with no engine impact; a handful of
phantom providers in county-filtered views is acceptable for a demo. Revisit
only if the data stops being a demo.

## 11. Lazy greedy shipped, swap ranking dropped (2026-12-23)

Phase 1 now uses lazy greedy (steepest + metric-free only): a heap of stale
marginal gains as upper bounds (diminishing returns), re-evaluating only
contenders whose bound could still win. Picks identical to exhaustive
steepest ascent (epsilon-guarded against ~1-ulp delta wiggle);
`tests/test_search_lazy.py` (18 gates, seed-42 evals 1344 -> 193).
- Swap ranking (`gain(out) - loss(in)`, top-K exact) was dropped by owner
decision: Phase 2 is rare/off by default, so it stays exhaustive and
dormant. O1 remainder is closed; O4 gates remain.

## 12. Bug sweep (2026-12-25, `84ecece`)

- **(state, county) pairing preserved end to end.** Pair-preserving scopes in
  `_scope_where` / `_acquire_network_engine`, state-aware `_entity_service`,
  and `state:county` storage for multi-state networks (bare county only when
  single-state). Fixes phantom cross-product member/cell loads — a geography
  is a set of (state, county) pairs, not county names (§1, 2026-12-02 lesson).
- **Phase 2 swaps fixed.** Swaps now consider all outside entities (was
  filtered to addition-improving only, making swaps dead after Phase 1
  convergence), with name-order tie-breaking; `_remove_entity` respects the
  eligible gate.
- **Engine restore hardened.** `_optimize_network` restores from the engine's
  current roster on exception; `RosterOptimizer` pre-sync clears a reused
  engine first. `NativeEngine.load` validates entity/cell counts; `close()`
  frees the handle exactly once; specialty index lowercased.
- Supporting fixes: `network_geography` falls back to singular `state` when
  `states='[]'`; `main` migrates before deriving scope; CLI port/db
  validation; suite-apply roster gate + LoB tagging; universe/rescore id
  guards. 7 regression gates in `tests/test_bug_sweep.py`; suite → 125.

## 13. O4 follow-ons + 2026-12-27 visual audit (`402f23a`)

- **O4 follow-ons (prior work, landed with the audit):** independent
  `extend_cost` knob (default 0.5 × contract, clamped to `[0, contract]`) +
  `tools/calibrate_costs.py` grid sweep; schema indexes
  `idx_entities_lower_name`, `idx_providers_entity_cover`; O4 / chord-test
  diagram assets. The measured bench baselines themselves remain open (O4).
- **Visual audit fixes:** hashchange routing (deep links work on
  back/forward and hand-edited hashes; docs tabs keep `#docs/<tab>` in the
  URL); Data Layer tab reads live row counts from new `/api/table_counts`
  (all 14 tables incl. `proposals`; schema version from `build_info`);
  suite staleness recomputed on the live-registry path too, with a
  regression test; Hardware Stack refreshed; plan display names strip
  `(organization-NPI)` suffixes; docs panels light on light paper; sticky
  mobile action column; empty-state guidance; universe rollup explains the
  261,965/264,731 gap. Suite → 133.

## 14. Learning pages inline + Demo Agenda (2026-12-27–29)

- **Learning pages render inline, not as iframes** (`4cdcf15`): Search
  Strategy, Engine Tour and Parallel Sections mount in `#doc-body` like the
  other Documentation tabs — the server extracts each `docs/learning/*.html`
  page's `<style>`, body and `<script>`s via `/api/learn_fragment` (CSS
  scoped under `.learn-<slug>`, light-palette theme vars pinned) and the
  client injects the fragment and executes its scripts in an IIFE;
  `DOMContentLoaded` init is captured and fired by hand; timers/rAF created
  while mounted are tagged and cleared on tab/view change. The `/assets/*`
  standalone routes still serve the files, which remain the single source
  of truth.
- **Engine Tour toy fix** (`04c92f4`): per-entity bit rows drew solid green
  from the static mask regardless of roster membership, so an empty roster
  looked covered. Non-roster masks now render as hollow outlines
  (candidate), solid only when folded into the union.
- **Demo Agenda tab** (`0883950`): serves
  `docs/presentation_agenda_2027-01-06.md` at `/assets/demo-agenda` and
  renders it client-side in the light-paper palette (headings, tables,
  blockquotes, inline code/em/strong). Doc hover fix (`96d724a`): docs
  tables now hover light teal (`#eef6f4`) instead of the dark-canvas navy.
  Suite → 140 (2026-12-30, verified).
