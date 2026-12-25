"""Python bridge to the native C++ scoring engine (ctypes).

The engine implements the same coverage semantics as the pure-numpy
reference in `scoring.py`, but precomputes per-entity,
per-(county, specialty) coverage bitsets once at build time. Scoring then
becomes OR-over-in-roster + popcount — microseconds instead of recomputing
haversine distances.

Parity is verified in tests/test_native_parity.py.
"""

from __future__ import annotations

import contextlib
import ctypes
import ctypes.util
import os
import sys
from pathlib import Path

import numpy as np
import pandas as pd

EARTH_RADIUS_MI = 3958.8

_LIB_CACHE: dict[str, ctypes.CDLL] = {}


def _locate_lib() -> str:
    native_dir = Path(__file__).resolve().parent.parent.parent / "engine" / "native"
    candidates = [
        native_dir / "build" / ("libengine.dylib" if sys.platform == "darwin"
                               else "libengine.so" if sys.platform != "win32"
                               else "engine.dll"),
        native_dir / "build" / ("libengine.so" if sys.platform != "win32" else "engine.dll"),
    ]
    for c in candidates:
        if c.exists():
            return str(c)
    # Fall back to system ldconfig lookup
    found = ctypes.util.find_library("engine")
    if found:
        return found
    raise FileNotFoundError(
        "libengine not found — build it first:\n"
        "  cd engine/native && cmake -B build -G \"Unix Makefiles\" -DCMAKE_BUILD_TYPE=Release && cmake --build build"
    )


def _load_lib():
    lib_path = _locate_lib()
    if lib_path not in _LIB_CACHE:
        lib = ctypes.CDLL(lib_path)
        lib.engine_build.restype = ctypes.c_void_p
        lib.engine_build.argtypes = [
            ctypes.c_int, ctypes.c_int, ctypes.c_int,
            ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p,
            ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p,
            ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p,
            ctypes.c_int, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p,
        ]
        lib.engine_serialize_size.restype = ctypes.c_size_t
        lib.engine_serialize_size.argtypes = [ctypes.c_void_p]
        lib.engine_serialize.restype = ctypes.c_size_t
        lib.engine_serialize.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_size_t]
        lib.engine_deserialize.restype = ctypes.c_void_p
        lib.engine_deserialize.argtypes = [ctypes.c_void_p, ctypes.c_size_t]
        lib.engine_free.argtypes = [ctypes.c_void_p]
        lib.engine_entity_count.restype = ctypes.c_int
        lib.engine_entity_count.argtypes = [ctypes.c_void_p]
        lib.engine_cell_count.restype = ctypes.c_int
        lib.engine_cell_count.argtypes = [ctypes.c_void_p]
        lib.engine_is_in_roster.restype = ctypes.c_int
        lib.engine_is_in_roster.argtypes = [ctypes.c_void_p, ctypes.c_int]
        lib.engine_is_aside.restype = ctypes.c_int
        lib.engine_is_aside.argtypes = [ctypes.c_void_p, ctypes.c_int]
        lib.engine_score.restype = ctypes.c_double
        lib.engine_score.argtypes = [ctypes.c_void_p]
        lib.engine_score_candidate.restype = ctypes.c_double
        lib.engine_score_candidate.argtypes = [ctypes.c_void_p, ctypes.c_int]
        lib.engine_score_distance.restype = ctypes.c_double
        lib.engine_score_distance.argtypes = [ctypes.c_void_p]
        lib.engine_score_distance_candidate.restype = ctypes.c_double
        lib.engine_score_distance_candidate.argtypes = [ctypes.c_void_p, ctypes.c_int]
        lib.engine_add.argtypes = [ctypes.c_void_p, ctypes.c_int]
        lib.engine_remove.argtypes = [ctypes.c_void_p, ctypes.c_int]
        lib.engine_clear_roster.argtypes = [ctypes.c_void_p]
        lib.engine_set_aside.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_int]
        lib.engine_set_objective.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_double]
        lib.engine_score_weighted.restype = ctypes.c_double
        lib.engine_score_weighted.argtypes = [ctypes.c_void_p]
        lib.engine_score_weighted_candidate.restype = ctypes.c_double
        lib.engine_score_weighted_candidate.argtypes = [ctypes.c_void_p, ctypes.c_int]
        # Additive diagnostics (S2). Without argtypes ctypes truncates the
        # engine pointer to int and the call segfaults.
        lib.engine_stats.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_longlong), ctypes.c_int]
        lib.engine_stats.restype = None
        lib.engine_distance_stats.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_double), ctypes.c_int]
        lib.engine_distance_stats.restype = None
        # O1 upper-bound prefilter (additive query; see engine.h).
        lib.engine_touchable_entities.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_int), ctypes.c_int]
        lib.engine_touchable_entities.restype = ctypes.c_int
        _LIB_CACHE[lib_path] = lib
    return _LIB_CACHE[lib_path]


