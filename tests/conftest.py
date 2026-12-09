"""Shared test fixtures.

The engine cache location is redirected per test: without this, any test
that scores a network (``_score_network``) writes engine bundles and pool
pickles into the real ``engine/cache/`` — keyed by the temporary database
path, so they can never match a real run and just accumulate.
"""
from __future__ import annotations

import pytest


@pytest.fixture(autouse=True)
def _isolate_engine_cache(tmp_path, monkeypatch):
    """Point _DISK_CACHE_DIR (bundles + pool pickles) at a per-test temp dir."""
    from roster_optimizer import web_app as _wa
    monkeypatch.setattr(_wa, "_DISK_CACHE_DIR", tmp_path / "engine-cache")
