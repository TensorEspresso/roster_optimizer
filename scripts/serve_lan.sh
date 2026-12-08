#!/bin/bash
# Serve the Roster Optimizer web UI over LAN/Tailscale (0.0.0.0:8797).
# Foreground process — used by launchd, nohup, or the cron keepalive.
#
# No geography argument: the app's scope comes from its saved networks
# (src/roster_optimizer/scope.py). With no networks saved it boots into an
# empty scope and serves listings; saving a network is what defines the
# scoring universe.
cd "$(dirname "$0")/.." || exit 1
export PYTHONUNBUFFERED=1
exec .venv/bin/python -m roster_optimizer \
    --web \
    --web-host 0.0.0.0 \
    --web-port 8797 \
    --db data/roster_real.db \
    --force-scope
