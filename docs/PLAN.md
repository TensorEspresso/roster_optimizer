# Roster Optimizer — The Consolidated Plan (single source)

**Date:** 2026-12-01 · **Structure:** organized around the app's own shape (§1) — sections, data
layer, Scoring Engine, Optimization Engine.
**Updated:** 2026-12-08 — D2 closed (canonical radius storage per mode); 2026-12-07 —
geography-picker references removed with the code (commit 425e30e); the networks table is
the only scope source.
**Status:** Data layer DONE on real national data · five sections built and in good shape ·
**Scoring Engine** correct but not scalable past state scope (work: S1–S9) ·
**Optimization Engine** add/drop only, LOB-blind (work: O1–O4) · GPU track = separate pillar.

This document is the ONLY plan. It merges and supersedes:
- `docs/PLAN.md` (2026-11-29 edition)
- `docs/PLAN_national_real_data.md` (2026-11-30 — merged here, file removed)
- `docs/PLAN_sqlite-national-scale.md` (superseded 2026-11-30, file removed from the tree; its
  Phase 0 was done and every later phase lives here — history in git at 6293d26)

Evidence docs (kept, not plans): `docs/ASSESSMENT_npd_qhp_data_layer.md` (measured NPD/QHP
facts, 2026-11-30), `docs/AUDIT.md`, `docs/network_report.md`. GPU R&D track (separate pillar):
`gpu/PROJECT_PLAN.md`.

---

## 1. The mental model (LOCKED 2026-12-01)

```
App: Roster Optimizer
├── Sections   Roster · Networks · Optimization · Healthcare Universe · Documentation
├── Data layer SQLite: CMS NPD (entities, providers) · QHP (members) ·
│              derived threshold cells · app state (roster, runs, networks)
├── Scoring Engine     Adequacy Score · Access Score → Weighted Score
└── Optimization Engine  greedy local search; evaluates through the Scoring Engine
```

Everything in this document hangs off that shape: §2 sections, §3 data layer, §4 Scoring Engine,
§5 Optimization Engine.

### 1.1 Two registers — public vs engine-internal
The four boxes above are how we speak in the UI, prose and planning. The Scoring Engine has an
internal register (§4.2: **geometry / adequacy / access / objective**) that stays inside the code.
Use the public names outward; use the internal ones in `engine/` and `src/roster_optimizer/`.

### 1.2 The product model (locked 2026-11-29)
- **Roster:** payer-level master set of **contracted entities**; each entity carries a *set* of
  lines of business (`entities.lobs`, JSON). Shared across all networks of a payer.
- **Networks:** derived from the roster — geography × specialties × thresholds × objective ×
  target LOB(s). A network defines what "good" looks like for a (service class × region × LOB).
- **Optimizer:** roster-level collective optimization, suite-weighted. Actions: **add** (new
  contract), **extend** (amend an entity to a new LOB/network — cheaper, preferred at comparable
  marginal benefit), **remove**. Success = Σ over networks (weight × score) − costs.
  Per-network breakdowns are evidence, not the optimized quantity.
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

Left sidebar, five sections (verified `web_app.py:419–423`). All built; they become
network-scoped as the roster model lands (O2/U1).

| Section | What it does today (verified in-app) | What it waits on |
|---|---|---|
| **Roster** | Payer-level master: roll-up cards + entity table with LOB badges, inline LOB pill editor (`POST /api/set_lobs`), "X of Y" provider counts (here · total everywhere), **Remove** per row. Add/remove round-trips verified against the payer table, live engine and roll-ups. | O2 (network-scoped view), O3 (cost terms behind "extend") |
| **Networks** | Network definition: state→county cascade + specialty chips + radius rule (global / county-type) + objective weights; saved membership and the stored score with staleness flags. The networks table is the app's only scope source. | S2 (canonical scope spec), S7 (per-network score views) |
| **Optimization** | Headline cards + objectives panel + roster & recommendations (add/remove/set-aside, Δ-vs-current) + optimize/clear/undo + recommended plan (debounced auto-preview + explicit run) + status log. | S1–S7 (scoring speed), O1 (swap ranking), O3 (collective objective) |
| **Healthcare Universe** | The whole national universe, **un-scoped**: name/state/specialty/county filters with state→county cascade, roll-up, Add/Remove per row, `out_of_scope` marking; no LOBs by design. Sub-second national search (SQLite-direct). | nothing pending |
| **Documentation** | In-app sub-tabs — **Scoring Engine** (the provider/member journeys, the measured pair-test and byte budget, the instruction/cache/thread plan), **Hardware Stack** (topology, three machines, measured timings, as-of stamp) and **Data Layer** (source pins → builder → schema with real counts). Deep links `/#docs` and `/#docs/scoring`; `/docs` 302s there. | build-out paused by owner 2026-12-01 |

**Post-Phase-1 UI semantics (2026-11-30, owner-driven, verified):**

