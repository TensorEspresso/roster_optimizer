# Roster Optimizer — The Plan (single source)

**Updated:** 2026-12-30 — doc refresh: bug sweep shipped 2026-12-25 ((state, county) pairing
end to end, Phase 2 swaps, engine restore), O4 follow-ons + 2026-12-27 visual audit
(`extend_cost` knob, `tools/calibrate_costs.py`, schema indexes, live `/api/table_counts`),
learning pages render inline since 2026-12-27, Demo Agenda tab 2026-12-29. Prior: 2026-12-22 —
**O3 shipped** (O3.1 cost model + collective objective, O3.2 greedy
roster-first suite optimizer, O3.3 per-LoB contract recommendation + LOB tag lifecycle — §5.2;
collective objective normalized to the 0–100 scale 2026-12-20; `search_mode` default flipped to
`steepest` 2026-12-21). Prior: 2026-12-17 — O3 design settled (owner discussion: cost model, greedy
roster-first search, entity identity, size penalty, S7b deferral — §5.2). Prior: 2026-12-16 —
O1.1/O1.2 search mechanics shipped (`a8b182c`) and **O2 network-scoped
search shipped** (per-network membership optimizer on the per-network engine model; S7b stays
deferred behind its triggers). Prior: 2026-12-10 product-model clarification (§1.2) — the contract
unit is **(entity, LoB)** and network membership is **chosen, not derived**.
**Status:** Data layer DONE on real national data · five sections built · **Scoring Engine** S1–S9
DONE (S7b deferred; C++ bench binary open) · **Optimization Engine** O1.1/O1.2 + O2 shipped
2026-12-16, **O3 shipped 2026-12-17–20**; lazy greedy shipped 2026-12-23 (swap ranking
dropped — Phase 2 rare); O4 measured gates = the remaining build work · GPU track = separate
pillar. Suite: 140 tests (2026-12-30, verified).

This document is the ONLY plan. It supersedes every earlier edition (the merged narrative and the
full chronological log live in `docs/HISTORY.md`; pre-consolidation editions are in git).

Companion documents (records, not plans):
- `docs/HISTORY.md` — the decision log, S1–S9 status narratives, the drafted rename map, the
  pre-rework cost model.
- `docs/ASSESSMENT_npd_qhp_data_layer.md` — measured NPD/QHP facts (2026-11-30; evidence).
- `docs/AUDIT.md` (2026-05-27), `docs/network_report.md` (2026-06-01) — historical records.
- `docs/UX_PLAN.md` — the shipped 2026-12-02 UI redesign (done; kept as a record).
- GPU R&D track (separate pillar): `gpu/PROJECT_PLAN.md`, rules in `gpu/AGENTS.md`.

---

## 1. The mental model (LOCKED 2026-12-01)

```
App: Roster Optimizer
├── Sections   Roster · Networks · Optimization · Healthcare Universe · Documentation
├── Data layer SQLite: CMS NPD (entities, providers) · QHP (members) ·
│              derived threshold cells · app state (roster, runs, networks)
├── Scoring Engine     Adequacy Score · Access Score → Weighted Score
└── Optimization Engine  steepest-ascent local search; evaluates through the Scoring Engine
```

Everything in this document hangs off that shape: §2 sections, §3 data layer, §4 Scoring Engine,
§5 Optimization Engine.

### 1.1 Two registers — public vs engine-internal
The four boxes above are how we speak in the UI, prose and planning. The Scoring Engine has an
internal register (§4.2: **geometry / adequacy / access / objective**) that stays inside the code.
Use the public names outward; use the internal ones in `engine/` and `src/roster_optimizer/`.
The C ABI keeps historical field names (`engine_score` = adequacy, `engine_score_distance` =
access, `engine_set_objective(…, distance_weight)` = the public access weight) — the drafted code
rename was not executed; see `docs/HISTORY.md` §3.

### 1.2 The product model (locked 2026-11-29; membership + per-LoB clarified 2026-12-10)
- **Roster:** payer-level master set of **contracted (entity, LoB) pairs**. The contract unit is
  (entity, LoB), not the entity: an entity holds a *set* of LoBs (`entities.lobs`, JSON) and each
  can be added or removed on its own — dropping one LoB keeps the rest. Shared across all networks
  of a payer. A provider serves patients regardless of network; the LoB contract is the gate.
- **Networks:** arrangements of contracted pieces — geography × specialties × thresholds ×
  objective × target LOB(s). A network defines what "good" looks like for a (service class ×
  region × LOB); payers build several to diversify offerings.
