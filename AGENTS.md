# Agent Instructions: Roster Optimizer

**Read `docs/PLAN.md` first** — it is the single consolidated plan, organized as of 2026-12-01
around the app's own shape: **Sections · Data layer · Scoring Engine · Optimization Engine**
(§1 is the mental model). **Done:** the real data layer (CMS NPD universe + CMS QHP membership →
`data/roster_real.db`) and all five sections (Roster, Networks, Optimization, Healthcare Universe,
Documentation) — national un-scoped universe search, state→county filter cascade, roster
add/remove round-trips verified. **Next:** Scoring Engine items **S1–S9** (baseline + the
adequacy/access rename, network scope spec, locality, incremental adequacy + access, providers by
reach, cache/retrigger, per-network views, gates, then threading) and Optimization Engine items
**O1–O4** (search mechanics → network-scoped search → collective objective with extension
economics). Data-layer items are **D1–D4**. Evidence for the data sources:
`docs/ASSESSMENT_npd_qhp_data_layer.md`. Work IDs are component-prefixed deliberately:
"Phase 1 / Phase 2" in `search.py` and `main.py` mean the optimizer's add-then-swap **search
phases**, not plan phases.

**Product model (locked 2026-11-29):** the roster is the payer-level master set of
contracted entities (each with a *set* of lines of business — the `lobs` column,
JSON array on `entities`). Networks are derived
from the roster (geography × specialties × thresholds × objective × target LOB).
Optimization is done at the roster level — suite-weighted across the network suite,
with two action economics (add entity = new contract; extend entity = amendment).
Per-network breakdowns are evidence, not the optimized quantity.

**Working app (purity pass 2026-12-02):** the roster table (session `default`) is the
payer's contracted set, and SQLite answers every request. The web UI is split by sidebar:
**Roster** = the payer-level master (LOB badges, provider counts, specialties, counties + a
roll-up; `POST /api/set_lobs`, Remove per row). **Networks** = the network definition —
state → county cascade, specialties, radius rule (one global radius / editable radii per
county type — urban / suburban / rural), per-network objective, saved membership and the stored score (`POST /api/save_network`,
`/api/network_membership`, `/api/network_rescore`). **Healthcare Universe** = every entity in
the database, national and un-filtered, searchable and paged, with an **Add** button per row
(`POST /api/add_roster` contracts: tags `commercial` if unset, inserts the roster row).
**Optimization** = under construction: the sidebar entry carries a `soon` badge, the view says
so, and it has no open endpoints — its view, wiring and the in-process engine it drove
live at commit `dab823e`: `git show dab823e:src/roster_optimizer/web_app.py`.
**Documentation** = Scoring Engine / Hardware Stack / Data Layer tabs; the county-map figure
data is an asset (`docs/assets/geo_figure.json` → `/assets/geo-figure.json`). No LOBs by
design on the Universe page. Nothing is held in memory as a second copy of the tables: no
working roster, no candidate list, no set-asides, no scoring window. The only engine user is
`_score_network`, which builds one per network from SQL and stores the result. It may hold a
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
  networks' geography, else an empty scope (`derive_scope_from_networks` in `scope.py`).
  A large scope is refused unless `--force-scope` is passed
  (`estimate_build_work` vs `SCOPE_WORK_BUDGET`). See README for the full option list.
- **Native engine** (only path): requires `engine/native/build/libengine.dylib` (build: `cd engine/native && cmake -B build -G "Unix Makefiles" -DCMAKE_BUILD_TYPE=Release && cmake --build build`).
- **Interactive web UI**: `--web` (default port 8765, `--web-port` to change, `--web-host 0.0.0.0` to serve on LAN). Requires the native engine for network scoring only. Sidebar navigation (Roster / Networks / Optimization / Healthcare Universe / Documentation); contracting with Add/Remove on the Universe and Roster pages; LOB editing on the Roster page (inline pill editor → `POST /api/set_lobs` writes `entities.lobs`); the network editor with the state → county cascade, specialty chips, radius modes and per-network weights; "Score this network now" per network; the universe search (q / state / county / specialty / sort, paged, national); and a status line that reports the in-flight write. Nothing is loaded at boot: the boot line says so.
- **Build the real (national) database — the data layer**: `python tools/build_real_database.py` — streaming NPD + QHP ingest → `data/roster_real.db` (`--db`, `--sources data/sources`, `--qhp-db`, `--limit` for a partial build, `--keep-staging`). Source archives are SHA256-pinned in `data/sources/`; that set's fingerprint is written to `build_info`. National build ≈ 15 min / 242 MB.
- **Build the dev database (precursor — footnote)**: `python tools/build_database.py` — generates the synthetic dataset in memory and writes `data/roster.db` (`--seed`/`--entities`/`--members` to vary, `--roster` to seed the roster table — which is the
roster the app serves — `--weights '{"efficiency": 0.3}'` to override the stored objective). This is a dev convenience, not part of the project — the data layer is the schema, not the generator.
- **Entity size filters**: `--min-entity-size 20 --max-entity-size 500` to bound search space
- **Parity test**: `python tests/test_native_parity.py` — native engine vs pure-numpy reference (expect diff < 0.5 pt)
- **Lint**: `ruff check .` (selects: E F W I N UP B SIM; use `--fix --unsafe-fixes`)
- **Type check**: `mypy src/roster_optimizer` (note: `disallow_untyped_defs = false`)