| Change | Semantics |
|---|---|
| Universe un-scoped (owner decision) | Search/filter ALL 261,965 entities from any scope; engine/scoring stays geography-scoped. Rows outside the scope carry `out_of_scope` + no Δ (they score once a geography covers them). |
| State filter + county cascade | State select narrows the county typeahead via server-provided `counties_by_state`. With filters active, counts / sort order / county lists are computed **over the matching providers**, not the entity's national footprint. |
| Roster provider counts | "X of Y" = providers here (current scope) · total everywhere — resolves the 713-vs-3 confusion. |
| Remove from roster | `POST /api/remove_roster`; Remove buttons on both the Roster table and Universe rows (badge flips via re-fetch). DB row + live engine + roll-ups stay consistent. |
| Action latency | Add/Remove return in ~0.8–0.9 s — the POST response IS the full state (no re-fetch). The optimizer preview is debounced (700 ms) and client-serialized: bursts coalesce into one run. |

**Standing rule (from Phase 1.3):** every table in Roster and Universe is server-side
paginated + searched (name / specialty / county) with roll-ups from SQL aggregates
(`COUNT`/`GROUP BY`) — these tables hold hundreds of thousands to millions of rows, so no
full-pool Python renders. Add-to-roster semantics unchanged (tag `commercial`, mirror into the
live roster) but entity lookups are server-side. Status bar carries row counts
(providers · members · cells · score).

**Open decision (owner):** Add contracts a single org-NPI record; NPD carries ~700 same-named
"ABILITY NETWORK" org records (site-level org NPIs). Should Add merge the whole same-name family?
Pending — it defines entity identity for O3.

---

## 3. Data layer

`data/roster_real.db` — 242 MB, built in 15 min, SHA256-pinned sources, fingerprint →
`build_info`. Tables: `entities`, `providers`, `members`, `cells`, `weights`, `roster`, `runs`,
`build_info`, `networks`. `schema.py` `SCHEMA_VERSION = 6`; the shipped DB was built at the v3
additive-column layout (`entities.npi_org`, `entities.kind` ('org'|'solo'), `providers.npi`,
`providers.location_confidence` ('site'|'zip_centroid')); `pragma user_version` is 0 (not stamped).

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

### 3.2 Row counts by scope (measured 2026-12-01)

| Scope | entities | providers | members | cells |
|---|---|---|---|---|
| SE-Michigan (wayne, oakland, macomb) | 4,891 | 11,344 | 18,282 | 24 |
| Michigan | 10,451 | 26,049 | 53,839 | 664 |
| National | 261,965 | 837,621 | 2,166,060 | 25,136 |

Avg providers per entity **3.197**. MI member counties (top): wayne 8,762 · oakland 5,027 ·
macomb 4,493 · kent 3,742 · genesee 2,192 · ottawa 1,632 · washtenaw 1,469. MI provider counties:
wayne 4,813 · oakland 4,736 · kent 2,806 · washtenaw 2,641 · macomb 1,795. MI providers by
specialty: internal med 8,634 · family med 6,210 · peds 3,504 · OB/GYN 2,084 · psychiatry 1,968 ·
cardiology 1,497 · orthopedics 1,225 · neurology 927.
**Invariant:** `cells` and `members` cover the same **3,142** `(state,county)` pairs — every cell
has ≥1 member. The scoring engine asserts this rather than relying on it (S4).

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
- **D1 — county↔coords sanity check in the builder.** Two SE-MI providers disagree with their own
  coordinates: id 475356 tagged `oakland` at 40.42/−111.89 (Utah) and id 389025 tagged `wayne` at
  18.21/−67.15 (Puerto Rico) — both `location_confidence='site'`, so coords came from a real NPD
  role location while county came from ZIP-majority. A naive national bbox filter
  (`lat<24 or lon<-160 or lat>72`) counts 4,145 and is NOT a real check; the true national count is
  unmeasured.
- **D2 — one authoritative column per network field.** `networks` carries both `state` (TEXT) and
  `states` (JSON), and `radius_mode`/`radius_mi` alongside an empty `radii` JSON — `web_app.py:197`
  and `:205` write both. Also `networks.counties` are stored as `"mi:wayne"` while
  `cells.county`/`members.county` are bare lowercase. A scope hash is only safe once one spelling
  of each field is authoritative. Blocks S2 and S6.
  **DONE 2026-12-08:** counties bare lowercase + `states` authoritative (v9 migration); radius
  canonical per mode — `global` keeps `radius_mi` with `radii='{}'`, `county_type` keeps `radii`
  with `radius_mi` NULL (the startup migration and the save path each enforce one column per
  mode); `state` survives only as derived `states[0]`; `network_scope_spec`/`scope_hash` read the
  canonical form and ignore the unused radius column. S2 and S6 are unblocked.
- **D3 — ops:** quarterly NPD re-fetch (last updated 2026-11-03) + PY2026 QHP when published; the
  fingerprint invalidates the engine cache. Org alias dedup (provider-groups Stage 2–3
  techniques); revisit LOB truth if CMS publishes the payer-network half (04/05/08/09).
- **D4 — optional:** multi-specialty provider rows (one row per NPI in v1);
  effectiveness/efficiency stay 0 until a claims source exists.

---

