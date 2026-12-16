// Native scoring engine — C ABI.
//
// Design (S2, 2026-12-08): county-local coverage masks, materialized lazily
// per (entity, cell) into a byte-capped cache; the coverage gate is a
// squared-chord dot product on build-time unit vectors, with an adequacy_reach
// prune per county. Distance state is a per-(entity, county, specialty) min-
// distance array, lazy and cached persistently: uint16 hundredths of a mile,
// clamped at the county's largest cell radius (S4). Specialty scoping:
// m1n[member][spec] sees only providers of that specialty. Providers are
// scoped by reach via a build-time (county, specialty, entity) index (S5).
// Scoring = OR of in-roster masks per cell +
// popcount (coverage) or running-min + ramp mean (distance).
// Adequacy (S3): per-cell roster union + uint8 refcounts; score reads cached
// counts; a candidate adds one popcount of (cand & ~union); add/remove fold
// one entity's masks. Candidate scoring = same with candidate OR'd / min'd in.
// Set-aside entities are skipped.
//
// Weighted objective: the engine owns the full weighted formula.
//   Access (remainder weight) + distance (distance_weight) + weighted
//   metric columns (normalized to 0-100 across pool min/max).
//   Weights and distance_weight are session state (engine_set_objective).
//   Per-entity metric sums + pool min/max are build-time data.
//   Running roster metric sums are maintained incrementally on add/remove.
//
// Distances: coverage gate = squared chord on unit vectors (exact against
// haversine, boundary fallback); distance objective = haversine. Earth radius
// 3958.8 mi (matches the Python reference).

#pragma once

#include <stddef.h>
#include <stdint.h>

#ifdef __cplusplus
extern "C" {
#endif

typedef struct Engine Engine;

// Build an engine.
//   member_lat, member_lon: [member_count] doubles
//   member_county:          [member_count] ints (0..n_county-1)
//   provider_lat/lon:       [provider_count] doubles
//   provider_entity:        [provider_count] ints (0..entity_count-1)
//   provider_specialty:     [provider_count] ints (0..specialty_count-1)
//   cell_county:            [cell_count] ints (county index)
//   cell_specialty:         [cell_count] ints (specialty index; -1 = unknown)
//   cell_radius_rad:        [cell_count] doubles (radius in radians)
//   metric_count:           number of weighted metric columns (0 = none)
//   entity_metric_sums:     [entity_count * metric_count] flat per-entity sums
//   metric_min/metric_max:  [metric_count] pool min/max
// Returns nullptr on error.
Engine* engine_build(int member_count, int provider_count, int cell_count,
                     const double* member_lat, const double* member_lon,
                     const int* member_county,
                     const double* provider_lat, const double* provider_lon,
                     const int* provider_entity, const int* provider_specialty,
                     const int* cell_county, const int* cell_specialty,
                     const double* cell_radius_rad,
                     int metric_count,
                     const double* entity_metric_sums,
                     const double* metric_min, const double* metric_max);

void engine_free(Engine* e);

int engine_entity_count(Engine* e);
int engine_cell_count(Engine* e);

int engine_is_in_roster(Engine* e, int entity_idx);
int engine_is_aside(Engine* e, int entity_idx);

// Mean coverage % across all cells (0–100).
double engine_score(Engine* e);

// Score if `entity_idx` were added (ignores set-aside and already-in-roster:
// returns current score).
double engine_score_candidate(Engine* e, int entity_idx);

// County-scoped distance access objective (0–100, higher = closer/better).
// Per cell (state, county, specialty) with radius r: each member contributes
// max(0, 1 − d/r), where d = the member's min haversine distance to any
// roster provider of the cell's specialty. d is capped at r, so a member at
// or beyond the radius contributes 0 — access only improves inside it.
// Cell value = 100 × mean contribution; scalar = mean over cells with members.
// The radius is the normalization bound — there is no singleton-roster
// normalization. Unserved cells and non-positive radii contribute 0.
double engine_score_distance(Engine* e);

// Distance score if `entity_idx` were added (ignores set-aside and
// already-in-roster: returns current distance score).
double engine_score_distance_candidate(Engine* e, int entity_idx);

void engine_add(Engine* e, int entity_idx);
void engine_remove(Engine* e, int entity_idx);
void engine_clear_roster(Engine* e);
void engine_set_aside(Engine* e, int entity_idx, int aside);

// Set the session objective spec (weights per tracked metric column,
// distance_weight). weights may be nullptr (all-zero weights). O(metric_count).
void engine_set_objective(Engine* e, const double* weights, double distance_weight);

// Full weighted score of the current roster (single objective definition):
//   access (remainder) + distance (distance_weight) + weighted metric means.
// Empty roster → 0.0. Matches the numpy reference weighted_score().
double engine_score_weighted(Engine* e);

// Weighted score if entity_idx were added (same fallback semantics as
// engine_score_candidate).
double engine_score_weighted_candidate(Engine* e, int entity_idx);

// Additive diagnostics (do not change the functions above).
//   engine_stats: cache residency + index sizes.
//     out = [mask_bytes, mask_entries, mask_hits, mask_misses,
//            dist_bytes, dist_entries, dist_hits, dist_misses,
//            eligible_pairs, entity_count, mask_cache_cap, dist_cache_cap,
//            reach_prunes]
//   engine_distance_stats: distance-objective internals.
//     out = [reserved(0), reserved(0), reserved(0), raw access (current roster)]
void engine_stats(Engine* e, long long* out, int n);
void engine_distance_stats(Engine* e, double* out, int n);

// O1: upper-bound prefilter — the contributor set for candidate pruning.
//   An entity is touchable iff it has >=1 provider that can reach some cell
//   (it appears in the build-time reach index). A non-touchable entity has
//   weighted delta exactly 0 when all metric weights are 0, so the search can
//   skip it. Returns the number of touchable entities; if out != nullptr and
//   cap >= that count, writes the 0-based entity indices into out. Pass
//   out = nullptr to query the count first.
int engine_touchable_entities(Engine* e, int* out, int cap);

// S6: disk cache. engine_serialize_size returns the byte count the flat
// buffer needs; engine_serialize writes at most cap bytes and returns the
// bytes written (0 when cap is too small). engine_deserialize rebuilds an
// engine from such a buffer or returns nullptr. Roster state is not in the
// buffer: the caller replays adds after load.
size_t engine_serialize_size(const Engine* e);
size_t engine_serialize(const Engine* e, uint8_t* buf, size_t cap);
Engine* engine_deserialize(const uint8_t* buf, size_t len);

#ifdef __cplusplus
}
#endif
