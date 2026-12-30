# Agent Instructions: Roster Optimizer

**Read `docs/PLAN.md` first** — it is the single plan, organized around the app's own shape:
**Sections · Data layer · Scoring Engine · Optimization Engine** (§1 is the mental model).
**Done:** the real data layer (CMS NPD universe + CMS QHP membership → `data/roster_real.db`),
all five sections (Roster, Networks, Optimization, Healthcare Universe, Documentation), the
Scoring Engine rework **S1–S9** (2026-12-08 — locality, incremental adequacy/access, providers by
reach, disk cache, shared pool, gates, threading; S7b deferred, the C++ bench binary open; the
numpy parity reference retired 2026-12-08 — the native engine is the only scoring implementation),
and the Optimization Engine **O1.1/O1.2 + O2** (2026-12-16 — O1 search mechanics: roster
bookkeeping + the `engine_touchable_entities` upper-bound prefilter; O2 network-scoped search:
the per-network membership optimizer, proposal-then-apply, on the per-network engine model) and
**O3** (2026-12-17–20 — O3.1 cost model + collective objective in `suite.py`; O3.2 greedy
roster-first suite optimizer in `suite_optimizer.py`; O3.3 per-LoB contract recommendation, LOB
tag lifecycle, and the worker-thread suite run with live progress, continuation and re-attach;
collective objective normalized to the 0–100 scale 2026-12-20; `search_mode` default flipped to
`steepest` 2026-12-21), durable proposals (schema v11, 2026-12-23 — finished plans survive a
server restart via the `proposals` table), lazy greedy for Phase 1 (2026-12-23 — swap ranking
dropped, Phase 2 rare), the 2026-12-25 bug sweep ((state, county) pairing end to end, Phase 2
swaps, engine restore), and O4 follow-ons (2026-12-27 — independent `extend_cost` knob,
`tools/calibrate_costs.py`, schema indexes), suite 140. **Next:** **O4** measured gates for
the O1/O3 claims in `engine/bench/` (follow-on tooling shipped; formal bench baselines remain),
data-layer **D3** as due (D1 dropped 2026-12-23 — demo data),
then documentation. S7b stays
deferred behind its triggers; the C++ bench binary stays open. Evidence for the data sources:
`docs/ASSESSMENT_npd_qhp_data_layer.md`; the decision log: `docs/HISTORY.md`. Work IDs are
component-prefixed deliberately: "Phase 1 / Phase 2" in `search.py` mean the optimizer's
add-then-swap **search phases**, not plan phases.

**Product model (locked 2026-11-29; membership + per-LoB clarified 2026-12-10):** the roster is
the payer-level master set of **contracted (entity, LoB) pairs** — the contract unit is (entity,
LoB), not the entity (`entities.lobs` is the held set; per-LoB removal drops one and keeps the
rest; a provider serves patients regardless of network, the LoB contract is the gate). Networks
are arrangements of contracted pieces (geography × specialties × thresholds × objective × target
LOB). **Network membership is chosen, not derived** — the optimizer assigns eligible entities to
each network, driven by that network's objective (narrow vs. broad). Optimization is collective
over two layers — roster moves (add / extend / remove an (entity, LoB) contract; extend = the
cheaper amendment) and membership moves (assign / unassign entity ↔ network) — scored suite-weighted
as the weight-normalized average (Σ suite_weight × score) / Σ suite_weight − costs, on the 0–100 scale.
Per-network scores are the evidence.

