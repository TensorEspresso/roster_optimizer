"""Entry point for the roster optimizer web service."""

from __future__ import annotations

import argparse
import sqlite3
from contextlib import closing
from pathlib import Path

from .database import load_payer_roster, load_weights_from
from .scope import derive_scope_from_networks, empty_scope


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Roster Optimizer web service (networks, roster, scoring)")
    parser.add_argument("--db", type=Path, default=Path("data/roster.db"),
                        help="SQLite database built by tools/build_database.py (default: data/roster.db)")
    parser.add_argument("--web", action="store_true", help="Launch the local web UI")
    parser.add_argument("--web-host", type=str, default="127.0.0.1",
                        help="Web UI bind host (default 127.0.0.1; use 0.0.0.0 to serve over LAN/Tailscale)")
    parser.add_argument("--web-port", type=int, default=8765, help="Web UI port (default 8765)")

    args = parser.parse_args()

    if not args.db.is_file():
        parser.error(
            f"Database not found: {args.db} — build it first:\n"
            "  python tools/build_database.py --output data/roster.db"
        )
    if not 1 <= args.web_port <= 65535:
        parser.error(f"--web-port must be in 1..65535, got {args.web_port}")

    # The app takes no geography as a startup input: the networks table is the
    # only scope source and defines the universe the optimizer must see. A
    # launch scope was a silent data truncation (SE Michigan dropped network 7's
    # Washtenaw providers and network 8's entire Indiana geography). With no
    # networks saved the app boots into an empty scope, not a guessed geography.
    # Migrate first: a legacy (pre-v5/v9) networks table is normalized
    # before its geography is read, so a first boot sees the same scope
    # the web layer would after its own create_schema call.
    from .schema import create_schema
    with closing(sqlite3.connect(args.db)) as con:
        create_schema(con)
        con.row_factory = sqlite3.Row
        scope = derive_scope_from_networks(con)
        scope_source = "saved networks"
        if scope is None:
            scope, scope_source = empty_scope(), "no networks saved yet"
        if not scope["enabled"]:
            parser.exit(1, f"Scope '{scope['id']}' is not runnable yet: {scope['description']}\n")
    print(f"Scope: {scope['label']} (from {scope_source})")

    if not args.web:
        parser.error("The headless CLI optimizer run is retired; pass --web to launch the UI.")

    # Nothing is loaded for the web UI: every listing is a SQLite read served
    # on demand, and a network scores against its own data load.
    from .web_app import run_web_app
    weights = load_weights_from(args.db)
    run_web_app(None, None, {}, weights, args.web_host, args.web_port,
                db_path=args.db, scope=scope,
                payer_roster=load_payer_roster(args.db))


if __name__ == "__main__":
    main()