## Repo Layout
Two pillars in one repo — see `README.md` for the full tree:
- **App**: `src/roster_optimizer/` + `engine/native/` (bitset scoring engine, C ABI → libengine)
- **GPU R&D track**: `gpu/` (three-node plan, phase0 bring-up, reference baselines, diagrams) + `engine/phase1/` (Phase 1 CPU ground-truth reference)

## Architecture
`src/roster_optimizer/` — deterministic two-phase local search with configurable strategy. No LLM, pure algorithmic.

| File | Purpose |
|---|---|
| `__init__.py` | Exports: `OptimizerConfig`, `RosterOptimizer`, `SearchResult`, `NativeEngine`, `access_score`, `distance_score`, `compute_coverage`, `weighted_score`, `load_*` |
| `__main__.py` | Enables `python -m roster_optimizer` |
| `main.py` | CLI entry point (argparse; `--web`, `--quick`) — native engine required |
| `config.py` | `OptimizerConfig` dataclass with `__post_init__` validation |
| `database.py` | SQLite loader — `load_all(db)` → `(pool, members, thresholds, initial_roster)`; `load_weights_from(db)` |
| `scoring.py` | numpy PARITY REFERENCE — coverage + distance + access + weighted combine (`access_score`, `distance_score`, `compute_coverage`, `weighted_score`, `normalize_to_100`, `miles_to_radians`). The native engine owns the authoritative formula. |
| `fast_engine.py` | ctypes bridge to the native C++ engine (`NativeEngine`): `score()`, `score_candidate()`, `distance_score()`, `weighted_score()`, `weighted_score_candidate()`, `set_objective()`, `set_aside()`, `roster_entities()`, `aside_entities()` |
| `web_app.py` | Stdlib single-page web UI (`run_web_app`): one `_State` (config + scope) + `HTML` (the whole page as one string) + the request handlers. Every listing is a SQL read at request time; `_score_network` is the only engine user. |
| `schema.py` | The 13 table definitions + `SCHEMA_VERSION`; `create_schema` is additive/migrating |
| `scope.py` | Scope from the networks table (`derive_scope_from_networks`, `empty_scope`, `estimate_build_work`) |
| `search.py` | `RosterOptimizer` — phase 1 (greedy adds), phase 2 (swaps), first-improvement or steepest ascent, native engine only |

## The data layer
The data layer is the database schema — that is all the app knows about data. Thirteen tables:
`entities`, `providers`, `members`, `cells`, `weights`, `roster`, `runs`, `build_info`,
`networks`, `network_entities`, `network_scores`, `network_entity_service`, `counties`. Nothing else is the
app's source of truth, and the web app keeps no second copy of any of it in memory. The synthetic
generator (`tools/synthetic_data.py`) is a dev-time precursor, not part of the app.

## Data Schema
- **Pool / Roster** (provider-level, grouped by `entity`): `id`, `entity`, `specialty`, `lat`, `lon`, `state`, `effectiveness`, `efficiency` (+ optional `county`, city, location_confidence, claims)
- **Members**: `id`, `state`, `county`, `lat`, `lon`
- **Thresholds** (SQLite `cells` table): one row per `(state, county, specialty)` → `radius_mi` — binary coverage (member covered if any matching provider within distance)
- **County types** (`counties` table, schema v10): one row per `(state, county)` → urban/suburban/rural, from the QHP `county_class` (CMS 5-tier scale validated against ERS RUCC 2023: L,M → urban; I → suburban; R,C → rural). Feeds the network editor's county-type radii; `tools/import_county_types.py` populates it.
- **Weights** (SQLite `weights` table): one row per metric — e.g. efficiency 0.15, effectiveness 0.15. Values in [0, 1], sum < 1.0. access gets remaining weight.

