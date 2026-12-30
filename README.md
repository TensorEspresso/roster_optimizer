# Roster Optimizer

Deterministic provider roster optimization via two-phase steepest-ascent local search.

Given a pool of candidate contracting entities, a member population, and distance-based access thresholds per county/specialty, find the roster that maximizes member access to adequate care.

This repository is the merged product of two projects:

- **The application** — local web UI that interactively builds a provider roster (`src/roster_optimizer/` + `engine/native/`).
- **The GPU provider access engine R&D track** — a three-node design (MacBook host + RTX 5090 model inference + RTX 4080 Super worker) that benchmarks naive CPU vs. PyTorch vs. custom CUDA access scoring (`gpu/` + `engine/phase1/`).

**Read `docs/PLAN.md`** — the plan: the product model (roster = contracted **(entity, LoB)** pairs; networks arrange those pieces per network objective; membership is **chosen, not derived**; a collective optimizer over roster moves — with add-vs-extend economics — and membership moves), the Scoring Engine record (S1–S9 shipped 2026-12-08) and the Optimization Engine work (O1.1/O1.2 search mechanics + O2 network-scoped search shipped 2026-12-16; **O3 shipped 2026-12-17–20** — cost model + collective objective, greedy roster-first suite optimizer, per-LoB contract recommendation; O1 remainder closed 2026-12-23 — lazy greedy, swap ranking dropped; O4 measured gates remain). The chronological decision log lives in `docs/HISTORY.md`.

The app's native engine is its own C++ bitset engine — county-local coverage masks materialized on demand, delta evaluation per candidate. It tackles the same pairwise-distance problem the GPU track benchmarks, but the two are separate pillars (`docs/PLAN.md` §8).

**New here? Open the Documentation tab in the app** — the **Motivations** sub-tab (the three founding motivations, the first page), the **Hardware Stack** sub-tab (topology + the three machines, with measured timings), the **Data Layer** sub-tab (source pins → builder → the fourteen-table schema with live row counts), and the **Engine Tour** sub-tab — the interactive tour of the native C++ engine from `docs/learning/`, embedded live. Run `--web` and visit `http://<host>:8765/#docs`; `/docs` redirects there, and `/#docs/tour` opens the Engine Tour directly. (The standalone `explainer.html` and `tools/build_explainer.py` were retired 2026-12-01 — the in-app sub-tabs are the single docs surface.)

## Approach

Two-phase steepest-ascent local search on the native C++ engine:

- **Native C++ engine** (only path): county-local coverage bitsets materialized on demand (byte-capped cache), squared-chord coverage gate, adequacy_reach prune — a warm candidate scores in milliseconds. `engine/native/` builds `libengine.dylib` via CMake; Python talks to it through `fast_engine.py` (ctypes); `tools/bench_scoring_engine.py` times every phase per network.

The native engine owns the **full weighted objective** — coverage, distance, and weighted metric columns — as a single formula in C++ (`engine_set_objective` / `engine_score_weighted` / `engine_score_weighted_candidate`). It is the only scoring implementation in the repo. A pure-numpy reference and the parity gates that compared the engine to it were retired 2026-12-08 to keep the codebase simple.

### The web UI

The web UI (`--web`) is a single page with five top-bar sections. **Roster** (default) is the payer-level master: every contracted entity with its line-of-business (LOB) tags, provider counts, specialties and counties, plus a roll-up (entities · providers · counties · specialties · LOBs), an inline LOB pill editor, and Remove per row. **Networks** holds the network definitions: state → county cascade, specialty chips, the radius rule (one global radius, or editable radii per county type — urban / suburban / rural), the per-network objective, saved membership, and the stored score with its staleness flags. **Healthcare Universe** is every entity in the database — national, un-filtered, searchable and paged — with an **Add** button per row that contracts the entity to the payer roster (tags it `commercial` when it carries no LOB). **Optimization** is live: the per-network membership optimizer (O2, 2026-12-16), described below. **Documentation** opens on the **Motivations** page (the three founding motivations, 2026-12-18), then holds the Scoring Engine / Hardware Stack / Data Layer explainers, the **Search Strategy** explainer (steepest-ascent local search — the `docs/learning/` guide, embedded from `/assets/search-strategy`), the interactive **Engine Tour** (the `docs/learning/` tour, embedded from `/assets/engine-tour`), and the **Parallel Sections** guide (how the engine uses the CPU — the `docs/learning/` guide, embedded from `/assets/parallel-sections`), and the **Demo Agenda** tab (the 2027-01-06 presentation agenda, rendered in-app from `/assets/demo-agenda`).