**Working app (purity pass 2026-12-02):** the roster table (session `default`) is the
payer's contracted set, and SQLite answers every request. The web UI is split by a dark
top-bar nav (design D, 2026-12-19 — dark canvas, teal accent, light doc paper):
**Roster** = the payer-level master (LOB badges, provider counts, specialties, counties + a
roll-up; `POST /api/set_lobs`, Remove per row). **Networks** = the network definition —
state → county cascade, specialties, radius rule (one global radius / editable radii per
county type — urban / suburban / rural), per-network objective, saved membership and the stored score (`POST /api/save_network`,
`/api/network_membership`, `/api/network_rescore`). **Healthcare Universe** = every entity in
the database, national and un-filtered, searchable and paged, with an **Add** button per row
(`POST /api/add_roster` contracts: tags `commercial` if unset, inserts the roster row).
**Optimization** = live (O2, 2026-12-16; O3, 2026-12-17–20): the per-network membership
optimizer — pick a network, run the scoped search over (roster ∩ target LoB ∩ reach), see the
ordered move plan, then Apply to write membership + rescore (`POST /api/optimize_network`
proposes and writes nothing; `POST /api/apply_network_plan` is the sole writer) — and the suite
optimizer over the whole suite on the collective objective (`POST /api/optimize_suite` runs on a
worker thread with live progress at `GET /api/optimize_suite_progress`, continuation via
`continue_from`, re-attach via `GET /api/optimize_suite_latest`; `POST /api/apply_suite_plan`
is the sole suite writer — one transaction contracts the plan's (entity, LoB) moves, then diffs
each network's membership, rescore after commit). The old shared-roster UI at `dab823e` stays
tabled; O2 uses new `optnet-*` ids.
**Documentation** = Motivations / Demo Agenda / Hardware Stack / Data Layer / Scoring Engine / Search Strategy / Engine Tour / Parallel Sections tabs; the Motivations page (the three founding motivations, added 2026-12-18) is the first page and the default; the Demo Agenda tab (added 2026-12-29) renders `docs/presentation_agenda_2027-01-06.md` client-side from `/assets/demo-agenda`; the three learning pages (Engine Tour, Search Strategy, Parallel Sections) render inline in `#doc-body` via `/api/learn_fragment` (2026-12-27, no longer iframes — the `docs/learning/*.html` files stay the single source of truth and `/assets/*` still serves them standalone); the Engine Tour embeds `docs/learning/engine_tour.html` (the learning tour, beside
`docs/learning/LEARNING_PLAN.md`) at `/assets/engine-tour`, deep-linked `/#docs/tour`; the Search Strategy explainer embeds `docs/learning/search_strategy.html` (steepest-ascent local search) at `/assets/search-strategy`, deep-linked `/#docs/search`; the
county-map figure data is an asset (`docs/assets/geo_figure.json` → `/assets/geo-figure.json`). No LOBs by
design on the Universe page. Nothing is held in memory as a second copy of the tables: no
working roster, no candidate list, no set-asides, no scoring window. The engine users are
`_score_network`, `_optimize_network` and the suite-run worker (all via `_acquire_network_engine`); `_score_network`
builds one per network from SQL and stores the result. It may hold a
small LRU of built engines (plus the scope DataFrames that built them) so repeated rescores skip
load and build — derived state, keyed by database-file birthtime and a fresh county-type read,
dropped when the database is rebuilt or county types change, never authoritative and never
written back. It may also hold a per-network record of the inputs key and roster covered by each
network's `network_entity_service` rows so incremental rescores recompute only the rows of
entities that joined and drop the rows of entities that left; kept rows stay byte-identical and
their membership hash refreshes. A mismatch (rebuild, county-type change, scope/radius edit)
falls back to a full recompute. Service rows are independent per entity, so this is exact.

## Setup
- **Python**: 3.9+ | **Venv**: `.venv/` (pre-created)
- **Activate**: `source .venv/bin/activate`
- **Install deps**: `pip install -e ".[dev]"`

## Commands
- **Run**: `run-optimizer` or `python -m roster_optimizer` (entry point: `src/roster_optimizer/main.py`)
- **CLI**: `--db` (default `data/roster.db`) — everything reads SQLite. The scope is never a
  startup argument: the networks table is the only scope source — the union of the saved
  networks' geography, else an empty scope (`derive_scope_from_networks` in `scope.py`); an
  unrunnable scope exits with a hint. The headless CLI optimizer run is retired — pass `--web`.
  See README for the full option list.
- **Native engine** (only path): requires `engine/native/build/libengine.dylib` (build: `cd engine/native && cmake -B build -G "Unix Makefiles" -DCMAKE_BUILD_TYPE=Release && cmake --build build`).
- **Interactive web UI**: `--web` (default port 8765, `--web-port` to change, `--web-host 0.0.0.0` to serve on LAN). Requires the native engine for network scoring only. Sidebar navigation (Roster / Networks / Optimization / Healthcare Universe / Documentation); contracting with Add/Remove on the Universe and Roster pages; LOB editing on the Roster page (inline pill editor → `POST /api/set_lobs` writes `entities.lobs`); the network editor with the state → county cascade, specialty chips, radius modes and per-network weights; "Score this network now" per network; the per-network membership optimizer (Optimization view: run a scoped plan, then Apply); the universe search (q / state / county / specialty / sort, paged, national); and a status line that reports the in-flight write. Nothing is loaded at boot: the boot line says so.
- **Build the real (national) database — the data layer**: `python tools/build_real_database.py` — streaming NPD + QHP ingest → `data/roster_real.db` (`--db`, `--sources data/sources`, `--qhp-db`, `--limit` for a partial build, `--keep-staging`). Source archives are SHA256-pinned in `data/sources/`; that set's fingerprint is written to `build_info`. National build ≈ 15 min / ~285 MB.
- **Build the dev database (precursor — footnote)**: `python tools/build_database.py` — generates the synthetic dataset in memory and writes `data/roster.db` (`--output`, `--layout se_michigan|national`, `--seed`/`--entities`/`--members` to vary, `--roster` to seed the roster table — which is the
roster the app serves — `--lobs`/`--weights` to seed LOBs or override the stored objective). This is a dev convenience, not part of the project — the data layer is the schema, not the generator.
- **Tests**: `python -m pytest tests/` — 140 tests (schema, roster/LOB round-trips, network scope/service/staleness, county-type radius modes, markup/terminology, docs-page tripwires incl. the Motivations + Demo Agenda + Engine Tour + Search Strategy tabs, search mechanics + touchable prefilter, network-scoped optimization, suite live-progress + continuation/re-attach gates, durable proposals, lazy greedy, live-path suite staleness, bug-sweep regression gates). Standalone gates — run directly, not collected: `tests/test_s3_union_parity.py` (S3 union), `tests/test_s6_disk_cache.py` (S6 disk cache); `tests/test_network_scale.py` is a manual scale script (re-point its network ids before running — PLAN §4.5)
- **Lint**: `ruff check .` (selects: E F W I N UP B SIM; use `--fix --unsafe-fixes`)
- **Type check**: `mypy src/roster_optimizer` (note: `disallow_untyped_defs = false`)

## Repo Layout
Two pillars in one repo — see `README.md` for the full tree:
- **App**: `src/roster_optimizer/` + `engine/native/` (bitset scoring engine, C ABI → libengine) + `engine/bench/` (phase-timing baselines)
- **GPU R&D track**: `gpu/` (three-node plan, phase0 bring-up, reference baselines, diagrams) + `engine/phase1/` (Phase 1 CPU ground-truth reference)

## Architecture
`src/roster_optimizer/` — deterministic two-phase steepest-ascent local search with a configurable mode. No LLM, pure algorithmic.

| File | Purpose |
|---|---|
| `__init__.py` | Exports: `OptimizerConfig`, `RosterOptimizer`, `SearchResult`, `NativeEngine`, `load_all`, `load_weights_from` |
| `__main__.py` | Enables `python -m roster_optimizer` |
| `main.py` | CLI entry point (argparse; `--db`, `--web`, `--web-host`, `--web-port`) — native engine required |
| `config.py` | `OptimizerConfig` dataclass with `__post_init__` validation |
| `database.py` | SQLite loader — `load_all(db)` → `(pool, members, thresholds, initial_roster)`; `load_weights_from(db)` |
| `fast_engine.py` | ctypes bridge to the native C++ engine (`NativeEngine`): `score()`, `score_candidate()`, `distance_score()`, `weighted_score()`, `weighted_score_candidate()`, the `delta_*` wrappers, `set_objective()`, `add()`/`remove()`/`clear()`, `set_aside()`, `roster_entities()`, `aside_entities()`, `cache_stats()`, `touchable_entities()` (O1.2 prefilter), `save()`/`load()` (S6 disk cache) |
| `web_app.py` | Stdlib single-page web UI (`run_web_app`): one `_State` (config + scope) + `HTML` (the whole page as one string) + the request handlers. Every listing is a SQL read at request time; `_score_network`, `_optimize_network` and the suite-run worker are the engine users (via `_acquire_network_engine`); a suite run (`_suite_start_run`) moves the search to a worker thread that streams the plan live (`GET /api/optimize_suite_progress`), continues from a finished plan (`continue_from` grows it from that plan's proposal state), and re-attaches a page load to the last un-applied run (`GET /api/optimize_suite_latest`), while the engine gate keeps the worker the only mutator; `_apply_network_plan` is the sole per-network membership writer and `_apply_suite_plan` the sole suite writer. |
| `schema.py` | The 14 table definitions + `SCHEMA_VERSION`; `create_schema` is additive/migrating |
| `scope.py` | Scope from the networks table (`derive_scope_from_networks`, `empty_scope`, `network_scope_spec`, `scope_hash`) |
| `search.py` | `RosterOptimizer` — two-phase steepest-ascent local search: phase 1 (greedy adds), phase 2 (swaps); `search_mode='steepest'` default (ties break by entity name), `first_improvement` optional; native engine only; touchable upper-bound prefilter (O1.2) + `eligible_entities` network gate (O2) |
| `suite.py` | O3.1 — `CostModel` (contract, extend defaults to 0.5 × contract via an independent `extend_cost` knob clamped to `[0, contract]`, per-network size-penalty λ default off), `contract_cost`, and `collective_objective` = weight-normalized average − costs (0–100 scale) |
| `suite_optimizer.py` | O3.2/O3.3 — `optimize_suite`: steepest-ascent roster-first search over the collective objective; per-(entity, LoB) move set (fresh contract vs cheaper extend), membership re-derived per round via the O2 scoped search; proposal only, engines restored |

## The data layer
The data layer is the database schema — that is all the app knows about data. Fourteen tables (schema v11):
`entities`, `providers`, `members`, `cells`, `weights`, `roster`, `runs`, `build_info`,
`networks`, `network_entities`, `network_scores`, `network_entity_service`, `counties`, `proposals` (durable optimizer proposals — finished plans, inputs fingerprint + status; see below). Nothing else is the
app's source of truth, and the web app keeps no second copy of any of it in memory. The synthetic
generator (`tools/synthetic_data.py`) is a dev-time precursor, not part of the app.

## Data Schema
- **Pool / Roster** (provider-level, grouped by `entity`): `id`, `entity`, `specialty`, `lat`, `lon`, `state`, `effectiveness`, `efficiency` (+ optional `county`, city, location_confidence, claims)
- **Members**: `id`, `state`, `county`, `lat`, `lon`
- **Thresholds** (SQLite `cells` table): one row per `(state, county, specialty)` → `radius_mi` — binary coverage (member covered if any matching provider within distance)
- **County types** (`counties` table, schema v10): one row per `(state, county)` → urban/suburban/rural, from the QHP `county_class` (CMS 5-tier scale validated against ERS RUCC 2023: L,M → urban; I → suburban; R,C → rural). Feeds the network editor's county-type radii; `tools/import_county_types.py` populates it.
- **Weights** (SQLite `weights` table): one row per metric — e.g. efficiency 0.15, effectiveness 0.15. Values in [0, 1], sum < 1.0. Adequacy (coverage) takes the remainder; per network the live objective is `networks.weights` (column keys + `access`), applied when that network is scored.

## Key Patterns
- **Two-phase search**: steepest-ascent local search — Phase 1 adds entities greedily until convergence; Phase 2 swaps entities at fixed roster size. No standalone removals (never improve pure access).
- **Search modes**: `steepest` (default) — steepest-ascent local search: each phase evaluates the whole neighborhood and commits the best improving move; ties break by entity name, so plans are deterministic across restarts. `first_improvement` is an optional variant; Phase 1 candidates arrive delta-sorted, so both modes select identically there — the modes differ only in Phase 2 (swaps).
- **Roster tracking**: the entity-name set is the source of truth; the provider-row DataFrame is materialized from the pool on demand (O1.1, 2026-12-16) instead of a quadratic per-add concat. Entity matching is case-insensitive.
- **Member filtering**: members and thresholds are scope-filtered at load time (`load_all`); the pool stays national — providers are scoped by reach, never geographically (S5).
- **Weighted objectives**: the native engine owns the full weighted formula — `engine_set_objective()` sets the session weights (per tracked metric column + distance_weight), `engine_score_weighted()` / `engine_score_weighted_candidate()` compute it. Columns normalized to 0-100 via pool min/max; the distance objective is radius-normalized — each member contributes max(0, 1 − d/r) against the cell radius r (0-100), no singleton-roster normalization. Running roster metric sums are maintained incrementally on add/remove — a candidate evaluation is a single native call (1.5–4.5 ms end-to-end through the bridge on the five real-data networks — engine/bench/baseline_2026-12-08.txt; the warm OR+popcount core is sub-millisecond). Configured via `OptimizerConfig.metric_weights` + `distance_weight`, the stored `weights` table (build-time default), or per network in the network editor (stored in `networks.weights` and applied when that network is scored). Adequacy is always the remainder: `1.0 - distance_weight - sum(metrics)` — the engine's internal *access* is the public adequacy, and its *distance_weight* is the public access weight.
- **Answer from the tables**: a request reads SQLite and returns. The only in-process objects allowed are config, the scope label, a memo over immutable build-time counts, the warm-engine cache plus the service-row validity record inside `_score_network` (a small LRU of built engines + their scope DataFrames, and a per-network inputs-key record; database-file birthtime and county types are the invalidation signals, so score writes never invalidate them), and the suite-run progress registry (the live moves of one in-flight run; ephemeral derived state, never a table copy, never written back). Finished optimization plans are durable instead: `_optimize_network` and the suite worker record each finished proposal in the `proposals` table (`inputs_hash` over DB identity, contracted roster, network definitions, search params; newest 4 un-applied per kind/network kept), so a page reload or a server restart re-attaches via `GET /api/optimize_suite_latest` / `GET /api/optimize_network_latest`; apply-by-`proposal_id` uses the stored payload and refuses a stale (inputs-moved-on) proposal. The native engine appears only inside `_score_network`, `_optimize_network` and the suite-run worker (all via `_acquire_network_engine`, which gates every caller off the shared engines while a suite run is active — the worker thread is the exempt mutator), which load that network's own rows, score them and write `network_scores`; `_apply_network_plan` is the sole writer of `network_entities`. Do not add a second copy of a table to `_State`.
- **Python 3.9**: Use `from __future__ import annotations` for `X | None`, `list[X]` syntax.
- **Ruff isort**: `scripts` is `known-first-party` alongside `roster_optimizer`.

## Performance Notes
- **Native engine**: current real-data baselines — `engine/bench/baseline_2026-12-08.txt` (five networks: candidate deltas 1.5–4.5 ms end-to-end, add/remove ~0.001–0.010 s, MI statewide build 3.3 s, warm switch 0.0 s). Historical synthetic reference (measured pre-rework): Phase 1 **0.17s**, Phase 1 + 4 swaps **3.8s** on a 3-county × 150-entity market. Build: `cd engine/native && cmake -B build && cmake --build build`.

## GPU R&D Track (sm_89 — read before touching gpu/ or engine/phase1/)
The GPU engine lives in `gpu/` (plan, rules, benches) with its code in `engine/phase1/`. The standing rules are in `gpu/AGENTS.md` — do NOT read them casually and do NOT soften them:
- Compile every `.cu` file with `-arch=sm_89` (RTX 4080 Super, Ada Lovelace); never the Office RTX 5090.
- Native Windows on the Basement PC, no WSL; CMake + Ninja; VS 2022 Build Tools.
- `ncu` elevated (Administrator); `nsys` is not.
- CPU/PyTorch/CUDA parity on shared datasets; log H2D/D2H separately.
Read `gpu/PROJECT_PLAN.md` for the three-node design and Phase 0–5 milestones before writing GPU code.

## Native Engine Notes
- `engine/native/engine.cpp` materializes county-local coverage masks lazily per (entity, cell) into a byte-capped cache; the coverage gate is a squared-chord dot product on build-time unit vectors with an adequacy_reach prune per county (S2, 2026-12-08). No O(members × providers) pass at build.
- Scoring = OR over in-roster bitsets + popcount; through the Python bridge a candidate delta measures 1.5–4.5 ms end-to-end on the five real-data networks (engine/bench/baseline_2026-12-08.txt).
- `engine_score_candidate` / `engine_score_distance_candidate` / `engine_score_weighted_candidate` (Python `score_candidate` / `distance_score_candidate` / `weighted_score_candidate`, plus `delta_*` wrappers) give delta evaluation without any rebuild. There is no `swap_score` — a swap evaluates as remove + add.
- `set_aside(entity, true)` excludes an entity from all scoring — the set-aside state is just a flag, no rebuild. (Library capability: the web app does not expose set-asides — O2's per-network optimizer assigns/unassigns membership directly.)
- The web UI and CLI share the same `NativeEngine` code path (only path — no BallTree fallback).
- C ABI in `engine/native/engine.h` (23 functions): `engine_build` / `engine_free` / `engine_score` / `engine_score_candidate` / `engine_score_distance` / `engine_score_distance_candidate` / `engine_score_weighted` / `engine_score_weighted_candidate` / `engine_set_objective` / `engine_add` / `engine_remove` / `engine_clear_roster` / `engine_set_aside` / `engine_is_in_roster` / `engine_is_aside` / `engine_entity_count` / `engine_cell_count` / `engine_stats` / `engine_distance_stats` / `engine_touchable_entities` / `engine_serialize_size` / `engine_serialize` / `engine_deserialize`.
- Windows: same CMake build, no WSL. The Python bridge (`fast_engine.py`) auto-discovers `libengine.dylib` / `libengine.so` / `engine.dll` under `native/build/`.