class NativeEngine:
    """Coverage engine wrapper mirroring access_score() semantics."""

    def __init__(self, members: pd.DataFrame, pool: pd.DataFrame, thresholds: dict,
                 metrics: list[str] | None = None):
        self._prepare(members, pool, thresholds, metrics)
        lib = _load_lib()
        metric_flat = np.ascontiguousarray(self._entity_metric_sums, dtype=np.float64)
        self._handle = lib.engine_build(
            len(self._member_lat), len(self._provider_lat), len(self._cells),
            self._member_lat.ctypes.data, self._member_lon.ctypes.data,
            self._member_county.ctypes.data,
            self._provider_lat.ctypes.data, self._provider_lon.ctypes.data,
            self._provider_entity.ctypes.data, self._provider_specialty.ctypes.data,
            self._cell_county.ctypes.data, self._cell_specialty.ctypes.data,
            self._cell_radius.ctypes.data,
            len(self._metric_columns),
            metric_flat.ctypes.data if len(self._metric_columns) else None,
            self._metric_min.ctypes.data if len(self._metric_columns) else None,
            self._metric_max.ctypes.data if len(self._metric_columns) else None,
        )
        if not self._handle:
            raise RuntimeError("engine_build() failed")
        self._in_roster: set[int] = set()
        self._aside: set[int] = set()
        self._objective_weights_cache: dict | None = None
        self._distance_weight_cache: float | None = None

    def _prepare(self, members: pd.DataFrame, pool: pd.DataFrame, thresholds: dict,
                 metrics: list[str] | None = None) -> None:
        self.members = members.reset_index(drop=True)
        self.pool = pool.reset_index(drop=True)
        self.pool["entity"] = self.pool["entity"].astype(str).str.lower()
        self.thresholds = thresholds

        # Weighted objective: track pool numeric columns (minus identity/geo).
        self._requested_metrics = metrics

        # -- canonical county index (from thresholds, intersected with members) --
        counties = sorted({
            f"{state}|{county}"
            for state, county_dict in thresholds.items()
            for county in county_dict
        })
        self._county_index = {pair: i for i, pair in enumerate(counties)}
        # county index for members: (state, county) pairs
        member_keys = (self.members["state"].astype(str) + "|"
                       + self.members["county"].astype(str))
        self._member_county = member_keys.map(
            self._county_index).fillna(-1).to_numpy(dtype=np.int32)
        if (self._member_county < 0).any():
            raise ValueError("Members outside the thresholds service area")

        # -- canonical specialty index (pool specialties) --
        # Lowercased like entities: lookups lower the incoming specialty,
        # so a capitalized pool value must not build an unreachable key.
        specialties = sorted({str(s).lower() for s in self.pool["specialty"].unique()})
        self._specialty_index = {s: i for i, s in enumerate(specialties)}
        self._specialty_list = specialties

        # -- canonical entity index --
        entities = sorted({e.lower() for e in self.pool["entity"].unique()})
        self._entity_index = {e: i for i, e in enumerate(entities)}
        self._entity_list = entities

        # -- weighted objective: per-entity metric sums + pool min/max --
        numeric = [c for c in self.pool.columns
                   if pd.api.types.is_numeric_dtype(self.pool[c])
                   and c not in {"id", "lat", "lon"}]
        self._metric_columns = sorted(
            set(self._requested_metrics) if self._requested_metrics is not None else numeric)
        n_metric = len(self._metric_columns)
        if n_metric:
            grouped = self.pool.groupby("entity", sort=False)[self._metric_columns].sum()
            self._entity_metric_sums = (
                grouped.reindex(self._entity_list).fillna(0.0).to_numpy(dtype=np.float64)
            )
            self._metric_min = self.pool[self._metric_columns].min().values.astype(np.float64)
            self._metric_max = self.pool[self._metric_columns].max().values.astype(np.float64)
        else:
            self._entity_metric_sums = np.zeros((len(self._entity_list), 0), dtype=np.float64)
            self._metric_min = np.zeros(0, dtype=np.float64)
            self._metric_max = np.zeros(0, dtype=np.float64)

        # -- cells (county, specialty) with radius --
        self._cells: list[tuple[int, int, float]] = []
        for state, county_dict in thresholds.items():
            for county, specialties_dict in county_dict.items():
                cidx = self._county_index[f"{state}|{county}"]
                for specialty, miles in specialties_dict.items():
                    rad = float(miles) / EARTH_RADIUS_MI
                    sidx = self._specialty_index.get(specialty.lower(), -1)
                    if sidx < 0:
                        # Specialty unknown to the pool → cell with no providers
                        self._cells.append((cidx, -1, rad))
                    else:
                        self._cells.append((cidx, sidx, rad))

        # Provider arrays
        provider_keys = (self.pool["state"].astype(str) + "|"
                         + self.pool["county"].astype(str))
        self._provider_county = provider_keys.map(
            self._county_index).fillna(-1).to_numpy(dtype=np.int32)
        # providers are matched to cells via specialty; county of provider is
        # irrelevant for coverage (any provider of the specialty covers members)
        # — keep for parity with the Python oracle.

        self._member_lat = self.members["lat"].to_numpy(dtype=np.float64)
        self._member_lon = self.members["lon"].to_numpy(dtype=np.float64)
        self._provider_lat = self.pool["lat"].to_numpy(dtype=np.float64)
        self._provider_lon = self.pool["lon"].to_numpy(dtype=np.float64)
        self._provider_entity = (
            self.pool["entity"].astype(str).str.lower()
            .map(self._entity_index).to_numpy(dtype=np.int32)
        )
        spec_series = self.pool["specialty"].astype(str).str.lower().map(self._specialty_index)
        if spec_series.isna().any():
            bad = self.pool["specialty"].astype(str).str.lower()[spec_series.isna()].iloc[0]
            raise ValueError(f"unknown specialty '{bad}'")
        self._provider_specialty = spec_series.to_numpy(dtype=np.int32)

        # Cell arrays (specialty -1 = unknown specialty → always empty mask)
        self._cell_county = np.array([c[0] for c in self._cells], dtype=np.int32)
        self._cell_specialty = np.array([c[1] for c in self._cells], dtype=np.int32)
        self._cell_radius = np.array([c[2] for c in self._cells], dtype=np.float64)


    # -- S6: disk cache --
    def save(self, path) -> None:
        """Serialize the roster-independent build state to `path`, atomically."""
        lib = _load_lib()
        n = int(lib.engine_serialize_size(self._handle))
        buf = (ctypes.c_ubyte * n)()
        wrote = int(lib.engine_serialize(self._handle, buf, n))
        if wrote != n:
            raise RuntimeError(f"engine_serialize wrote {wrote} of {n} bytes")
        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(path.name + ".tmp")
        tmp.write_bytes(bytes(buf))
        os.replace(tmp, path)

    @classmethod
    def load(cls, path, meta: dict, pool: pd.DataFrame) -> NativeEngine:
        """Rebuild the engine from a serialized buffer plus its Python meta."""
        lib = _load_lib()
        eng = cls.__new__(cls)
        eng._prepare(meta["members"], pool, meta["thresholds"],
                     meta.get("metrics"))
        data = Path(path).read_bytes()
        eng._handle = lib.engine_deserialize(data, len(data))
        if not eng._handle:
            raise ValueError(f"engine_deserialize failed: {path}")
        # The buffer's entity/cell indices must match the pool+meta it is
        # paired with; a mismatched bundle would silently score against
        # the wrong entity order.
        if int(lib.engine_entity_count(eng._handle)) != len(eng._entity_list) \
                or int(lib.engine_cell_count(eng._handle)) != len(eng._cells):
            lib.engine_free(eng._handle)
            eng._handle = None
            raise ValueError(
                f"engine_deserialize: buffer does not match pool/meta for {path}")
        eng._in_roster = set()
        eng._aside = set()
        eng._objective_weights_cache = None
        eng._distance_weight_cache = None
        return eng

    # -- diagnostics --
    def __repr__(self) -> str:
        return (f"NativeEngine(members={len(self._member_lat)}, "
                f"providers={len(self._provider_lat)}, "
                f"entities={len(self._entity_list)}, cells={len(self._cells)})")

    def close(self) -> None:
        """Free the native handle exactly once (idempotent)."""
        handle = getattr(self, "_handle", None)
        self._handle = None
        if handle:
            with contextlib.suppress(Exception):
                _load_lib().engine_free(handle)

    def __del__(self):
        self.close()

    # -- entity bookkeeping (Python-side sets for UI) --
    @property
    def entity_list(self) -> list[str]:
        return list(self._entity_list)

    @property
    def cell_count(self) -> int:
        return len(self._cells)

    def entity_index(self, entity: str) -> int:
        return self._entity_index[entity.lower()]

    # -- native scoring --
    def score(self) -> float:
        lib = _load_lib()
        return float(lib.engine_score(self._handle))

    def score_candidate(self, entity: str) -> float:
        lib = _load_lib()
        idx = self._entity_index.get(entity.lower())
        if idx is None or idx in self._aside:
            return self.score()
        return float(lib.engine_score_candidate(self._handle, idx))

    def delta_candidate(self, entity: str) -> float:
        """Score delta of adding `entity` to the current roster."""
        return self.score_candidate(entity) - self.score()

    def distance_score(self) -> float:
        lib = _load_lib()
        return float(lib.engine_score_distance(self._handle))

    def distance_score_candidate(self, entity: str) -> float:
        lib = _load_lib()
        idx = self._entity_index.get(entity.lower())
        if idx is None or idx in self._aside:
            return self.distance_score()
        return float(lib.engine_score_distance_candidate(self._handle, idx))

    def delta_distance_candidate(self, entity: str) -> float:
        """Normalized distance-score delta of adding `entity` to the current roster."""
        return self.distance_score_candidate(entity) - self.distance_score()

    # -- weighted objective (single definition, engine-owned) --
    @property
    def metric_columns(self) -> list[str]:
        return list(self._metric_columns)

    @property
    def objective_weights(self) -> dict:
        return dict(self._objective_weights_cache or {})

    @property
    def distance_weight(self) -> float:
        return self._distance_weight_cache or 0.0

    def set_objective(self, weights: dict | None = None, distance_weight: float = 0.0) -> None:
        """Set the session objective spec (O(len(metrics)), no recompute)."""
        weights = weights or {}
        arr = np.zeros(len(self._metric_columns), dtype=np.float64)
        for i, col in enumerate(self._metric_columns):
            arr[i] = float(weights.get(col, 0.0) or 0.0)
        lib = _load_lib()
        lib.engine_set_objective(
            self._handle,
            arr.ctypes.data if len(self._metric_columns) else None,
            float(distance_weight),
        )
        self._objective_weights_cache = dict(weights)
        self._distance_weight_cache = float(distance_weight)

    def weighted_score(self) -> float:
        """Full weighted score of the current roster (engine-owned formula)."""
        lib = _load_lib()
        return float(lib.engine_score_weighted(self._handle))

    def weighted_score_candidate(self, entity: str) -> float:
        """Weighted score if `entity` were added (same fallback as coverage)."""
        idx = self._entity_index.get(entity.lower())
        if idx is None or idx in self._aside:
            return self.weighted_score()
        lib = _load_lib()
        return float(lib.engine_score_weighted_candidate(self._handle, idx))

    def delta_weighted_candidate(self, entity: str) -> float:
        """Weighted-score delta of adding `entity` to the current roster."""
        return self.weighted_score_candidate(entity) - self.weighted_score()

    # -- roster management --
    def add(self, entity: str) -> bool:
        idx = self._entity_index.get(entity.lower())
        if idx is None or idx in self._aside:
            return False
        lib = _load_lib()
        lib.engine_add(self._handle, idx)
        self._in_roster.add(idx)
        return True

    def remove(self, entity: str) -> bool:
        idx = self._entity_index.get(entity.lower())
        if idx is None:
            return False
        lib = _load_lib()
        lib.engine_remove(self._handle, idx)
        self._in_roster.discard(idx)
        return True

    def clear(self):
        _load_lib().engine_clear_roster(self._handle)
        self._in_roster.clear()

    def set_aside(self, entity: str, aside: bool = True) -> bool:
        idx = self._entity_index.get(entity.lower())
        if idx is None:
            return False
        lib = _load_lib()
        lib.engine_set_aside(self._handle, idx, 1 if aside else 0)
        if aside:
            self._aside.add(idx)
            self._in_roster.discard(idx)
        else:
            self._aside.discard(idx)
        return True

    def is_aside(self, entity: str) -> bool:
        idx = self._entity_index.get(entity.lower())
        return idx is not None and idx in self._aside

    def is_in_roster(self, entity: str) -> bool:
        idx = self._entity_index.get(entity.lower())
        return idx is not None and idx in self._in_roster

    # -- introspection --
    def roster_entities(self) -> list[str]:
        return [self._entity_list[i] for i in sorted(self._in_roster)]

    def aside_entities(self) -> list[str]:
        return [self._entity_list[i] for i in sorted(self._aside)]

    def touchable_entities(self) -> set[str]:
        """O1 upper-bound prefilter: entity names that can contribute to a cell.

        An entity appears here iff it has >=1 provider that passes the engine's
        build-time reach bound for some (county, specialty) that carries a cell.
        When all metric weights are 0, an entity NOT in this set has weighted
        delta exactly 0 — the search can skip it without changing the result.
        Computed once per engine and cached on the native side (derived from the
        reach index, so it survives the S6 disk round-trip).
        """
        lib = _load_lib()
        n = int(lib.engine_touchable_entities(self._handle, None, 0))
        if n == 0:
            return set()
        buf = (ctypes.c_int * n)()
        wrote = int(lib.engine_touchable_entities(self._handle, buf, n))
        if wrote != n:
            raise RuntimeError(f"engine_touchable_entities wrote {wrote} of {n}")
        return {self._entity_list[i] for i in buf}

    # -- S2 diagnostics: materialization caches + distance internals --
    def cache_stats(self) -> dict:
        keys = ["mask_bytes", "mask_entries", "mask_hits", "mask_misses",
                "dist_bytes", "dist_entries", "dist_hits", "dist_misses",
                "eligible_pairs", "entity_count", "mask_cache_cap", "dist_cache_cap",
                "reach_prunes"]
        out = (ctypes.c_longlong * len(keys))()
        _load_lib().engine_stats(self._handle, out, len(keys))
        return dict(zip(keys, (int(v) for v in out)))

    def distance_internals(self) -> dict:
        # All three diagnostic slots are reserved zeros: the singleton
        # normalization constants (min_norm/max_norm) and the max_distance
        # scan are retired. Access is graded against each cell's radius, and
        # the engine seeds thresholds with a fixed placeholder.
        keys = ["reserved", "reserved", "reserved", "raw_access"]
        out = (ctypes.c_double * len(keys))()
        _load_lib().engine_distance_stats(self._handle, out, len(keys))
        return dict(zip(keys, (float(v) for v in out)))

    # -- per-entity provider count / specialties --
    def entity_stats(self) -> dict[str, dict]:
        stats = {}
        for ent, group in self.pool.groupby("entity"):
            stats[str(ent).lower()] = {
                "providers": int(len(group)),
                "specialties": sorted(set(group["specialty"])),
            }
        return stats