The Optimization section is **live** (O2 shipped 2026-12-16; O3 shipped 2026-12-17–20): the per-network membership optimizer — pick a network, run the scoped search over (roster ∩ target LoB ∩ reach), see the ordered move plan, then Apply to write membership and rescore — and the suite optimizer, which runs the collective objective over the whole suite on a worker thread with live progress, continuation and re-attach, then Apply contracts the plan's (entity, LoB) moves and sets each network's membership. Running a plan is a read-only proposal until you Apply (`POST /api/optimize_network`, `POST /api/apply_network_plan`; `POST /api/optimize_suite`, `POST /api/apply_suite_plan`). The old shared-roster Optimization UI (tabled 2026-12-02) stays removed; it lived at commit `dab823e` (`git show dab823e:src/roster_optimizer/web_app.py`), and O2's view uses new `optnet-*` ids rather than restoring it.

A network is scored on its own terms: `/api/network_rescore` loads that network's geography, specialty scope and radius rule from the tables, builds its `NativeEngine` (or reuses a cached one), and stores the result in `network_scores` with a membership hash. The stored score is reused until the membership, the radius rule or the objective changes — the UI says which of the three moved. A small LRU keeps built engines warm so repeated rescores skip load and build — derived state keyed by database-file birthtime and a fresh county-type read, dropped on rebuild or a county-type change; the app otherwise boots with no frames loaded, and the listing pages are SQL reads answered per request.

The optimizer search (two-phase steepest-ascent local search: greedy additions, then
fixed-roster-size swaps; `search_mode='steepest'` default, `first_improvement` optional)
lives in `search.py` as a library. The web UI runs it from the Optimization view — the
per-network membership optimizer (O2) and the suite optimizer (O3.1–O3.3, in `suite.py` and
`suite_optimizer.py`). The headless CLI run that drove it is retired.

## Install

```bash
python -m venv .venv && source .venv/bin/activate
pip install -e ".[dev]"
```

Requires Python 3.9+. Venv (`.venv/`) is pre-configured in the repo.

Build the native C++ engine (required — the web UI runs on it):

```bash
cd engine/native
cmake -B build -G "Unix Makefiles" -DCMAKE_BUILD_TYPE=Release
cmake --build build
```

On Windows the same steps work with `cmake -B build -G "Visual Studio 17 2022" -A x64` (no WSL needed). A `Dockerfile`-free, CMake-only build keeps the toolchain boring.

## Usage

**The data layer is the database schema.** The web UI and the engine consume one SQLite store —
`data/roster_real.db` in production (`--db` overrides; the parser default `data/roster.db` is the precursor
build) — fourteen tables — through `database.load_*` and the schema in `schema.py`. No data files, no CSVs, no
JSON, no ingestion step in the runtime path.

### Build the dev database (precursor)

```bash
python tools/build_database.py                 # → data/roster.db
```