## 4. Scoring Engine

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
- **Weighted Score** — `w₁·adequacy + w₂·access` (both stored networks: 0.7 / 0.3). This is the
  number the Optimization Engine ascends; the component scores alone are not an objective.
  UI labels: **Adequacy**, **Access**, **Weighted**.

### 4.2 Engine-internal register (LOCKED 2026-12-01)
Resolves an existing collision: the UI and `networks.weights` already called coverage *adequacy*
(22 sites) while engine/Python called the same thing *access* (7+8+5+20 sites).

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

- **geometry** — Haversine R = 3958.8 mi today; a squared-chord comparison replaces the pass/fail
  test (decision-equivalent, and with per-member sin/cos precomputed the per-pair test is a dot
  product — no trig per pair). Owns member buckets and provider→bucket reach enumeration.
  Distances are materialized only inside **access**, as its own cache.
- **adequacy_reach** = `radius_mi(c) + ρ` (ρ = member extent of the bucket). A *derived* discard
  radius; exact by the triangle inequality — nothing outside it can flip a covered bit.
  Measured 2026-12-01: MI county ρ median **20.3 mi** (13.9–48.3); a provider's reachable counties
  average **10.0 of 83** — an entity×cells saving of 8.3×, which is **not** a work saving: the
  measured pair-test ratios are 1.43× / 4.70× / 97.7× (§4.4).
- **access_clamp** = D. *Chosen* per network, default `k × max(radius_mi)`, k ≥ 1 — never clamp a
  distance that still counts as adequate. Replaces the scanned `max_distance` (a P×M haversine
  scan for one scalar: 207.4M pairs SE-MI, **1.40B MI = 71% of that build**, 1.81T national) and
  bounds the access cache.
