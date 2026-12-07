"""CLI entry point for the roster optimizer."""

from __future__ import annotations

import argparse
import json
import sqlite3
from contextlib import closing
from pathlib import Path

from .config import OptimizerConfig
from .database import load_all, load_payer_roster, load_weights_from
from .fast_engine import NativeEngine
from .scope import derive_scope_from_networks, empty_scope, estimate_build_work
from .search import RosterOptimizer

# Build-work ceiling for an auto-derived scope, in coverage haversine tests.
# Measured: 1.40e9 tests -> 47 s build (Michigan), so ~3e7 tests/s; 6e9 keeps the
# worst expected start under ~4 minutes on this machine.
SCOPE_WORK_BUDGET = 6_000_000_000


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Provider roster optimizer — two-phase local search"
    )
    parser.add_argument("--db", type=Path, default=Path("data/roster.db"),
                        help="SQLite database built by tools/build_database.py (default: data/roster.db)")
    parser.add_argument("--output", type=Path, default=None, help="Output JSON path (default: stdout)")
    parser.add_argument("--max-rounds", type=int, default=100, help="Max rounds per phase")
    parser.add_argument("--patience", type=int, default=5, help="Patience for early stopping")
    parser.add_argument("--enable-swaps", action="store_true", help="Enable Phase 2 swap refinement")
    parser.add_argument("--swap-only", action="store_true", help="Skip Phase 1, only do swaps")
    parser.add_argument("--time-budget", type=float, default=None, help="Time budget in seconds")
    parser.add_argument("--convergence", type=float, default=0.0, help="Convergence threshold (0-1)")
    parser.add_argument("--verbosity", type=int, choices=[0, 1, 2], default=1, help="Verbosity level")
    parser.add_argument("--min-entity-size", type=int, default=None, help="Min providers per entity (filters pool)")
    parser.add_argument("--max-entity-size", type=int, default=None, help="Max providers per entity (filters pool)")
    parser.add_argument("--search-mode", choices=["steepest", "first-improvement"], default="first-improvement",
                        help="Search strategy (default: first-improvement)")
    parser.add_argument("--distance-weight", type=float, default=0.0,
                        help="Weight for the county-scoped mean-distance objective (0 = off; access gets remainder)")
    parser.add_argument("--quick", action="store_true", help="Quick test mode (10 rounds, no swaps)")
    parser.add_argument("--force-scope", action="store_true",
                        help="Start even if the derived scope's estimated build work exceeds the budget")
    parser.add_argument("--web", action="store_true", help="Launch the local web UI instead of a CLI run")
    parser.add_argument("--web-host", type=str, default="127.0.0.1",
                        help="Web UI bind host (default 127.0.0.1; use 0.0.0.0 to serve over LAN/Tailscale)")
    parser.add_argument("--web-port", type=int, default=8765, help="Web UI port (default 8765)")

    args = parser.parse_args()

    if not args.db.exists():
        parser.error(
            f"Database not found: {args.db} — build it first:\n"
            "  python tools/build_database.py --output data/roster.db"
        )

    # Quick mode overrides
    if args.quick:
        args.max_rounds = 10
        args.patience = 3
        args.enable_swaps = False

    # The app takes no geography as a startup input: the networks table is the
    # only scope source and defines the universe the optimizer must see. A
    # launch scope was a silent data truncation (SE Michigan dropped network 7's
    # Washtenaw providers and network 8's entire Indiana geography). With no
    # networks saved the app boots into an empty scope, not a guessed geography.
    with closing(sqlite3.connect(args.db)) as con:
        con.row_factory = sqlite3.Row
        scope = derive_scope_from_networks(con)
        scope_source = "saved networks"
        if scope is None:
            scope, scope_source = empty_scope(), "no networks saved yet"
        if not scope["enabled"]:
            parser.exit(1, f"Scope '{scope['id']}' is not runnable yet: {scope['description']}\n")
        work = estimate_build_work(con, scope)
        if work["coverage_haversine_pairs"] > SCOPE_WORK_BUDGET and not args.force_scope:
            parser.exit(1, (
                f"Scope '{scope['label']}' estimates {work['coverage_haversine_pairs']:,} haversine tests "
                f"to build (budget {SCOPE_WORK_BUDGET:,}): {work['providers']:,} providers, "
                f"{work['members']:,} members, {work['cells']:,} cells.\n"
                "Narrow a network's geography, or pass --force-scope to start anyway.\n"))
    print(f"Scope: {scope['label']} (from {scope_source})")

    if args.web:
        # Nothing is loaded for the web UI: every listing is a SQLite read served
        # on demand, and a network scores against its own data load.
        from .web_app import run_web_app
        weights = load_weights_from(args.db)
        run_web_app(None, None, {}, weights, args.web_host, args.web_port,
                    distance_weight=args.distance_weight,
                    db_path=args.db, scope=scope,
                    payer_roster=load_payer_roster(args.db))
        return

    print("Loading data...")
    pool, members, thresholds, initial_roster = load_all(args.db, scope=scope)
    print(f"  Geography: {scope['label']} ({scope['description']})")
    weights = load_weights_from(args.db)
    if len(weights) > 0:
        print(f"  Weights: {weights}")

   # Filter pool to entities with min N providers
    if args.min_entity_size is not None and len(pool) > 0:
        entity_sizes = pool.groupby("entity").size()
        qualifying = set(entity_sizes[entity_sizes >= args.min_entity_size].index)
        # Preserve initial_roster entities
        if len(initial_roster) > 0:
            initial_entities = set(initial_roster["entity"].unique())
            qualifying |= initial_entities
        before = len(pool)
        pool = pool[pool["entity"].isin(qualifying)].reset_index(drop=True)
        initial_roster = initial_roster[initial_roster["entity"].isin(qualifying)].reset_index(drop=True)
        print(f"  Filtered pool: {before} -> {len(pool)} providers ({pool['entity'].nunique()} entities with >= {args.min_entity_size} providers)")

    # Filter pool to entities with max N providers
    if args.max_entity_size is not None:
        entity_sizes = pool.groupby("entity").size()
        qualifying = set(entity_sizes[entity_sizes <= args.max_entity_size].index)
        # Preserve initial_roster entities
        if len(initial_roster) > 0:
            initial_entities = set(initial_roster["entity"].unique())
            qualifying |= initial_entities
        before = len(pool)
        pool = pool[pool["entity"].isin(qualifying)].reset_index(drop=True)
        initial_roster = initial_roster[initial_roster["entity"].isin(qualifying)].reset_index(drop=True)
        print(f"  Filtered pool: {before} -> {len(pool)} providers ({pool['entity'].nunique()} entities with <= {args.max_entity_size} providers)")

    config = OptimizerConfig(
        max_rounds=args.max_rounds,
        patience=args.patience,
        enable_swaps=args.enable_swaps,
        swap_only=args.swap_only,
        time_budget=args.time_budget,
        convergence_threshold=args.convergence,
        verbosity=args.verbosity,
        search_mode=args.search_mode.replace("-", "_"),
        metric_weights=weights,
        distance_weight=args.distance_weight,
    )

    try:
        native = NativeEngine(members, pool, thresholds)
        print(f"  Native engine: {native}")
    except Exception as e:
        parser.exit(1, f"Native engine required: {e}\nBuild it first: cd engine/native && cmake -B build && cmake --build build\n")

    optimizer = RosterOptimizer(pool, members, thresholds, initial_roster, config, native=native)
    result = optimizer.optimize()

    # Build output
    output = {
        "score": round(result.score, 2),
        "access_score": round(result.access_score, 2),
        "distance_score": round(result.distance_score, 2) if result.distance_score else None,
        "roster_entities": sorted(result.roster_entities),
        "num_entities": len(result.roster_entities),
        "num_providers": len(result.roster),
        "entities_added": result.entities_added,
        "entities_swapped": [list(s) for s in result.entities_swapped],
        "phases": optimizer.phases,
        "elapsed": round(result.elapsed, 1),
    }

    if args.output:
        with open(args.output, "w") as f:
            json.dump(output, f, indent=2)
        print(f"\nResults written to {args.output}")
    else:
        print(f"\n{json.dumps(output, indent=2)}")


if __name__ == "__main__":
    main()