A dev-time precondition — not part of the project. See [Precursor](#precursor--the-dataset-footnote) in Data
for the full footnote; the build is idempotent and fingerprints what it wrote into `build_info`.

### Run

```bash
run-optimizer --web                      # interactive web UI → http://127.0.0.1:8765/
```

The data flag is `--db` (default `data/roster.db`; production runs pass `--db data/roster_real.db`). Scope is never a startup argument: the
networks table is the only scope source — the run takes the union of the saved networks'
geography, otherwise an empty scope.

Interactive web UI:

```bash
run-optimizer --web
# → http://127.0.0.1:8765/
```

The page is the single-page UI described under [The web UI](#the-web-ui): five top-bar sections
and no app-wide geography picker — scope follows the networks table, and saving or deleting a
network re-labels the listings live. `tests/test_database.py` verifies that the built DB matches
the generated dataset, and that rebuilds are idempotent.

### CLI Options

| Option | Description |
|---|---|
| `--db` | SQLite database (default: `data/roster.db`) |
| `--web` | Launch the local web UI (required; the headless CLI run is retired) |
| `--web-host` | Bind host (default: `127.0.0.1`; use `0.0.0.0` for LAN/Tailscale) |
| `--web-port` | Web UI port (default: 8765) |

## The data layer

### The schema

Everything the app knows about data is these tables — `entities`, `providers`, `members`, `cells`, `counties`, `weights`,
`roster`, `runs`, `build_info`, `networks`, `network_entities`, `network_scores`, `network_entity_service`, `proposals`. Nothing else is the app's source of truth. Entities carry a `lobs` column — a JSON array of their contracted lines of business (e.g. `["commercial"]`). The roster table (session `default`) holds the payer's contracted entities, and the Roster page renders that table with LOB badges — it is the roster, not a copy of it.

**Pool / Roster** — provider-level data with entity grouping:
- Required: `id`, `entity`, `specialty`, `lat`, `lon`, `state`, `effectiveness`, `efficiency`
- Optional: `county`, `city`, `location_confidence`, claims volume/amount columns

**Members** — member locations:
- Required: `id`, `state`, `county`, `lat`, `lon`

**Thresholds** — the `cells` table, one row per (state, county, specialty):
`radius_mi`. The app re-derives the nested `{state: {county: {specialty: radius}}}` mapping
from the table at load time.

Binary coverage (adequacy): member is covered if **any** provider of matching specialty is within the distance threshold.

**Objectives** — the weighted objective is owned by the native engine: `adequacy` (coverage), `access` (the radius-normalized graded distance — the engine still calls it *distance*) and any column metric (`efficiency`, `effectiveness`, …). Adequacy gets the remainder weight: `1.0 - access - sum(column weights)`. The `access` objective is radius-normalized: per (county, specialty) cell with radius r, each member contributes `max(0, 1 − d/r)`, where d is the member's minimum distance to the nearest roster provider of that specialty (capped at r); the cell is 100 × the mean contribution, the scalar the mean across scored cells — access only improves inside the adequacy radius, and there is no singleton-roster normalization. It is set per network in the network editor's weights fields; the objective belongs to the network being scored and adequacy takes the remainder. The engine field and state key still carry the historical name *distance*. Column metrics are normalized
to 0-100 using pool min/max — per-entity sums and pool min/max are build-time data; the session
weights are set via `engine_set_objective` (O(1), no recompute). The engine maintains running
roster metric sums incrementally on add/remove, so a candidate evaluation is a single native
call — 1.5–4.5 ms end-to-end through the Python bridge on the five real-data networks
(`engine/bench/baseline_2026-12-08.txt`); the warm OR+popcount core is sub-millisecond. The
`weights` table stores the build-time default (sum < 1.0); each network carries its own objective
in `networks.weights` (column-metric keys + `access`), applied when that network is scored. The
native engine is the only scoring implementation.

### Precursor — the dataset (footnote)

A dataset must exist for the DB to be built — the one thing that is not part of the project. In this repo it is
the synthetic generator (`tools/synthetic_data.py` → `tools/build_database.py`) — seeded, deterministic, in
memory — producing the synthetic nationwide market (12 states × ~20 counties, 11 specialties): 14,000 entities,
140,583 providers, 80,000 members, 2,442 cells. The SE-Michigan demo (3 counties × 11 specialties, 150 entities /
1,488 providers / 1,000 members / 33 cells) remains available via `--layout se_michigan`. It is a dev-time convenience: never read at runtime, never the app's source of truth —
the schema is. Swapping in real data means replacing the generator and rebuilding; nothing in the app changes.

The build is idempotent (drop + recreate) and fingerprints what it wrote into `build_info`. Vary the dataset
with `--seed` (default 42) / `--entities` / `--members`; override the default objective weights with `--weights`
(e.g. `--weights '{"efficiency": 0.3, "effectiveness": 0.2}'`);
seed the roster table with `--roster` (e.g.
`--roster entity_000_macomb_family_practice,entity_001_oakland_family_practice`) and tag LOBs with `--lobs` (e.g.
`--lobs entity_000_macomb_family_practice:commercial,entity_001_oakland_family_practice:commercial|medicare`).
The roster table is the roster: the Roster page and every count read it, so a dev build that
seeds it starts the app with those entities contracted.

The original Michigan reference data (`mi_market_data.csv`, `MedicareSampleCensus2023Q4.csv`,
`mi_members_sample.csv`, `thresholds.json`) is gitignored and not wired into the
build — the synthetic dataset is the dev/test data. Re-add an ingestion path when
real data is sourced (it needs a format decision, not a CSV shortcut).

## Performance

### Synthetic market (1,488 providers, 150 entities, 1000 members, 33 thresholds — SE-Michigan layout)

Measured before the S1–S9 engine rework (2026-12-08); kept as the reference scale comparison. Current real-data numbers live in `engine/bench/baseline_2026-12-08.txt`.

| Scoring path | Phase 1 | Phase 1+2 (swaps) |
|---|---|---|
| Native C++ engine | **0.17s** | **3.8s** |

The native engine is the only scoring implementation. The numpy reference and its parity gates were retired 2026-12-08.

Score = mean coverage % across all (county, specialty) thresholds.

### Real data benchmarks (MI market, 10K members, 100 thresholds) — historical

These rows were measured in the BallTree era (real MI data, not in this repo). The native engine supersedes the path that produced them.

| Pool filter | Entities | Score | Time |
|---|---|---|---|
| 20+ providers | 479 | 95.33% | 116s (2 rounds) |
| 5+ providers | 2,122 | — | ~28 min/round |

## Weighted Objectives

Combine the graded access score with provider metrics via the `weights` table (the schema's one table for this — see The data layer).
Column metrics are normalized to 0-100 using pool min/max, then combined as a weighted sum. **Adequacy is
implicit — it takes the remainder: `1.0 − access − sum(column weights)`.** Override the default stored weights via the precursor's
build flag (e.g. `python tools/build_database.py --weights '{"efficiency": 0.3, "effectiveness": 0.2}'`) —
that flag is a dev convenience, not a runtime input. Each network carries its own objective in `networks.weights`, applied when that network is scored.

The objective becomes: `0.4 · adequacy + 0.3 · access + 0.15 · efficiency + 0.15 · effectiveness` (adequacy takes the remaining weight; the engine's internal names still say *access* for the remainder and *distance* for the graded term).

Available columns depend on your pool data — typically `effectiveness` and `efficiency` (1-5 scale).

For programmatic use (native engine + web UI):

```python
from roster_optimizer import RosterOptimizer, OptimizerConfig, NativeEngine

config = OptimizerConfig(metric_weights={"efficiency": 0.3})
engine = NativeEngine(members, pool, thresholds)
optimizer = RosterOptimizer(pool, members, thresholds, initial_roster, config, native=engine)
result = optimizer.optimize()
```

## Project Structure

```
roster_optimizer/
├── src/roster_optimizer/     # Package
│   ├── config.py              # OptimizerConfig dataclass + validation
│   ├── schema.py              # SQLite schema + DDL (14 tables incl. counties/networks/scores/service/proposals)
│   ├── scope.py               # Scope derived from the networks table (no CLI geography input)
│   ├── database.py            # SQLite loader — the canonical tuple
│   ├── search.py               # Two-phase steepest-ascent local search (native engine only)
│   ├── fast_engine.py         # ctypes bridge to the native C++ engine
│   ├── suite.py                # O3.1 cost model + collective objective (weight-normalized average − costs)
│   ├── suite_optimizer.py      # O3.2/O3.3 greedy roster-first suite optimizer (per-(entity, LoB) moves)
│   ├── web_app.py             # Stdlib single-page web UI (SQL-backed handlers, per-network + suite scoring)
│   └── main.py                # CLI entry point
├── engine/                    # All native C++ code
│   ├── native/                # App scoring engine (C ABI) — libengine
│   │   ├── engine.h           # C ABI: engine_build / engine_score / engine_add / ...
│   │   ├── engine.cpp         # County-local bitset masks + OR/popcount scoring (1,531 lines)
│   │   └── CMakeLists.txt     # SHARED lib, C++17, -O3
│   ├── bench/                 # Performance baselines (baseline_2026-12-08.txt; baseline_store.py)
│   └── phase1/                # Phase 1 ground-truth CPU reference (GPU track)
│       ├── cpu_reference.cpp  # Pairwise-distance harness: synthetic gen + heuristic rules
│       └── CMakeLists.txt     # provider_access executable
├── gpu/                       # GPU three-node R&D track (see gpu/PROJECT_PLAN.md)
│   ├── PROJECT_PLAN.md        # Three-node design: MacBook host + 5090 inference + 4080S worker
│   ├── AGENTS.md              # sm_89 build rules (native Windows, no WSL)
│   ├── bench/                 # Phase 0 bring-up checklist + reference baselines
│   └── docs/                  # Architecture diagrams (mental-model, single-vs-distributed, what-it-looks-like)
├── data/                      # the dataset — lives in SQLite only
│   ├── thresholds_se_mi.json  # legacy real-market radius reference (unwired)
│   └── roster_real.db        # gitignored build artifact — the SQLite store (production); roster.db is the precursor build
├── docs/                      # PLAN.md — the plan; HISTORY.md — the decision log; UX_PLAN / ASSESSMENT / AUDIT / network_report — records; assets/ — in-app doc assets; learning/ — the engine learning plan + interactive tour (served in-app at /#docs/tour)
├── scripts/
│   ├── reset_app_state.py     # Dev helper: clone the DB, reset roster/network tables
│   └── serve_lan.sh           # Serve the web UI over LAN/Tailscale (0.0.0.0:8797; launchd/cron keepalive)
├── tools/
│   ├── synthetic_data.py     # Precursor: seeded in-memory synthetic dataset generator (dev only)
│   ├── build_database.py     # Precursor: builds data/roster.db from the generator (drop + recreate)
│   ├── build_real_database.py # National builder: CMS NPD + QHP → data/roster_real.db
│   ├── import_county_types.py # Populates counties (urban/suburban/rural from QHP countyclass)
│   └── bench_scoring_engine.py # Engine phase-timing bench (writes the engine/bench baselines)
└── tests/                     # 25 files, 140 tests — schema, roster/LOB, network scope/service/staleness, engine gates, markup/terminology, suite objective + suite optimizer
```

## Development

```bash
ruff check .                   # Lint (use --fix --unsafe-fixes)
mypy src/roster_optimizer     # Type check (disallow_untyped_defs = false)
python -m pytest tests/       # 140 tests — schema, roster/LOB, network scope/service/staleness, engine gates, markup/terminology, suite objective + suite optimizer
```

## License

MIT