- **Two radii, two names (owner decision 2026-12-01 — "dataset radius" is banned as a term).**
  `cells.radius_mi` = **build radius**: one value per (county, specialty) written by the data-layer
  build from the urban/rural radius table (network 7's four cells: 45 / 30 / 30 / 15).
  `networks.radius_mi` with `radius_mode='global'` = **network radius**: the network-level override,
  and the value scoring actually uses (15 mi for all four cells). The stored mode value `'dataset'`
  means "use the build radius" and should become `'build'` (read both on load, rewrite on save —
  §4.3). In UI and prose: *build radius* / *network radius*, never "the dataset radius".
- **Scoping rule:** *cells and members are scoped by geography; providers are scoped by reach.*
  `selection.py` filters the provider pool by county today, dropping providers that can cover:
  cell (Wayne, cardiology) sees 371 in-county cardiologists but **1,135** within adequacy_reach
  (r=45, ρ=21.6); Alger cardiology: 0 in-county, 14 in reach; SE-Michigan has 11,344 in-county
  providers and **4,371 more within ~21 mi**. The engine already ignores provider county
  (`fast_engine.py:169`) — the stripping happens upstream.
- **Measured scoping effect, both radii (2026-12-01, plotted in `#docs/scoring` step 2).** Wayne ×
  cardiology has **371 provider rows whose county field says wayne** — an administrative count, not a
  distance statement. At the build radius (r 45, ρ 21.6 → sweep 66.6): 1,135 inside r+ρ, **1,119
  actually cover a member**, and **748 of those covering providers sit outside the county** (621 other
  Michigan counties, 127 Ohio). At network 7's radius (r 15 → sweep 36.6): 718 in the sweep, **709
  covering, 338 of them out-of-county** — but the 371 in-county rows alone still cover **8,762 / 8,762
  members** (mean nearest 1.52 mi vs 1.49 mi with the full pool). So at r 15 county filtering costs
  almost nothing in *adequacy*; what it costs is **choice** — **56 of the 235 entities that cover
  Wayne members do so only through providers filed in another county**, so those entities are simply
  absent from the pool the optimizer searches. Alger × cardiology is the mirror case where adequacy
  itself is the casualty: 0 in-county, 14 in reach, **0 within 15 mi of any member** → 0% either way,
  and only reach enumeration can even find the 14.
- **Deprecated — do not reintroduce:** *distance score* (was access), *access* for coverage (the
  old misuse), *distance engine* as a peer of adequacy/access (geometry sits below scoring, and
  materialized distances are access's cache), *max_distance* (splits into `access_clamp` and a
  distinct `no_access` sentinel — "no provider of this specialty exists" and "provider is absurdly
  far" are different facts), *reach bound / cap D* in prose.

### 4.3 Rename map (executed by S1, not a separate sweep)

| today | new |
|---|---|
| `engine_score` / `engine_score_candidate` | `engine_adequacy_score` / `_candidate` |
| `engine_coverage` | `engine_adequacy_mask` |
| `engine_score_distance` / `_candidate` | `engine_access_score` / `_candidate` |
| `engine_distance` | `engine_access_min_table` |
| `engine_score_weighted` / `_candidate` | `engine_weighted_score` / `_candidate` |
| `engine_set_objective(weights, distance_weight)` | `engine_set_objective(weights, access_weight)` |
| oracle `access_score()` *(= coverage)* | `adequacy_score()` |
| oracle `distance_score()` *(= graded)* | `access_score()` |
| `NativeScorer.score` / `.distance_score()` | `.adequacy_score` / `.access_score` |
| `SearchResult.access_score` / `.distance_score` | `.adequacy_score` / `.access_score` |
| `networks.weights` key `"distance"` | `"access"` (read both on load, rewrite on save) |
| `networks.radius_mode` value `'dataset'` | `'build'` (read both on load, rewrite on save) |
| `cells.radius_mi` called "dataset radius" in UI/prose | **build radius** |
| `networks.radius_mi` (`radius_mode='global'`) | **network radius** |
| log `Final Score: … (access: …)` | `(adequacy: …)` |

Lifecycle names stay as-is (`engine_build/free/add/remove/clear_roster/set_aside/is_in_roster/
entity_count/cell_count`) — they belong to no scoring section. One opaque `Engine*` handle stays;
the `_state` structs are internal. ~90 sites total.

### 4.4 Cost model — measured 2026-12-01 (reach sweep replayed in numpy over `roster_real.db`)

Distance computations per engine build, and the hot-state bytes each layout needs (county centroid
+ ρ per county):

| Scope | today: trig calcs | planned: chord² tests | ratio | hot bytes today | hot bytes planned |
|---|---|---|---|---|---|
| SE-Michigan | 296,808,270 | 207,354,444 | 1.43× | 0.72 GB | 1.64 MB |
| Michigan | 1,965,123,500 | 417,796,491 | 4.70× | 4.50 GB | 4.73 MB |
| National | 2,381,769,251,160 | 24,387,738,430 | 97.7× | 4.54 TB | 187 MB |

- **today** = the `max_distance` provider×member scan (`:431`) + the entity×member matrix
  (`:439`), both haversine with trig. **71% of Michigan's trig work is that one scan** — 1.40B of
  1.97B calcs — and it exists to produce a single scalar. Deleting it is the largest measured win
  available before any cleverness.
- **Two of my earlier figures were wrong and are corrected here:** the national entity×member store
  is **4.54 TB**, not 4.5 PB; and **8.3× was an entity×cells ratio, not a work ratio** — measured
  pair-test ratios are 1.43× / 4.70× / 97.7×, because reach circles overlap heavily in dense
  counties. So at state scope reach pruning is a **memory + correctness** change (providers by
  reach, not county); at **national** scope it is an existence proof (97.7×).
- The full-space bitset store stays the reason county-local indexing matters:
  `E × C × ⌈M/64⌉ × 8` = **46.7 GB virtual at Michigan** (alive only on untouched zero pages) vs
  **0.05 MB** for county-local masks. Michigan's whole planned hot state — 4.73 MB — fits inside
  this box's **9 MB L3**; the national 187 MB does not, which is what S7 per-network views solve.

Optimizer preview **4.2 s** at SE-Michigan. `/api/state` **0.6 s** — that call evaluates ~2,000
candidate deltas. One greedy round at Michigan scale (pool 10,451 entities × roster × 664 cells ×
842 words) is hours.
App ready ~100 s after launch; serving is single-instance, LAN-bound (`0.0.0.0:8797`).

Defects with locations in `engine/native/engine.cpp` (661 lines, single-threaded — no
thread/omp/mutex anywhere; `CMakeLists.txt` uses `-O3 -Wall -Wextra`, no `-march`):
- `:170` `cell_covered_count` re-ORs every in-roster entity's mask per call and allocates a temp
  `std::vector<uint64_t>` per cell → every score/candidate is `R × C × words`.
- `:220` `recompute_m1n` re-scans all providers per entity (`:227`); `:394` builds
  `providers_of_entity` then discards it.
- `:431` `max_distance` computed by a full P×M haversine scan, used as penalty constant + init
  value + normalization scale.
- `:403` per-entity loop over **all** specialty-matched cells (83 at MI scope).
- `:616` `engine_remove` triggers a full `recompute_distance_state()` — which is why
  `enable_swaps=False` is not a preference (`_eval_swap` = remove+add per pair).
- `search.py:149` — pandas filter + concat per add, quadratic in pool size.

### 4.5 Scoring Engine work (S1–S9; formerly Phase 2.0–2.6, 2.8, 2.9)
- **S1 — measure first + the rename.** Phase timers inside the build + a C++ bench binary →
  `engine/bench/baseline_<date>.txt` (same discipline as `gpu/bench/`). Land the §4.3 rename in the
  same commit so new code is written in the new vocabulary. Every number below is judged against
  this baseline; the estimates here are arithmetic from pair counts, not measurement.
  **Status 2026-12-08:** the Python bench exists: `tools/bench_scoring_engine.py` (per-network phase
  timings + stored-score verification); baseline `engine/bench/baseline_2026-12-08.txt`. The C++
  bench binary remains open.
- **S2 — scope spec + locality.** Canonical `NetworkSpec` (states, counties, specialties, radii,
  lob filter) → cells, members, provider-in-reach sets. Needs D2 first. Then county-local bitsets
  (MI masks 46.7 GB → ~150 MB), adequacy_reach prune, squared-chord pass/fail test. C ABI unchanged.
  **Status 2026-12-08:** county-local lazy masks shipped; squared-chord pass/fail test shipped in
  `mask_for` — build-time unit vectors per member and provider, dot product per pair, and a
  `kChordBand` (1e-12 slack) boundary fallback to haversine so every mask bit is bit-identical to
  the old gate. SE-Michigan measured: coverage path 1.00 → 0.28 ms/candidate, score 16× faster,
  identical scores; `test_native_parity.py` and `test_real_distance_parity.py` PASS; 48/48 pytest.
  Build cost grows by one trig set per point (SE-MI build 0.05 → 0.28 s). The adequacy_reach
  (r + ρ) prune shipped the same day: one dot product per provider against the county centroid
  unit vector, cosine-form bound cos((r+ρ)/R) with the kChordBand margin; reach resolves lazily
  from unit vectors instead of a stored provider×county matrix (~16 GB at national scale). New
  gate `tests/test_reach_prune_parity.py` (wayne+isabella scope where the bound fires; native vs
  numpy diff 0.000000). S2 DONE.
- **S3 — adequacy incremental.** Per-cell roster union + `uint8` refcounts per (cell,
  member-in-bucket) = 8×M bytes (431 KB at MI, 17 MB national). Score → cached counts; candidate
  gain → `Σ_c popcount(cand_c & ~union_c)`. Remove stops triggering a global recompute.
  **Status 2026-12-08:** DONE. Union + refcounts in `engine.cpp`; add/remove fold one entity's
  masks; score reads cached counts; candidate = one popcount of (cand & ~union). Gate
  `tests/test_s3_union_parity.py`: add/remove round-trip, forward-vs-reversed order, removal ==
  smaller fresh roster, clear+re-add — max diff 0.00e+00. Score phase 0.013 → <0.001 s (MI),
  TX deltas 13.6 → 3.8 ms/cand; stored scores unchanged on all five networks. Remove still pays
  the distance-state recompute (CA 24.9 s) — that is S4's scope.
- **S4 — access proper.** `m1n` updated incrementally on add; on remove, recompute only the
  (member, specialty) pairs the removed entity owned. Distance cache becomes network-local,
  `uint16`, clamped at access_clamp; a no-access sentinel distinct from worst access; normalization
  per network. Delete the P×M `max_distance` scan. Assert the member-bearing-cell denominator.
  **Specialty scoping is part of S4:** `entity_member_dist` is keyed (entity, member) and `m1n`
  inherits that, so a roster entity's nearest provider of *any* specialty feeds cells of a
  different specialty — the same entity-level gate that inflated adequacy until the 2026-12-02 fix.
  S4 must compute the nearest distance per (member, specialty) from specialty-bucketed provider
  rows, not per (entity, member).
  **Status 2026-12-08:** PARTIAL. Scoped removal shipped: `remove_roster_state` +
  `recompute_m1n_scoped` recompute only the (county, specialty) pairs the leaving entity
  served; gate `tests/test_s3_union_parity.py` G/H checks a second specialty slot — max diff
  0.00e+00, all parity gates PASS. Measured: remove_one unchanged (CA 24.8 s, TX 11.1 s) —
  the cost is `dist_for` (entity-level haversine over remaining providers), which a scoped
  recompute still pays. The persistent clamped cache shipped the same day: entries are uint16
  hundredths of a mile, clamped at each county's largest cell radius; the prune inside dist_for
  is now a roster-independent relevance bound (provider_relevant), so the cache survives
  add/remove and a removal recompute reads cached arrays instead of haversine. Measured:
  remove_one 24.9 s -> 0.006 s (CA), 11.1 s -> 0.006 s (TX), 0.28 s -> 0.001 s (MI); stored
  2-decimal match holds on all five networks; quantization (<= 0.005 mi) left every parity gate
  inside tolerance. Specialty scoping shipped the same day: dist_for is keyed (entity, county,
  specialty) and loops the specialty bucket; the numpy oracle distance_score caches per-(entity,
  specialty, county) minima the same way. Access moved monotonically down (MI 13.70 → 5.14,
  IN 26.05 → 8.79, TX 29.18 → 10.89, CA 52.01 → 25.32, FL 51.64 → 25.42); adequacy unchanged;
  stored rows re-scored through _score_network and now match the engine on all five networks.
- **S5 — providers by reach, not county** (§4.2 scoping rule). Land behind a flag; show the score
  move on networks 7 and 8 before it becomes the default.
  - Status: **DONE, default on** (2026-12-08). Engine holds a build-time reach index:
    (county, specialty, entity) → providers whose metric ball can touch the county
    (adequacy_reach bound with the kChordBand margin). mask_for and dist_for loop only
    providers in reach; the per-mask prune dot product is gone (reach_prunes now counts
    build-time discards). `load_pool` never strips providers geographically; the env flag
    RO_PROVIDERS_BY_REACH was removed after review, so providers-by-reach is unconditional.
    Move against the county-stripped pool, adequacy/access: MI 9.30/5.14 → 9.37/5.16,
    IN 22.70/8.79 → 23.80/9.13, TX 26.59/10.89 → 26.75/10.93, CA 43.02/25.32 → 43.13/25.35,
    FL 49.34/25.42 → 49.50/25.50. Monotonic up as expected (pool is a superset); IN moves most
    (border counties). Cost: load ~4 s (national pool), build 3.5–5.5 s (index over 837k
    providers), deltas 1.5–4.4 ms/cand. Stored rows re-scored under the new default; the
    baseline in engine/bench/baseline_2026-12-08.txt carries the new values and matches on
    all five networks. Gates: 48/48, native parity 0.0002 pt, real-distance parity 0.0001 pt
    (probe filters pool rows to the scope counties so distances stay non-trivial), reach
    prune 0.000000, S3 union 0.00e+00.
- **S6 — cache + retrigger semantics.** **DONE 2026-12-08:** the engine serializes its
  roster-independent build state (reach index, coverage masks, distance cache) into
  `engine/cache/<sha1-of-build-key>/engine.bin` beside a `meta.pkl` holding the members/pool/
  thresholds frames. Atomic temp-dir + rename write; a failed or half write degrades to a
  rebuild, never a crash. `_score_network` loads the bundle before touching SQLite. The bundle
  key is a stable hashlib digest — the build key used to carry a per-process salted `hash()`,
  which made every app process mint its own bundle. Roster state is never cached: it is
  replayed as an add-list after load. Load reads the buffer and memcpy-deserializes into
  engine-owned arrays (mmap deferred — the buffer is read once either way). Measured: MI cold
  11.0 s → disk-hit 3.7 s; CA cold 30.8 s → 14.0 s, where ~10 s of the residue is roster
  replay (`add` over six entities) — S7 territory; load itself is ~3 s (pickle 0.5 s +
  deserialize/prepare 2.5 s). Gates: bit-identical scores on same-order and reversed round
  trips, removal parity to empty, truncated buffer raises, half/corrupt/missing bundle
  degrades to None, failed save leaves nothing behind — `tests/test_s6_disk_cache.py` PASS;
  suite 48/48; native / real-distance / reach parity unchanged.
- **S7 — networks as views over one build.** Not one engine per network: networks 7 and 8 differ
  180× in cells (4 vs 736), and real suites overlap geographically. Shared build + per-network view
  state (its cells' union/refcounts); the flat C ABI survives as an ad-hoc single network.
  Consequence: access is normalized by each cell's radius, so Networks-page numbers compare only
  through `suite_weight`.
  **S7a DONE 2026-12-08:** the national pool is scope-independent, so one shared pickle per
  database (`engine/cache/pool/<key>.pkl` plus a process-level cache) replaces the per-network
  copy. Bundle metas dropped from ~80 MB to ~204 KB; a second network in the same process loads
  its pool in 0.5 s instead of a SQL pass (net 30: 30.8 s → 25.6 s). Scores bit-identical;
  suite 48/48; all parity gates pass.
  **S7b remains:** per-network view state over one shared build. It needs a C++ state refactor
  (union masks, refcounts and m1n are per-roster today) and a memory budget: per-view m1n costs
  members × specialties × 8 bytes per network. No saved network pair shares geography today
  (fixtures 27/7 and 28/8 would), so the payoff lands when real overlapping suites exist.
- **S8 — gates.** Parity vs the numpy oracle at declared tolerances (≤0.01 pt adequacy,
  ≤0.01 mi access); `tests/test_network_scale.py` on network 7 (4 cells) and network 8 (736 cells);
  warm scope switch < 1 s; SE-MI build ≤ 15 s and MI ≤ 60 s single-threaded; reach-pool flag ON
  changes no adequacy result that county-scoping got right, only adds coverage.
  The gates are now rate-checked against measurement: today's scalar build runs
  1.97B trig calcs in 4m07s = **7.96M calcs/s**, and MI ≤ 60 s over 417.8M tests needs only
  **6.96M/s** — so the prune alone clears the Michigan gate, while SE-MI ≤ 15 s needs **13.8M/s**,
  which is what the chord² + AVX2 work is for.
  **DONE 2026-12-08:** gates green on the real database. Warm switch 0.02 s on both
  scale networks (< 1 s); SE-MI build 3.0 s (≤ 15 s) and Michigan statewide 3.8 s (≤ 60 s)
  single-threaded; native parity passes at the declared 0.01 pt tolerance (measured
  0.0002); reach-pool adequacy ≥ county-scoped adequacy on SE-MI (87.479795 vs
  87.479795, non-vacuous roster). The PLAN's networks 7/8 fixtures no longer exist in
  the database; `tests/test_network_scale.py` scores 27 (two counties) and 28 (736
  cells) as the current extremes.
- **S9 — threading (last).** `engine.cpp` compiles with `-O3 -Wall -Wextra` (no `-march`).
  Score and per-county distance loops were already parallel before S9 (the earlier "no threads
  anywhere" note was stale). Build and scoring loops were parallelizable only after locality
  (S2) and incremental state (S3/S4) landed — otherwise a parallel speedup masks the complexity
  fix and gets attributed to the wrong change.
  **DONE 2026-12-08:** the reach-index build now runs in parallel over (entity, specialty) work
  items; each item writes only reach keys carrying its own pair, so per-thread buffers merge
  without a lock and per-key provider order is preserved. Michigan statewide build 3.84 s →
  3.31 s; the wall is now dominated by the pandas `_prepare` (~2.5 s), which is Python-side and
  outside S9. The unit-vector trig loops stay serial: a parallel attempt broke coverage and was
  reverted (measured cost negligible, ~0.2 s). ThreadSanitizer cannot run on this host
  ("interceptors not installed"), so races were checked by determinism stress instead: 5×
  native parity identical at 0.0001 pt and 3× scale identical at 87.479795. Gates: suite 48/48,
  all parity and scale gates PASS.

*Scope note:* **scope comes from networks** — the networks table is the only scope source (the
geography picker was dropped 2026-12-02; an ad-hoc geography is a saved network). The `networks`
row (states, counties, specialties, lobs, weights, radius_mode/radius_mi, suite_weight) already
*is* a scope spec. "National" stops being one giant scope and becomes many networks — which is
what makes the national scope reachable at all.
Fixtures: network **7 "Test MI Comm"** (mi · washtenaw+wayne · cardiology+family med · commercial ·
4 cells / 10,231 members / 1,755 providers / 817 entities) and network **8 "Test IN Comm"**
(in · whole state · all 8 specialties · 736 cells / 41,059 members / 13,785 providers /
3,887 entities). Rename them off `Test …` when they become permanent fixtures; don't delete without
an owner decision.

**2026-12-08 — parity gates retired (user decision: keep it simple).** The pure-numpy reference
(`scoring.py`) and the tests that compared the native engine to it (`test_native_parity.py`,
`test_real_distance_parity.py`, `test_reach_prune_parity.py`, `test_specialty_scope.py`) are
deleted. The native engine is now the only scoring implementation. What still guards it: the
incremental-union gate (S3), the scale and monotonicity gates (S8), the disk-cache gates (S6),
and the membership / roster / LOB gates — 50 tests. The historical parity numbers above stay as
records; nothing in the current tree reproduces them.

---

## 5. Optimization Engine

*The engine that does the optimization: greedy local search, evaluated through the Scoring Engine.*

### 5.1 How it works today (verified)
- **One search space, not two.** The Universe in scope is the search space; the **Roster is the
  incumbent point inside it** — `roster.entity_id REFERENCES entities(id)`, so the roster is a
  subset of the Universe by schema, not a separate pool.
- **Moves:** **add** from `outside_entities = universe − roster` (`search.py:112`), **drop** from
  the incumbent, **swap** = one of each. `aside` entities are in the Universe but excluded from the
  move set.
- **Ascent only** — no descent; there is nothing to minimize until cost terms exist (O3).
- **Shipped default is `first_improvement`**, not `steepest` (`config.py`; `steepest` is supported
  but not the default). `max_rounds 100`, `patience 5`, `time_budget None`,
  `distance_weight 0.0` (bounded `[0,1)`).
- **Swaps disabled** (`enable_swaps=False`, `swap_only=False`) because `engine_remove` triggers a
  full recompute (§4.4) — each swap evaluation is global. Unlocked by S3/S4.
- **No fallback path:** `RosterOptimizer` requires a `NativeEngine` (`search.py:103`); the numpy
  path is a test oracle only.
- **LOB-blind (measured 2026-12-01):** zero `lob` references in `search.py`, `fast_engine.py`,
  `selection.py` or `engine.cpp`. `entities.lobs` (JSON) is read only by the Networks page overlap
  calc (`web_app.py:102–118`). So "extend an existing roster member into another LOB" is **not yet
  expressible as a move**: it needs LOB visible to the engine, per-network score views (S7), and
  cost terms (O3). Both current roster entities carry `lobs = ["commercial"]` only
  (ids 2092 Regents of the University of Michigan, 56440 IU Health Medical Group).

### 5.2 Optimization Engine work (O1–O4; formerly Phase 2.7, 2.8, Phase 3)
- **O1 — search mechanics.** Lazy greedy with cached marginal gains + an upper-bound prefilter;
  swaps ranked by `gain(out) − loss(in)`, evaluated exactly only for top-K pairs. Fix `search.py:149`
  (quadratic pandas concat per add). Gated by S3/S4 (incremental state) — swap economics are
  meaningless while a remove is a global recompute.
- **O2 — network-scoped search.** Each network's candidate set and its roster projection
  (roster ∩ target LOBs); an ad-hoc geography is just a saved network. Depends on S2/S7 and D2.
- **O3 — the collective objective.** `Σ_networks (suite_weight × score) − costs`, with **add /
  extend / remove** as the move set and extension economics as the distinguishing feature: prefer
  amending an already-contracted entity to a new LOB over a fresh contract at comparable marginal
  benefit. Entity identity (the same-name org-NPI family question, §2) must be settled first.
- **O4 — gates.** Every O1/O3 claim gets a measured baseline in `engine/bench/` (or
  `runs`), same discipline as `gpu/bench/`. A search improvement that changes scores beyond the
  S8 tolerance is a regression, not a win.

**Naming hazard:** "Phase 2" is ambiguous in this repo — `search.py:282` and `main.py:25` use it
for the optimizer's *swap refinement*, while this document used it for the engine rearchitecture.
Component IDs (S#/O#/D#) supersede plan-phase numbers; code references to "Phase 2" mean swaps.

---

## 6. Order of operations (updated 2026-12-01)

1. **S1** baseline + rename → **S2** scope spec + locality (needs **D2**) → **S3** adequacy
   incremental → **S4** access proper → **S5** providers by reach → **S6** cache/retrigger →
   **S7** per-network views → **S8** gates → **S9** threading.
2. **O1** search mechanics (unlocked by S3/S4) → **O2** network-scoped search → **O3** collective
   objective with extension economics → **O4** gates.
3. **D1** builder data-quality check, **D3** refresh/dedup ops as they come due.
4. **U1** Roster/Optimization become network-scoped in the UI; **U2** Networks page shows real
   per-network scores (each cell graded against its own radius, S7).

Old phase numbers, for anything that still cites them: Phase 1 = done (§7) · Phase 2.0–2.6 →
S1–S7 · Phase 2.7 → O1 · Phase 2.8 → S8/O4 · Phase 2.9 → S9 · Phase 3.1/3.3 → O2/U1/U2 ·
Phase 3.2 → O3 · Phase 4 → D3/D4.

The synthetic layouts stay as test fixtures (parity tests keep running on `se_michigan`); real data
lives in the separate file `data/roster_real.db`.

---

## 7. Completed — Phase 1: real data layer + conform Roster/Universe (**DONE 2026-11-30**)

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
"National" as one giant scope stays refused until S1–S7 land (the build-work budget; the row
counts in §3.2 are why full-space bitsets are infeasible).

Measured cost (better than feared): scope engine builds are one-off per scope — SE-Michigan ready
~100 s, full Michigan **4m07s** (vs the 25–35 min feared); after that, search/Add/remove are
interactive. Add/remove themselves never rebuild; only scope/selection changes do. S6 makes even
the build warm.

---

## 8. GPU R&D track — separate pillar (do NOT conflate)
`gpu/PROJECT_PLAN.md` (MacBook control plane / Office 5090 inference / Basement 4080 Super CUDA),
rules in `gpu/AGENTS.md`. Relevant at S#/O# scale; its own parity gates. None of the CPU engine
work above is the GPU track. Bring-up checklist `gpu/bench/phase0-bringup.md` — all items still
unchecked, so treat "Phase 0 on the basement box pending" as the live state.

---

## 9. Historical records (kept verbatim, not rewritten)

- `docs/AUDIT.md` (2026-05-27) — pre-refactor audit; most findings since fixed. Record.
- `docs/network_report.md` (2026-06-01) — the June 2026 result report. Historical.
- `docs/PLAN.md` (May-2026 and Nov-29 editions) — superseded by this document; preserved in git.
- `docs/PLAN_sqlite-national-scale.md` — removed from the tree 2026-11-30 (Phase 0 done, later
  phases folded here); full text in git at 6293d26.
- `docs/PLAN_national_real_data.md` (2026-11-30) — merged into this document; file removed.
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
  distance-engine/optimization-engine phrasing. Code rename (~90 sites) lands with S1.
- **Measured cost baseline 2026-12-01** — pair tests and hot-state bytes per scope (§4.4), obtained
  by replaying the reach sweep in numpy over `data/roster_real.db` (27 s for all 25,136 cells).
  This replaces the arithmetic estimates in the 2026-11-30 plan and corrects two of my own figures:
  the national entity×member store is 4.54 TB not 4.5 PB, and the 8.3× was an entity×cells ratio
  rather than a work ratio. Same numbers shipped as the Documentation → **Scoring Engine** sub-tab
  (three figures: the two journeys, the budget, the CPU plan), now the default doc tab, deep-linked
  at `#docs/scoring`. Rebuilt the same day as a narrative: a journey strip plus six step figures
  (network → cells → members/providers/radius → bitsets → score arithmetic → cost → hardware),
  all tied to one real network, replacing the three text-card figures.
- **Worked fixture 2026-12-01 — network 7 (`Test MI Comm`).** The sub-tab now follows this network
  end to end, and it is the intended fixture for S1–S9. Definition: state `mi`, counties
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
- **App shape recorded 2026-12-01** (owner): App → Sections / Data layer / Scoring Engine /
  Optimization Engine, with Adequacy Score · Access Score · Weighted Score as the public score
  names, and the Optimization Engine's search space = Universe with the Roster as incumbent.
  2026-12-01 (same day): PLAN.md restructured around that shape; work items renumbered S#/O#/D#/U#
  (mapping in §6).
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
  intro no longer says `× objective`; it says each network has its own.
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
  building each cell's mask from its own bucket — which also removes those haversines. The fix now
  reproduces the numpy oracle exactly (§4.1 reference path, `scoring.compute_coverage`).
  Regression: `tests/test_specialty_scope.py` — proven to fail against the pre-fix build
  (a family-medicine-only cell scored 100.0 instead of 0.0) and green after. The same entity-level
  gate still shapes the **access** path; see S4.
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