## Key Patterns
- **Two-phase search**: Phase 1 adds entities greedily until convergence. Phase 2 swaps entities at fixed roster size. No standalone removals (never improve pure access).
- **Search modes**: `first_improvement` (default) accepts first improving candidate. `steepest` evaluates all, picks best. First-improvement is faster due to ranked candidate order.
- **Roster tracking**: Roster maintained as a live DataFrame (append on add, filter on remove) instead of reconstructing from entity set. Eliminates `entity_map` pre-computation.
- **Member filtering**: Members outside the service area defined by thresholds are filtered out before optimization, reducing query scope.
- **numpy reference coverage**: per-cell haversine + min-over-providers in `scoring.py`. Used by the parity test and the demo; shares no code with the native engine.
- **Weighted objectives**: the native engine owns the full weighted formula — `engine_set_objective()` sets the session weights (per tracked metric column + distance_weight), `engine_score_weighted()` / `engine_score_weighted_candidate()` compute it. Columns normalized to 0-100 via pool min/max; the distance objective is radius-normalized — each member contributes max(0, 1 − d/r) against the cell radius r (0-100), no singleton-roster normalization. Running roster metric sums are maintained incrementally on add/remove — a candidate evaluation is a single native call (1.7–13.6 ms per candidate on state-scale networks — engine/bench/baseline_2026-12-08.txt; warm mask OR+popcount is sub-millisecond). The numpy `weighted_score()` in `scoring.py` is the parity reference only. Configured via `OptimizerConfig.metric_weights` + `distance_weight`, the stored `weights` table (build-time default), or per network in the network editor (stored in `networks.weights` and applied when that network is scored). Access is always the remainder: `1.0 - distance_weight - sum(metrics)`.
- **Answer from the tables**: a request reads SQLite and returns. The only in-process objects allowed are config, the scope label, a memo over immutable build-time counts, and the warm-engine cache plus the service-row validity record inside `_score_network` (a small LRU of built engines + their scope DataFrames, and a per-network inputs-key record; database-file birthtime and county types are the invalidation signals, so score writes never invalidate them). The native engine appears only inside `_score_network`, which loads that network's own rows, scores them and writes `network_scores`. Do not add a second copy of a table to `_State`.
- **Python 3.9**: Use `from __future__ import annotations` for `X | None`, `list[X]` syntax.
- **Ruff isort**: `scripts` is `known-first-party` alongside `roster_optimizer`.

## Performance Notes
- **Native engine**: synthetic market 3 counties × 150 entities — Phase 1 **0.17s**; full Phase 1 + 4 swaps **3.8s**. Per-candidate scoring: ~microseconds (OR + popcount). Build: `cd engine/native && cmake -B build && cmake --build build`.
- **numpy reference**: ~0.06s per full-pool `access_score` on the synthetic market (vs ~0.1ms native). Parity check: `python tests/test_native_parity.py` — native vs numpy reference on identical 5-entity rosters (expect < 0.5 pt diff).

## GPU R&D Track (sm_89 — read before touching gpu/ or engine/phase1/)
The GPU engine lives in `gpu/` (plan, rules, benches) with its code in `engine/phase1/`. The standing rules are in `gpu/AGENTS.md` — do NOT read them casually and do NOT soften them:
- Compile every `.cu` file with `-arch=sm_89` (RTX 4080 Super, Ada Lovelace); never the Office RTX 5090.
- Native Windows on the Basement PC, no WSL; CMake + Ninja; VS 2022 Build Tools.
- `ncu` elevated (Administrator); `nsys` is not.
- CPU/PyTorch/CUDA parity on shared datasets; log H2D/D2H separately.
Read `gpu/PROJECT_PLAN.md` for the three-node design and Phase 0–5 milestones before writing GPU code.

## Native Engine Notes
- `engine/native/engine.cpp` materializes county-local coverage masks lazily per (entity, cell) into a byte-capped cache; the coverage gate is a squared-chord dot product on build-time unit vectors with an adequacy_reach prune per county (S2, 2026-12-08). No O(members × providers) pass at build.
- Scoring = OR over in-roster bitsets + popcount — microseconds per candidate.
- `engine_score_candidate` / `swap_score` (via Python `score_candidate`/`swap_score`) give delta evaluation without any rebuild.
- `set_aside(entity, true)` excludes an entity from all scoring — the set-aside state is just a flag, no rebuild. (Library capability: the web app stopped exposing set-asides when the Optimization section was tabled.)
- The web UI and CLI share the same `NativeEngine` code path (only path — no BallTree fallback).
- C ABI in `engine/native/engine.h`: `engine_build` / `engine_free` / `engine_score` / `engine_score_candidate` / `engine_add` / `engine_remove` / `engine_clear_roster` / `engine_set_aside` / `engine_is_in_roster` / `engine_is_aside` / `engine_entity_count` / `engine_cell_count`.
- Windows: same CMake build, no WSL. The Python bridge (`fast_engine.py`) auto-discovers `libengine.dylib` / `libengine.so` / `engine.dll` under `native/build/`.