- **Network membership is CHOSEN, not derived.** The optimizer decides which eligible entities
  (contracted for the network's target LoB and able to reach its members) serve each network. The
  choice is set by the network's objective: payers want narrow networks some of the time and broad
  ones others. (Adequacy/access alone are monotonic in roster size, so "narrow" only becomes
  optimal with a membership cost, a cap, or a scope difference — an open O3 item.)
- **Optimizer:** collective optimization over **two decision layers** — **roster moves** (add a new
  (entity, LoB) contract; **extend** = amend an existing entity into a new LoB, cheaper than a fresh
  contract; remove a contract) and **membership moves** (assign / unassign an eligible entity ↔ a
  network). Success = weight-normalized average (Σ suite_weight × score / Σ suite_weight) − roster costs. Per-network scores are
  the evidence; the optimized quantity is the collective objective.
- **Healthcare Universe:** every entity the payer could contract under the current scope;
  Add-to-roster contracts it (tags `commercial` in this demo). LOBs are contract-level, not
  universe-level.
- **Scale (locked 2026-11-28; sources 2026-11-30):** target is national (~3,100 counties,
  ~1–2M members, millions of providers). The **data layer is national; the engine is
  geography-scoped** — "running it all at once" is NOT required. Score = unweighted mean of
  per-cell coverage percentages (accepted trade-off, not a national access metric). Thresholds
  live in the SQLite `cells` table only. The live selection is the **roster**, everywhere.

---

## 2. Sections

Top bar, five sections. All built; the Optimization view is network-scoped (O2 shipped
2026-12-16). The Roster stays the payer-level master by product model (§1.2).

| Section | What it does today (verified 2026-12-09) | What it waits on |
|---|---|---|
| **Roster** | Payer-level master read from the `roster` table: roll-up cards + entity table with LOB badges, inline LOB pill editor (`POST /api/set_lobs`), "X of Y" provider counts (here · total everywhere), Add/Remove round-trips verified against the payer table. Cost terms behind "extend" shipped with O3.1/O3.3. | nothing pending |
| **Networks** | Network definition: state→county cascade + specialty chips + radius rule (one global radius / editable radii per county type — urban / suburban / rural) + per-network objective weights; saved membership, the stored score with staleness flags, per-entity service rows. The networks table is the app's only scope source. | S7b only for overlapping suites (deferred); U2 rides the O work |
| **Optimization** | **Live** (O2 shipped 2026-12-16; O3 shipped 2026-12-17–20; lazy greedy shipped 2026-12-23): the per-network membership optimizer (pick a network, run the scoped search over (roster ∩ target LoB ∩ reach), see the ordered move plan, then Apply to write membership + rescore) and the suite optimizer (run the collective objective over the whole suite, worker thread with live progress, continuation and re-attach; Apply contracts the plan and sets each network's membership). Running a plan is a read-only proposal until you Apply (`POST /api/optimize_network`, `POST /api/apply_network_plan`; `POST /api/optimize_suite`, `POST /api/apply_suite_plan`). The old shared-roster UI at `dab823e` stays tabled; O2 uses new `optnet-*` ids. | O4 (gates) |
| **Healthcare Universe** | The whole national universe, **un-scoped**: name/state/specialty/county filters with state→county cascade, roll-up, Add/Remove per row, `out_of_scope` marking; no LOBs by design. Sub-second national search (SQLite-direct). | nothing pending |
| **Documentation** | In-app sub-tabs — **Scoring Engine** (the provider/member journeys, the measured pair-test and byte budget, toy-example panels as native inline SVG), **Hardware Stack** (topology, three machines, measured timings, as-of stamp), **Data Layer** (source pins → builder → the fourteen-table schema, live row counts from `/api/table_counts`), **Search Strategy** (steepest-ascent local search, shipped 2026-12-21), **Demo Agenda** (the 2027-01-06 presentation agenda rendered in-app, shipped 2026-12-29; the three learning pages render inline via `/api/learn_fragment` since 2026-12-27). Deep links `/#docs` and `/#docs/scoring`; `/docs` 302s there. | build-out paused by owner 2026-12-01; Dec 27–29 docs work (inline learning pages, Demo Agenda) landed — broader build-out still due |

**Product rules (locked; verified in-app):**

| Rule | Semantics |
|---|---|
| Universe un-scoped (owner decision) | Search/filter ALL entities from any scope; engine/scoring stays geography-scoped. Rows outside the scope carry `out_of_scope` + no Δ. |
| State filter + county cascade | State select narrows the county typeahead via server-provided `counties_by_state`. With filters active, counts / sort order / county lists are computed **over the matching providers**, not the entity's national footprint. |
| Roster provider counts | "X of Y" = providers here (current scope) · total everywhere. |
| Add / Remove | `POST /api/add_roster` contracts (tags `commercial` when unset); `POST /api/remove_roster` un-contracts. Buttons on both the Roster table and Universe rows. |
| Server-side tables | Every table in Roster and Universe is server-side paginated + searched (name / specialty / county) with roll-ups from SQL aggregates — these tables hold hundreds of thousands to millions of rows; no full-pool Python renders. |
| Vocabulary | *members* = people, never entities. User-facing provider counts are **providers within scope** (geography AND specialty), never "rows". Counts in table cells are bare numbers; full lists live in hover tooltips. |

**Entity identity (settled 2026-12-17 discussion):** contract a **single org-NPI record**; do
**not** merge by name. NPD carries ~700 same-named "ABILITY NETWORK" org records (site-level org
NPIs), and names are fuzzy — same-named records are distinct registrations, so a name merge would
conflate them. If a family of related sites should count as one, that is an explicit, manual
grouping, not an automatic match. This defines entity identity for O3.

---

## 3. Data layer

`data/roster_real.db` — 285 MB, built in 15 min, SHA256-pinned sources, fingerprint →
`build_info`. `schema.py` `SCHEMA_VERSION = 11` (additive migrations; `pragma user_version` is
0 — the version lives in `build_info`). Fourteen tables: `entities`, `providers`, `members`,
`cells`, `counties`, `weights`, `roster`, `runs`, `build_info`, `networks`, `network_entities`,
`network_scores`, `network_entity_service`, `proposals`.

### 3.1 Sources and measured counts (2026-11-30/12-01)
- **Universe:** CMS NPD bulk NDJSON, `https://directory.cms.gov/downloads/NN-Resource.ndjson.zst`:
  06-Practitioner **7,538,602** (all active), 07-PractitionerRole **11,192,937** (THE join
  table: 79.5% of roles carry `location[]` → exact site coords, 86.8% carry `organization` →
  entity grouping; only 46.4% of practitioners appear in any role), 02-Location **2,569,108**
  (has `position.lat/lon`), 01-Organization **2,074,486** (legal names). 04/05/08/09 are EMPTY
  stubs — the payer-network half is unpublished; LOBs remain our construct.
- **Membership:** CMS QHP Population Sample PY2025 — **2,166,060** points, 3,141 counties,
  51 states (source page: qhpcertification.cms.gov Network Adequacy). Doubles as the
  ZIP→centroid + ZIP→majority-county crosswalk for providers.
- **Thresholds:** healthcare-desert `requirements` (CMS/state-benchmarked radius by county-tier ×
  NUCC specialty) × QHP `countyclass` per county → `cells` for every county. Radii in the DB run
  **10–60 mi**, 10 distinct values; per specialty (MI): cardiology 15–45, family med 10–30,
  internal med 10–30, neurology 25–60, OB/GYN 15–40, orthopedics 15–45, peds 12–35, psychiatry 25–60.
- **Data-layer decisions (owner, 2026-11-30):** entity tail **org+solo**; specialty set
  **8 benchmarked** (family med, internal med, peds, OB/GYN, cardiology, orthopedics, neurology,
  psychiatry); ZIP-centroid fallback **yes** with `location_confidence` flag; the real-data roster
  starts **empty** (contract via the Universe Add button).

### 3.2 Row counts by scope (measured 2026-12-01; national entities re-verified 2026-12-09)

| Scope | entities | providers | members | cells |
|---|---|---|---|---|
| SE-Michigan (wayne, oakland, macomb) | 4,891 | 11,344 | 18,282 | 24 |
| Michigan | 10,451 | 26,049 | 53,839 | 664 |
| National | 264,731 | 837,621 | 2,166,060 | 25,136 |

Avg providers per entity **3.197**. MI member counties (top): wayne 8,762 · oakland 5,027 ·
macomb 4,493 · kent 3,742 · genesee 2,192 · ottawa 1,632 · washtenaw 1,469. MI provider counties:
wayne 4,813 · oakland 4,736 · kent 2,806 · washtenaw 2,641 · macomb 1,795. MI providers by
specialty: internal med 8,634 · family med 6,210 · peds 3,504 · OB/GYN 2,084 · psychiatry 1,968 ·
cardiology 1,497 · orthopedics 1,225 · neurology 927.
**Invariant:** `cells` and `members` cover the same **3,142** `(state,county)` pairs — every cell
has ≥1 member. The scoring engine asserts this rather than relying on it.

### 3.3 Builder — `tools/build_real_database.py`
Streaming NPD+QHP ingest → `data/roster_real.db` (`--db`, `--sources data/sources`, `--qhp-db`,
`--limit`, `--keep-staging`). Never pandas over the big files.

```
fetch 01/02/06/07 + QHP csv → data/sources/ (sha256 pin; fingerprint → build_info)
QHP csv     → members (2,166,060) + staging_zip5 (centroid, majority county, countyclass)
07 roles    → staging_role (practitioner, org, loc_ids)              [streamed zstd/JSON]
02 location → staging_location (lat, lon, state, zip5)               [streamed]
06 pract.   → staging_practitioner (NUCC-filtered quals; drop hhs-in-exclusion)  [streamed]
assembly (SQL joins) →
   coords  = first role location with position  → 'site' (~40%)
             else zip5 centroid                 → 'zip_centroid' (~60%)
   county  = zip5 majority county (works for both)
   specialty = primary NUCC code mapped to the 8 (filter ^[0-9]{6}[A-Z0-9]{4}X$;
               mirror families from npi-web-pilot/mirror_families.json)
   entity  = org NPI (name via 01-Organization) else solo
cells     → every member county × 8 specialties: countyclass tier × requirements radius
weights   → effectiveness 0 · efficiency 0 · proximity 0.3 · coverage remainder
```
Specialty mapping corrected to real NUCC semantics (ASSESSMENT §4 — the desert project's NUCC
column was wrong).

**Design budget (national, full entity tail):** build **target < 45 min**, DB ~2–2.5 GB
(providers ~7.53M · entities ~7.5M org+solo · members 2.17M · cells ~30–35K). The shipped v1 DB is
the 8-specialty subset at 242 MB / 15 min (§3.2), so the budget is for the tail expansion, not a
regression target.

### 3.4 Gates (Phase 1, all met)
providers = 7,538,602 − 7,715 exclusions (±1%); members exact (2,166,060 · 3,141 counties ·
51 states); 100% providers placed with valid coords (site/centroid split reported); county
coverage ≈100% (orphan ZIPs counted); cells complete per member county × 8 specialties; roster
add/remove round-trip green.

### 3.5 Data-layer work
- **D1 — NOT NECESSARY (owner decision 2026-12-23).** County↔coords sanity check in the builder. Skipped:
  demo data, data-quality only, no engine impact — the engine trusts whatever lat/lon and county it is
  handed; a handful of phantom providers in county-filtered views is acceptable for a demo. (For the
  record: two SE-MI providers disagree with their own coordinates — id 475356 tagged `oakland` at
  40.42/−111.89 (Utah) and id 389025 tagged `wayne` at 18.21/−67.15 (Puerto Rico) — both
  `location_confidence='site'`, so coords came from a real NPD role location while county came from
  ZIP-majority. A naive national bbox filter (`lat<24 or lon<-160 or lat>72`) counts 4,145 and is NOT
  a real check; the true national count was never measured. Revisit only if the data stops being a demo.)
- **D2 — DONE 2026-12-08.** One authoritative column per network field: counties bare lowercase +
  `states` authoritative (v9 migration); radius canonical per mode — `global` keeps `radius_mi`
  with `radii='{}'`, `county_type` keeps `radii` with `radius_mi` NULL; `network_scope_spec` /
  `scope_hash` read the canonical form. Unblocked S2 and S6. (Full note: `docs/HISTORY.md` §2.)
- **D3 — ops, as due.** Quarterly NPD re-fetch (last updated 2026-11-03) + PY2026 QHP when
  published; the fingerprint invalidates the engine cache. Org alias dedup (provider-groups Stage
  2–3 techniques); revisit LOB truth if CMS publishes the payer-network half (04/05/08/09).
- **D4 — optional.** Multi-specialty provider rows (one row per NPI in v1);
  effectiveness/efficiency stay 0 until a claims source exists.

---

## 4. Scoring Engine — DONE (S1–S9, 2026-12-08)

*The engine that scores a network: Adequacy Score, Access Score → Weighted Score.*

### 4.1 The three scores (public definitions)
- **Adequacy Score** — mean of per-cell coverage percentages.
  `adequacy = 100 × (1/|cells|) · Σ_c covered_c / members_c`, where a member of cell
  (county, specialty) is covered if some in-roster provider of that specialty is within
  `cells.radius_mi`. Unweighted by member count (Alger's 332 members weigh what Wayne's 8,762 do).
- **Access Score** — mean over cells of the cell access. Each cell (county, specialty) with
  radius r grades every member as `100 × max(0, 1 − d/r)`, where d = the member's **minimum**
  distance to a roster provider of that specialty (capped at r). Access only improves inside
  the adequacy radius; the radius is the normalization bound — no singleton-roster normalization.
  Cross-network comparison runs only through `suite_weight`.
- **Weighted Score** — `w₁·adequacy + w₂·access` (both stored networks: 0.7 / 0.3), plus any
  column-metric terms a network carries. This is the number the Optimization Engine ascends; the
  component scores alone are not an objective. UI labels: **Adequacy**, **Access**, **Weighted**.
  **Adequacy takes the remainder**: `w_adequacy = 1.0 − access − Σ(column weights)`. Per network
  the objective lives in `networks.weights` (column-metric keys + `access`; read-both with the
  legacy `distance` key); the `weights` table stores the build-time default. The engine ABI takes
  the column weights + `distance_weight` (the public access weight) via `engine_set_objective` and
  computes adequacy as the remainder — engine.h's comment "access (remainder) + distance
  (distance_weight)" uses the internal names.

### 4.2 Engine-internal register (LOCKED 2026-12-01)
Resolves an existing collision: the UI and `networks.weights` called coverage *adequacy* while
engine/Python called the same thing *access*. The public names govern the UI, prose and the stored
weights key; the code keeps the historical names (§1.1; the drafted rename map is in
`docs/HISTORY.md` §3).

**One native library, four responsibilities, one optimizer above it.** The sub-names are sections,
not separate engines — "engine" is already overloaded three ways in this repo (`libengine`, the
`NativeEngine` wrapper class, and the GPU track's prose).

```
libengine
├── geometry      metric + member buckets + provider reach enumeration. No roster state, no
│                 materialized member×provider matrix.
└── scoring       turns a roster projection into numbers
    ├── adequacy    pass/fail radius test          → adequacy_score
    ├── access      graded nearest-provider dist   → access_score
    └── objective   weights + normalization + metric/cost terms → weighted_score

optimizer (search.py) — searches, does not evaluate. Not part of scoring.
```

| Canonical name | Means | Symbol / key | Bound it uses |
|---|---|---|---|
| **geometry** | the metric and the spatial index | `dist(p,m)`, chord² test | — |
| **adequacy** | binary coverage of a cell's members | `adequacy_score` | **adequacy_reach** (derived) |
| **access** | graded proximity of nearest provider | `access_score`, `access_score_norm` | **access_clamp** (chosen) |
| **objective** | the combination function | `weighted_score`, `networks.weights` | suite_weight |
| **optimizer** | add/drop/swap search | `RosterOptimizer` | time_budget, patience |

Status of each piece (all shipped 2026-12-08 unless noted; measurements in `docs/HISTORY.md` §2):

- **geometry** — SHIPPED (S2). Haversine R = 3958.8 mi at build; the pass/fail test is a
  squared-chord dot product on build-time unit vectors (no trig per pair), with a `kChordBand`
  (1e-12 slack) boundary fallback to haversine so every mask bit is bit-identical to the old gate.
  Owns member buckets and provider→bucket reach enumeration. Distances are materialized only
  inside **access**, as its own cache.
- **adequacy_reach** = `radius_mi(c) + ρ` (ρ = member extent of the bucket) — a *derived* discard
  radius, exact by the triangle inequality. SHIPPED (S2): resolved lazily from unit vectors (no
  stored provider×county matrix, ~16 GB at national scale). Measured 2026-12-01: MI county ρ
  median **20.3 mi** (13.9–48.3); a provider's reachable counties average **10.0 of 83** — an
  entity×cells saving of 8.3×, which is **not** a work saving (measured pair-test ratios
  1.43× / 4.70× / 97.7× — `docs/HISTORY.md` §4).
- **access_clamp** = D, *chosen* per network, default `k × max(radius_mi)`, k ≥ 1 — never clamp a
  distance that still counts as adequate. SHIPPED (S4) as the persistent clamped uint16 distance
  cache (hundredths of a mile, clamped at each county's largest cell radius); the scanned
  P×M `max_distance` (1.40B pairs at MI = 71% of that build) is deleted. **The no-access sentinel
  sub-item was NOT implemented** — nothing in engine.cpp distinguishes "no provider of this
  specialty exists" from "absurdly far"; revisit only if O3 needs that distinction, otherwise drop it.
- **Two radii, two names (owner decision 2026-12-01 — "dataset radius" is banned as a term).**
  `cells.radius_mi` = **build radius**: one value per (county, specialty) written by the data-layer
  build from the urban/rural radius table. `networks.radius_mi` with `radius_mode='global'` =
  **network radius**: the network-level override, and the value scoring actually uses. In UI and
  prose: *build radius* / *network radius*, never "the dataset radius". (The drafted `'dataset'` →
  `'build'` mode-value rename is moot — no database ever stored `'dataset'`; current modes are
  `global` and `county_type`.)
- **Scoping rule:** *cells and members are scoped by geography; providers are scoped by reach.*
  SHIPPED (S5), unconditional: the engine holds a build-time reach index ((county, specialty,
  entity) → providers whose metric ball can touch the county) and `load_pool` never strips
  providers geographically. The old county-stripping cost **choice**, measured 2026-12-01: at
  r=15, **56 of the 235 entities that cover Wayne members do so only through providers filed in
  another county** — absent from the pool the optimizer searches; Alger cardiology was the mirror
  case where adequacy itself was the casualty (0 in-county, 14 in reach, only reach enumeration
  can find the 14). Full measurement: `docs/HISTORY.md` §4 / the Scoring Engine doc tab.
- **Deprecated — do not reintroduce:** *distance score* (was access), *access* for coverage (the
  old misuse), *distance engine* as a peer of adequacy/access (geometry sits below scoring, and
  materialized distances are access's cache), *max_distance* (splits into `access_clamp` and a
  distinct `no_access` sentinel — the sentinel was never built, see above), *reach bound / cap D*
  in prose.

### 4.3 Code naming
The C ABI and `SearchResult` keep the historical names: `engine_score` / `engine_score_candidate`
(adequacy), `engine_score_distance` / `_candidate` (access), `engine_score_weighted` /
`_candidate` (objective), `engine_set_objective(metric_weights[], distance_weight)` where
`distance_weight` is the public access weight, and `SearchResult.access_score` / `.distance_score`
legacy fields. The public vocabulary (adequacy / access / objective) governs the UI, prose and the
`networks.weights` key (migrated read-both). The drafted ~90-site rename map is recorded, with
what became of each row, in `docs/HISTORY.md` §3 — do not "finish" it without an owner decision.

### 4.4 Cost model
The 2026-12-01 measured cost model (pair counts and hot-state bytes per scope) and the six-defect
list are historical records — `docs/HISTORY.md` §4. All six engine defects were fixed by S1–S9 on
2026-12-08; the seventh (`search.py`'s quadratic pandas concat per add, `_add_entity`) was fixed
by **O1.1** on 2026-12-16. Current measured performance: `engine/bench/baseline_2026-12-08.txt` — five
real networks; candidate deltas 1.5–4.5 ms end-to-end through the Python bridge (the warm
OR+popcount core is sub-millisecond); add/remove ~0.001–0.010 s; MI statewide build 3.3 s; warm
switch 0.0 s.

### 4.5 What shipped (S1–S9, 2026-12-08)

| Item | Shipped | Gate / evidence |
|---|---|---|
| S1 — measure first | `tools/bench_scoring_engine.py` (per-network phase timings + stored-score verification); baseline `engine/bench/baseline_2026-12-08.txt` | C++ bench binary **open** |
| S2 — locality | county-local lazy masks; squared-chord pass/fail with `kChordBand` fallback; adequacy_reach (r+ρ) prune resolving lazily from unit vectors | coverage 1.00 → 0.28 ms/cand (SE-MI); scores identical; reach-prune gate 0.000000 |
| S3 — incremental adequacy | per-cell union + uint8 refcounts; add/remove folds one entity's masks; candidate = one popcount | `test_s3_union_parity.py` max diff 0.00e+00 |
| S4 — access proper | scoped removal; persistent clamped uint16 distance cache; specialty-keyed `dist_for` | remove_one 24.9 s → 0.006 s (CA); no-access sentinel **not implemented** (§4.2) |
| S5 — providers by reach | build-time reach index; unconditional; `load_pool` never strips geographically | adequacy/access monotonic up on all five networks |
| S6 — disk cache | serialized build state → `engine/cache/<sha1>/engine.bin` + `meta.pkl`; atomic write; stable hashlib key | `test_s6_disk_cache.py`; MI cold 11.0 s → 3.7 s |
| S7a — shared pool pickle | one pool pickle per database + process cache | bundle metas ~80 MB → ~204 KB |
| S7b — per-network views | **DEFERRED** (owner, 2026-12-08) — needs C++ state refactor + memory budget; payoff lands when overlapping suites exist (rides O2/O3). O2 ships on the per-network engine model (decision 2026-12-09, HISTORY §1) | — |
| S8 — gates | warm switch < 1 s, SE-MI build ≤ 15 s, MI statewide ≤ 60 s budgets; reach-pool adequacy ≥ county-scoped | `tests/test_network_scale.py` — green 2026-12-08; see fixture note below |
| S9 — threading | parallel reach-index build over (entity, specialty) items; lock-free merge, per-key order preserved | MI build 3.84 → 3.31 s; determinism stress gates |

**S8 fixture note:** `tests/test_network_scale.py` is a manual script (`main()`; **not collected by
pytest** — the 50-test suite does not include it). Its network ids (27 two-counties, 28 = 736 cells
Indiana statewide) belong to the 2026-12-08 database; the current database holds different saved
networks (32/33), so re-point the ids before re-running. Fixtures come and go with the database —
don't delete saved networks without an owner decision.

**Parity gates retired 2026-12-08 (`d09df97`, owner decision: keep it simple).** The pure-numpy
reference (`scoring.py`) and the tests that compared the native engine to it are deleted; the
native engine is the only scoring implementation. What guards it now: the S3 union gate, the S6
disk-cache gates, the S8 scale/monotonicity budgets, and the roster / LOB / terminology / markup
gates — 100 tests (`pytest tests/`, 2026-12-23). Historical parity numbers live in `docs/HISTORY.md`.

*Scope note:* **scope comes from networks** — the networks table is the only scope source (the
geography picker was dropped 2026-12-02; an ad-hoc geography is a saved network). The `networks`
row (states, counties, specialties, lobs, weights, radius rule, suite_weight) already *is* a scope
spec. "National" stops being one giant scope and becomes many networks — which is what makes the
national scope reachable at all.

---

## 5. Optimization Engine — the remaining work (O1 remainder, O4)

*The engine that does the optimization: steepest-ascent local search, evaluated through the Scoring Engine.*

### 5.1 How it works today (verified 2026-12-09)
- **One search space, not two.** The Universe in scope is the search space; the **Roster is the
  incumbent point inside it** — `roster.entity_id REFERENCES entities(id)`, so the roster is a
  subset of the Universe by schema, not a separate pool.
- **Moves:** **add** from `outside_entities = universe − roster` (`search.py`), **drop** from
  the incumbent, **swap** = one of each. `aside` entities are in the Universe but excluded from
  the move set (engine `set_aside`; the web app stopped exposing set-asides when Optimization was
  tabled).
- **Ascent only** — no descent; there is nothing to minimize until cost terms exist (O3).
- **Shipped default is `steepest`** — steepest-ascent local search (`config.py`, changed
  2026-12-21): each phase evaluates the whole neighborhood and commits the best move; ties
  break by entity name. `first_improvement` remains an optional variant. `max_rounds 100`,
  `patience 5`, `time_budget None`, `distance_weight 0.0` (bounded `[0,1)`).
- **Swaps exist but are off by default** (`enable_swaps=False`, `swap_only=False`). The old blocker
  — `engine_remove` triggering a full recompute — is gone (S3/S4 made remove ~0.006 s), but swap
  *ranking* economics are O1's work.
- **No fallback path:** `RosterOptimizer(pool, members, thresholds, initial_roster, config=None,
  native=None)` requires a `NativeEngine` — it raises without one; the numpy path was retired
  2026-12-08. `optimize()` returns a `SearchResult` (roster, score, access_score, distance_score,
  phases, elapsed, entities_added, entities_swapped, roster_entities, additions, swaps).
- **LOB visible at the suite layer (O3, shipped 2026-12-17):** the per-network search
  (`search.py`, `fast_engine.py`, the C ABI) stays LOB-blind — `eligible_entities` gates on the
  caller-supplied set. The suite layer owns the per-LoB move set instead: `suite_optimizer.py`
  considers each uncontracted (entity, LoB) pair, prices a fresh pair at `CostModel.contract`
  and an extension of an already-contracted entity at the cheaper `CostModel.extend`, and
  counts a pair only for the networks its LoB makes the entity eligible for. No S7b was needed:
  the per-network engine model carries the suite search. As of 2026-12-30 (verified live):
  2 contracted rows, 2 saved networks (37 Michigan Commercial, 38 Michigan Medicare), 0 network
  memberships, 0 stored scores; an earlier 2026-12-17 note recorded 8 contracted entities,
  since cleared.

### 5.2 The work
- **O1 — search mechanics.** **O1.1 + O1.2 shipped 2026-12-16** (`a8b182c`): O1.1 roster
  bookkeeping — the entity-name set is the source of truth, the provider-row DataFrame is
  materialized from the pool on demand, the quadratic per-add concat is gone, matching is
  case-insensitive; O1.2 upper-bound prefilter — additive ABI `engine_touchable_entities` exports
  the reach-index contributor set and `_candidates` skips non-contributors, guarded to metric-free
  objectives where the skip is exact (IN statewide 261,965 → 20,051 candidates; exactness gate
  max |delta| 0.000e+00). **Lazy greedy DONE 2026-12-23** (`search.py` `_lazy_init` /
  `_lazy_best`, `OptimizerConfig.lazy_greedy`, default on): Phase 1 keeps a heap of stale
  marginal gains as upper bounds (diminishing returns, metric-free + steepest only) and
  re-evaluates only contenders whose bound could still win; picks identical to exhaustive
  (epsilon-guarded, `tests/test_search_lazy.py`, 18 gates; seed-42 evals 1344 → 193).
  **Swap ranking DROPPED (owner, 2026-12-23):** Phase 2 is rare/off by default, so the
  `gain(out) − loss(in)` top-K ranking was not built; Phase 2 stays exhaustive and dormant.
- **O2 — network-scoped search. SHIPPED 2026-12-16.** The per-network membership optimizer: the
  candidate set is (payer roster ∩ network target LoB ∩ reach) — subset selection, since membership
  is chosen, not derived; an ad-hoc geography is just a saved network. Ships on the current
  per-network engine model (owner decision 2026-12-09, HISTORY §1) — S7b stays deferred behind its
  three triggers, and networks 32/33 do not overlap. Mechanism: `RosterOptimizer` gained an
  `eligible_entities` gate; `_score_network`'s engine acquisition was extracted to
  `_acquire_network_engine` (shared warm cache); `_optimize_network` runs the scoped search and
  returns a **proposal** (restores the saved membership before returning — writes nothing),
  `_apply_network_plan` is the sole writer (membership edits + rescore, keeping the roster-master
  gate). The Optimization view returns under new `optnet-*` ids — the old shared-roster UI at
  `dab823e` stays tabled. Real-data proof (read-only): net 33 TX 3→5 members (9.78→9.83), net 32 IN
  5→6 (17.95→18.35), proposal invariant held on both. 5 gate tests (`test_network_optimize.py`);
  suite 65 → 70.
- **O3 — the collective objective. SHIPPED 2026-12-17–20 (O3.1 `ff0200e`, O3.2 `dde8823`,
  O3.3 `202c638`/`d3d040d`; normalization `e30d0b1`).** Optimize the **whole suite** at once:
  `(Σ_networks suite_weight × score) / Σ suite_weight − costs` (the weight-normalized average,
  on the 0–100 scale). Search space = the **universe cut by reach** — entities whose providers
  reach the networks' members (the O1.2 touchable prefilter makes the cut), not the contracted
  roster alone. Two decision layers: roster moves (**add** a new (entity, LoB) contract /
  **extend** an already-contracted entity into a new LoB / **remove** a contract) and
  **membership moves** (assign / unassign an eligible entity ↔ a network).
  - **O3.1 — cost model + collective objective (`suite.py`).** Contracting has a cost; extending
    has a cost **lower than a fresh contract** (the "cheaper amendment" — extend = 0.5 × contract);
    membership is **free**. Costs live on the objective scale (same units as the normalized
    average), so a contract is added only when (objective gain) − (cost) > 0. Removal is free —
    it never helps under adequacy/access and only becomes a real move once column metrics exist.
    Exact magnitudes are tuning knobs, to calibrate against real runs. The collective is the
    weight-normalized average (owner decision 2026-12-18, `e30d0b1`): costs subtract on that
    same scale. 7 gate tests (`test_suite_objective.py`).
  - **O3.2 — greedy roster-first suite optimizer (`suite_optimizer.py`).** Steepest-ascent
    roster-first: add the (entity, LoB) pair with the largest **net** gain (gain − cost > 0),
    re-derive membership, repeat. Membership re-derivation re-runs the O2 scoped search exactly
    (owner decision 2026-12-17). The whole run is a proposal — engines restore to the membership
    they were acquired with. Fixture shape (se_michigan): 20 contracts, collective objective
    7.82 → 91.18. 2 gate tests (`test_suite_optimize.py`).
  - **O3.3 — per-LoB contract recommendation + LOB tag lifecycle.** The move set is per
    (entity, LoB): a fresh pair contracts at `contract` cost; adding a LoB to an already-contracted
    entity is the cheaper `extend` amendment. The plan shows Action + LoB per move. An entity with
    no tags gets one "any" move, eligible only for networks without a target LoB. The LoB
    eligibility gate was dropped: the LoB is a contract decision, not an eligibility filter.
    Un-contracting now clears `entities.lobs`, so an uncontracted entity never carries stale tags.
    Web wiring: `POST /api/optimize_suite` runs the search on a worker thread with live progress
    (`GET /api/optimize_suite_progress`), continuation from a finished plan (`continue_from`), and
    re-attach on page load (`GET /api/optimize_suite_latest`); `POST /api/apply_suite_plan` is the
    sole suite writer (one transaction: contract the plan's moves, then diff each network's
    membership to the plan's final state; rescore follows the commit).
  - **Membership is chosen by the objective** — not derived, not cost-gated.
  - **Entity identity (resolves §2's open decision):** contract a **single org-NPI record**; do
    **not** merge by name — names are fuzzy and same-named org records are distinct registrations. A
    family counted as one is an explicit, manual grouping.
  - **Narrow-vs-broad:** a per-network **linear size penalty** — subtract λ × (entities in the
    network); assign an entity only when its score gain beats λ. High λ = narrow, low λ = broad.
    Shaped into the objective now as a slot; switched on later (λ default 0, still off).
  - **S7b stays deferred.** The per-network engine is parallel-friendly (independent instances; the
    CDLL bridge releases the GIL; the server is ThreadingHTTPServer), so a small suite scores each
    network in parallel with no shared state. Reactivate S7b only when a large, heavily overlapping
    suite makes scoring slow. (One engine instance is single-threaded by design — parallelism is
    across networks, not concurrent calls into one instance.)
  - **Remaining O3 follow-ons (not build):** calibrate contract/extend magnitudes and λ against
    real runs — the `extend_cost` knob shipped (independent of `contract_cost`, defaulting to
    0.5×, clamped to `[0, contract]`) and `tools/calibrate_costs.py` sweeps the grid, but the
    0.01/0.005 defaults are still placeholders pending a sweep decision; joint optimization
    (moves that only pay off together) only if greedy leaves value on the table.
- **O4 — gates.** Every O1/O3 claim gets a measured baseline in `engine/bench/` (or `runs`), same
  discipline as `gpu/bench/`. A search improvement that changes scores beyond the S8 tolerance is
  a regression, not a win. Follow-on tooling shipped 2026-12-27 (independent `extend_cost` knob,
  `tools/calibrate_costs.py` grid sweep, schema indexes); the measured bench baselines
  themselves remain open.

**Naming hazard:** "Phase 2" is ambiguous in this repo — `search.py` uses Phase 1 / Phase 2 for
the optimizer's *add and swap search phases*, while old plan editions used it for the engine
rearchitecture. Component IDs (S#/O#/D#/U#) supersede plan-phase numbers; code references to
"Phase 1/2" mean search phases.

---

## 6. Order of operations (2026-12-09)

1. **O1** search mechanics (O1.1/O1.2 shipped 2026-12-16; lazy greedy shipped 2026-12-23,
   swap ranking dropped — Phase 2 rare) → **O2** network-scoped search (**shipped 2026-12-16** — per-network engine model) → **O3**
   collective objective with extension economics (**shipped 2026-12-17–20** — O3.1/O3.2/O3.3) →
   **O4** gates (measured baselines for the O1/O3 claims in `engine/bench/`).
2. **D3** refresh/dedup ops as they come due. (D1 county↔coords check: not necessary — owner,
   2026-12-23, demo data.)
3. **U1/U2** — the network-scoped UI rides the O work: the Optimization view returned with O2
   (2026-12-16) under new `optnet-*` ids (not a literal restore of `dab823e`); Networks already
   shows per-network scores.
4. Documentation build-out resumes when the O work lands new surfaces (paused by owner 2026-12-01;
   Dec 27–29: learning pages inline + Demo Agenda tab landed; broader build-out still paused).

Old phase numbers, for anything that still cites them: Phase 1 = done (§7) · Phase 2.0–2.6 → S1–S7 ·
Phase 2.7 → O1 · Phase 2.8 → S8/O4 · Phase 2.9 → S9 · Phase 3.1/3.3 → O2/U1/U2 · Phase 3.2 → O3 ·
Phase 4 → D3/D4.

The synthetic layouts stay as test fixtures; real data lives in the separate file
`data/roster_real.db`.

---

## 7. Completed (records)

- **O3 — collective objective (DONE 2026-12-17–20):** O3.1 cost model + collective objective
  (`suite.py`; weight-normalized average, costs on the 0–100 scale, extend = 0.5 × contract,
  λ size-penalty slot off), O3.2 greedy roster-first suite optimizer (`suite_optimizer.py`;
  se_michigan fixture 7.82 → 91.18), O3.3 per-LoB contract recommendation + LOB tag lifecycle
  and the worker-thread suite run (`POST /api/optimize_suite` / `POST /api/apply_suite_plan`,
  live progress + continuation + re-attach). Suite 70 → 92.
- **Durable proposals (DONE 2026-12-23):** finished optimization plans are recorded in the
  `proposals` table (schema v11) with an inputs fingerprint, so a page reload *or* a server
  restart re-attaches to the last un-applied plan (`GET /api/optimize_suite_latest` /
  `GET /api/optimize_network_latest`); continuation resolves its parent from the table, and
  apply-by-`proposal_id` uses the stored payload and refuses a stale (inputs-moved-on) plan.
  Suite 92 → 100.
- **Lazy greedy (DONE 2026-12-23):** Phase 1 (steepest, metric-free) keeps a heap of stale
  marginal gains as upper bounds and re-evaluates only contenders that could still win;
  picks identical to exhaustive (epsilon-guarded against ~1-ulp delta wiggle);
  swap ranking dropped (Phase 2 rare). Suite 100 → 118.
- **Bug sweep (DONE 2026-12-25, `84ecece`):** (state, county) pairs preserved end to end
  (pair-preserving scopes, state-aware service rows, `state:county` storage for multi-state
  networks); Phase 2 swaps now consider all outside entities with name-order tie-breaking;
  `_optimize_network` restores from the engine's current roster on exception. Suite → 125.
- **O4 follow-ons + visual audit (DONE 2026-12-27, `402f23a`):** independent `extend_cost`
  knob + `tools/calibrate_costs.py` grid sweep, schema indexes, hashchange deep-link routing,
  Data Layer live row counts from `/api/table_counts`, suite staleness recomputed on the
  live-registry path too. Suite → 133.
- **Docs inline + Demo Agenda (DONE 2026-12-27–29):** the three learning pages render inline
  in `#doc-body` via `/api/learn_fragment` (no longer iframes); Engine Tour candidate masks
  render hollow when not in the roster; Demo Agenda tab renders
  `docs/presentation_agenda_2027-01-06.md` in-app. Suite → 140.
- **Phase 1 — real data layer (DONE 2026-11-30):** `data/roster_real.db` — providers 837,621
  (80% exact site coords, 20% ZIP-centroid), entities 264,731, members 2,166,060 (QHP exact),
  cells 25,136, roster starts empty. UI conformance live: server-side universe search/filter/
  pagination. Narrative: `docs/HISTORY.md` §5.
- **Scoring Engine S1–S9 (DONE 2026-12-08):** §4.5 table; measurements in `docs/HISTORY.md` §2.
- **U3 UX redesign (SHIPPED 2026-12-02):** `docs/UX_PLAN.md` §8 — density measured from rendered
  DOM; two regressions caught by screenshot QA, now test-guarded (`test_markup_structure.py`,
  `test_universe_scope.py`).
- **Parity retirement (2026-12-08, `d09df97`):** the native engine is the only scoring
  implementation; suite 50.
- **Hygiene pass (2026-12-09, `132eca6`):** ruff and mypy fully clean; 50/50 tests.
- **Docs cleanup (2026-12-09):** this split; dead artifacts removed (`docs/HISTORY.md` §7).

---

## 8. GPU R&D track — separate pillar (do NOT conflate)
`gpu/PROJECT_PLAN.md` (MacBook control plane / Office 5090 inference / Basement 4080 Super CUDA),
rules in `gpu/AGENTS.md`. Relevant at S#/O# scale; its own parity gates. None of the CPU engine
work above is the GPU track. Bring-up checklist `gpu/bench/phase0-bringup.md` — all items still
unchecked, so treat "Phase 0 on the basement box pending" as the live state.

---

## 9. Records

- `docs/HISTORY.md` — the decision log, S1–S9 status narratives, the drafted rename map, the
  pre-rework cost model and defect list, the retirements.
- `docs/AUDIT.md` (2026-05-27) — pre-refactor audit; most findings since fixed. Record.
- `docs/network_report.md` (2026-06-01) — the June 2026 result report. Historical.
- `docs/ASSESSMENT_npd_qhp_data_layer.md` — evidence/measurement reference (not a plan).
- `docs/UX_PLAN.md` — shipped 2026-12-02; kept as a record.
- Superseded PLAN editions (Nov-29, Nov-30 national, sqlite-national-scale) — removed from the
  tree; full text in git (6293d26, 82304c6 and successors).
- `AGENTS.md` — agent-facing commands/architecture; refreshed at the end of each session.
- `engine/bench/baseline_2026-12-08.txt` — the authoritative performance record for the five
  real networks.
- Retired artifacts: `src/roster_optimizer/explainer.html` + `tools/build_explainer.py`
  (2026-12-01, git `82304c6`); `docs/architecture.svg` + `.png` (2026-12-01, recover at
  `c15b43e^` — `docs/assets/architecture_diagram.html` is live and served at `/assets/architecture`);
  the numpy reference + parity gates (2026-12-08, `d09df97`); the mock HTML files (added
  `be7037e`, removed `7ea4f93`); `scripts/demo.py` + both notebooks + `notebooks/visualization.svg`
  (2026-12-09 — dead imports / orphaned; git preserves them).
- `docs/assets/scoring_engine_walkthrough/` — the draw script + PNG the in-app panels grew from;
  unreferenced since `dc6d97c` removed the PNG pipeline, kept as a record.