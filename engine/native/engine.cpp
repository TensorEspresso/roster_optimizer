// Native scoring engine — implementation (S2: county-local + lazily materialized).
//
// What changed vs the dense build (git: main, engine.cpp):
//   - Coverage bitsets were [entity][cell][ceil(member_count/64)] — a *global*
//     member index space, dense over every entity × every cell: 46.7 GiB at
//     Michigan. Every read was county-scoped, so 98%+ of the words were dead.
//     Now: masks are county-local (words = ceil(county_members/64)) and are
//     materialized on demand for the entities actually being scored (roster +
//     the current candidate), held in a byte-capped cache.
//   - The per-entity × member min-distance matrix (E × M × 8) is gone: same
//     county-local shape, on demand, byte-capped cache.
//   - The max_distance sweep is gone: thresholds are seeded with a fixed
//     placeholder (kPlaceholderDistance) instead of the dataset-wide worst
//     member×provider distance. The radius ramp caps every distance at the
//     cell radius, so the exact worst-case value never enters a decision.
//   - Member/specialty loops are restricted to counties that actually carry a
//     cell of that specialty (counties_with_specialty), not all members.
//   - The per-cell coverage loop (score) and the per-county m1n updates
//     (add / remove) run on worker threads. Cells and counties hold disjoint
//     member sets, each value is computed once, and final sums stay sequential,
//     so scores are bit-identical to the serial code.
//   - The coverage gate (d ≤ r inside mask_for) is now a squared-chord dot
//     product on build-time unit vectors instead of a per-pair haversine
//     call; pairs within kChordBand of the boundary fall back to haversine,
//     so every mask bit is bit-identical to the old gate.
//   - The adequacy_reach prune skips providers that cannot help any member of
//     a county: dot(provider_unit, county_centroid_unit) below cos((r+rho)/R)
//     removes the whole member loop. The kChordBand margin keeps every mask bit
//     identical to the unpruned gate; reach_prunes counts the skips.
//   - S5: providers scoped by reach. A build-time reach index maps
//     (county, specialty, entity) to the providers whose metric ball can touch
//     the county; mask_for and dist_for loop only those providers. The per-mask
//     reach prune dot product is gone (reach_prunes now counts build-time
//     discards), and with the S5 pool flag on, out-of-county providers that can
//     cover a member enter the pool instead of being stripped upstream.
//   - S4: specialty scoping. dist_for is keyed (entity, county, specialty) and
//     loops the specialty bucket, so m1n[member][spec] is the min over providers
//     OF THAT SPECIALTY only — the same gate the coverage masks used since
//     2026-12-02. Access numbers move with this change; adequacy does not.
//   - S4: the distance cache is persistent across roster changes. Entries are
//     uint16 hundredths of a mile, clamped at the county's largest cell
//     radius; the prune inside dist_for is a roster-independent relevance
//     bound (provider past d(centroid) - rho >= clamp changes nothing for any
//     roster), so removes no longer flush it and a removal recompute reads
//     cached arrays instead of recomputing haversine.
//   - S3: adequacy is incremental. Per-cell roster union (bits) + uint8
//     refcounts per member; add/remove fold one entity's masks in or out, so
//     score reads cached counts and a candidate is one popcount of
//     (cand & ~union). A removal no longer re-ORs the roster per score call.
// Scoring semantics are unchanged; the C ABI is unchanged (engine_stats() is an
// additive diagnostic export).
#include "engine.h"

#include <algorithm>
#include <atomic>
#include <cmath>
#include <cstdint>
#include <cstdlib>
#include <cstring>
#include <limits>
#include <mutex>
#include <stdexcept>
#include <thread>
#include <unordered_map>
#include <vector>

namespace {

constexpr double EARTH_RADIUS_MI = 3958.8;

// Hard caps on the materialization caches. Eviction is a whole-cache flush:
// crude, but the cost of a miss is a recompute of work already bounded by the
// county-local layout, and correctness never depends on cache residency.
constexpr size_t MASK_CACHE_CAP_BYTES = 192ull << 20;   // 192 MiB
constexpr size_t DIST_CACHE_CAP_BYTES = 320ull << 20;   // 320 MiB

// Placeholder "worst case" distance (miles), seeded into every threshold and
// distance array before real values exist. The largest member-provider distance
// possible on Earth is half the circumference (~12,450 mi), so this is provably
// >= any real distance; the ramp caps every value at the cell radius (r <= 40 mi),
// so any larger constant would score identically.
constexpr double kPlaceholderDistance = 20000.0;

// S4: persistent distance-cache quantization. Distances are stored as
// hundredths of a mile (uint16), clamped at the county's largest cell radius.
// Quantization error is <= 0.005 mi, inside the S8 access tolerance; the clamp
// is exact for every consumer because the ramp caps each member at its cell
// radius, and that radius is <= the county clamp.
constexpr double DIST_MI_SCALE = 100.0;

// Boundary band for the squared-chord coverage test. Away from the band the
// dot-product decision is provably identical to the haversine decision (the
// two agree to ~1e-16 in slack space); inside the band the engine falls back
// to haversine, so every mask bit stays bit-identical to the old gate.
// 1e-12 of slack is ~4e-9 mi (~6 µm) on the ground.
constexpr double kChordBand = 1e-12;

// Hardware parallelism for the independent per-cell (coverage) and per-county
// (m1n) work loops. Falls back to 1 (serial) when the platform reports none.
int parallel_threads() {
    const unsigned hw = std::thread::hardware_concurrency();
    return hw > 1 ? static_cast<int>(hw) : 1;
}

// RAII eviction gate. Parallel sections disable cache eviction so a pointer or
// reference handed out by mask_for/dist_for stays valid until every worker
// joins; eviction resumes on the next sequential insert. Serial sections keep
// eviction on: one thread uses each cached value before the next insert can
// flush the cache, exactly as before.
struct EvictGate {
    bool& flag;
    const bool saved;
    explicit EvictGate(bool& f) : flag(f), saved(f) { f = false; }
    ~EvictGate() { flag = saved; }
};

struct EngineImpl {
    int member_count = 0;
    std::vector<double> member_lat;
    std::vector<double> member_lon;
    std::vector<int> member_county;

    int provider_count = 0;
    std::vector<double> provider_lat;
    std::vector<double> provider_lon;
    std::vector<int> provider_entity;
    std::vector<int> provider_specialty;
    // Unit vectors for the squared-chord coverage test (S2): 3 doubles per
    // point, (cosφ cosλ, cosφ sinλ, sinφ). Computed once at build; the
    // coverage gate is then a dot product instead of a haversine call.
    std::vector<double> member_unit;
    std::vector<double> provider_unit;

    int cell_count = 0;
    std::vector<int> cell_county;
    std::vector<int> cell_specialty;
    std::vector<double> cell_radius_rad;

    int entity_count = 0;
    std::vector<int> entity_provider_count;
    int specialty_count = 0;
    int county_count = 0;

    // ── county-local member layout ──
    // members_of_county[county_start[k] .. county_start[k+1]) are the global
    // member indices of county k; a mask for a cell in county k is indexed by
    // the *local* position i in that range.
    std::vector<int> members_of_county;
    std::vector<int> county_start;      // county_count + 1
    std::vector<int> words_of_county;   // ceil(n_k / 64)

    // ── provider buckets ──
    std::vector<std::vector<int>> providers_of_entity;             // [entity]
    // [entity * specialty_count + specialty] flat ranges into prov_spec_arena
    std::vector<int> prov_spec_arena;
    std::vector<size_t> prov_spec_off;                             // E*S + 1
    std::vector<uint8_t> entity_has_spec;                          // E*S
    // Diagnostic only: (cell, entity) pairs where the entity holds a provider
    // of the cell's specialty. The per-cell eligible lists this used to back
    // were dead weight — no scoring path reads them; the reach index (S5) and
    // entity_can_serve are the real contributor gates. Only the count remains.
    size_t eligible_pairs = 0;
    // S5: provider reach index — (county, specialty, entity) -> providers whose
    // metric ball can touch the county. Built once at build time with the
    // adequacy_reach bound, so mask and distance materialization loop only
    // providers in reach instead of testing every provider per mask.
    std::unordered_map<uint64_t, std::vector<int>> reach_index;
    static const std::vector<int> kNoProviders;
    // O1: upper-bound prefilter — lazily computed contributor set. An entity is
    // touchable iff it appears in any reach_index key (>=1 provider passes the
    // build-time reach bound for some county/specialty that carries a cell). A
    // non-touchable entity has weighted delta exactly 0 when all metric weights
    // are 0 (adequacy and access are both reach-gated), so the search can skip
    // it without changing the result. Derived from reach_index on first query —
    // reach_index is serialized (S6), so this survives the disk round-trip with
    // no format change. Single-threaded (optimizer) use; no lock.
    std::vector<uint8_t> touchable;
    bool touchable_ready = false;
    // specialty -> counties that carry a cell of that specialty
    std::vector<std::vector<int>> counties_with_specialty;
    // county bounding boxes (metric-ball centroids)
    std::vector<double> county_min_lat, county_max_lat, county_min_lon, county_max_lon;

    // ── lazily materialized state (mutable; caches, never authority) ──
    // Cache maps are guarded by their mutex; hit/miss counters are atomic
    // because parallel score/add sections touch them from worker threads.
    // Parallel sections run with cache_evict = false (see EvictGate) so a
    // pointer or reference handed out by mask_for/dist_for stays valid until
    // every worker joins; eviction resumes on the next sequential insert.
    mutable std::unordered_map<uint64_t, std::vector<uint64_t>> mask_cache;
    mutable size_t mask_cache_bytes = 0;
    mutable std::atomic<uint64_t> mask_cache_hits{0}, mask_cache_misses{0};
    mutable std::atomic<uint64_t> reach_prunes{0};
    // S4: persistent across roster changes. The relevance bound inside
    // dist_for is roster-independent (see provider_relevant), so a cached
    // array stays valid for every roster, not just the one it was built under.
    mutable std::unordered_map<uint64_t, std::vector<uint16_t>> dist_cache;
    mutable size_t dist_cache_bytes = 0;
    mutable std::atomic<uint64_t> dist_cache_hits{0}, dist_cache_misses{0};
    mutable std::mutex mask_cache_mutex;
    mutable std::mutex dist_cache_mutex;
    mutable bool cache_evict = true;
    static const std::vector<uint64_t> kZeroMask;   // cells with specialty < 0
    static const std::vector<uint16_t> kEmptyDist;  // entities without the specialty

    std::vector<bool> in_roster;
    std::vector<bool> aside;

    // ── S3: incremental adequacy union ──
    // union_mask[c]: one bit per member of the cell's county-local range
    // covered by at least one roster entity. union_refs[c]: uint8 refcount per
    // member (how many roster entities cover it). union_covered[c]: the
    // maintained popcount. Add folds +1 per covered member, remove folds -1,
    // so score reads cached counts and a candidate is one popcount of
    // (cand & ~union) instead of re-OR-ing the roster per call.
    std::vector<std::vector<uint64_t>> union_mask;   // [cell][words_of_county]
    std::vector<std::vector<uint8_t>> union_refs;    // [cell][members_in_county]
    std::vector<int> union_covered;                  // [cell]

    // ── distance objective state (radius-normalized access ramp) ──
    // m1n[member][specialty] = min distance to any roster provider (uncapped mi).
    std::vector<double> m1n;
    // cell_distance[cell] = access 0–100: 100 × mean over the cell's members of
    // max(0, 1 − min(m1n, r)/r), r = the cell radius in miles.
    std::vector<double> cell_distance;
    // Max capped distance over a cell's members: the pruning threshold (miles).
    std::vector<double> cell_distance_max;
    // Per-county max of cell_distance_max over the cells it carries. Cached
    // distance arrays are per-(entity, county) and shared by every cell of the
    // county, so pruning must be valid for all of them at once.
    std::vector<double> county_threshold;    // [county]
    // S4: largest cell radius in each county (miles) — the clamp for the
    // persistent distance cache. Every access consumer caps at a cell radius
    // <= this, so clamped stored values are exact for scoring and pruning.
    std::vector<double> county_clamp_mi;     // [county]
    // Metric ball per county: centroid + radius to the farthest member.
    std::vector<double> county_centroid_lat, county_centroid_lon, county_radius;
    // Unit vector per county centroid: the reach prune compares a provider's
    // unit vector against this with one dot product.
    std::vector<double> county_unit;
    int scored_cell_count = 0;

    // ── weighted objective state (unchanged by S2) ──
    int metric_count = 0;
    std::vector<double> entity_metric_sums;
    std::vector<double> metric_min;
    std::vector<double> metric_max;
    std::vector<double> roster_metric_sums;
    std::vector<double> objective_weights;
    int roster_provider_count = 0;
    double distance_weight = 0.0;

    static int num_words(int n) { return (n + 63) / 64; }
    uint64_t reach_key(int k, int s, int ent) const {
        return (uint64_t(uint32_t(k)) * uint32_t(specialty_count) + uint32_t(s))
               * uint32_t(entity_count) + uint32_t(ent);
    }
    static uint64_t key2(int a, int b) {
        return (uint64_t(uint32_t(a)) << 32) | uint32_t(b);
    }

    int county_members(int k) const { return county_start[k + 1] - county_start[k]; }
    int members_in_county(int c) const { return county_members(cell_county[c]); }
    bool cell_has_members(int c) const { return members_in_county(c) > 0; }
    int m1n_index(int m, int specialty) const { return m * specialty_count + specialty; }
    bool entity_can_serve(int ent, int specialty) const {
        return specialty >= 0 && specialty < specialty_count
            && entity_has_spec[size_t(ent) * specialty_count + specialty] != 0;
    }

    double haversine_rad(double lat1, double lon1, double lat2, double lon2) const {
        const double phi1 = lat1 * M_PI / 180.0;
        const double phi2 = lat2 * M_PI / 180.0;
        const double dphi = (lat2 - lat1) * M_PI / 180.0;
        const double dl = (lon2 - lon1) * M_PI / 180.0;
        const double s2 = std::sin(dphi / 2.0) * std::sin(dphi / 2.0)
                        + std::cos(phi1) * std::cos(phi2) * std::sin(dl / 2.0) * std::sin(dl / 2.0);
        const double a = s2 < 0.0 ? 0.0 : s2;
        return 2.0 * std::asin(std::sqrt(a));
    }

    // ── coverage mask materialization (county-local) ──
    const uint64_t* mask_for(int ent, int c) const {
        const int spec = cell_specialty[c];
        if (spec < 0 || spec >= specialty_count) return kZeroMask.data();
        const uint64_t k = key2(ent, c);
        {
            std::lock_guard<std::mutex> lk(mask_cache_mutex);
            auto it = mask_cache.find(k);
            if (it != mask_cache.end()) { ++mask_cache_hits; return it->second.data(); }
        }
        ++mask_cache_misses;

        const int county = cell_county[c];
        const int words = words_of_county[county];
        std::vector<uint64_t> mask(size_t(words), 0ULL);
        const int from = county_start[county];
        const int to = county_start[county + 1];
        const double radius = cell_radius_rad[c];
        // Squared-chord coverage test (S2): for unit vectors, d ≤ r ⟺
        // 1 − p·m ≤ 1 − cos(r). Three multiplies and two adds per pair
        // replace one haversine call. Pairs inside kChordBand of the boundary
        // fall back to haversine so the decision stays bit-identical to the
        // old gate.
        const double slack_cap = 1.0 - std::cos(radius);
        // S5: providers scoped by reach. The reach index holds exactly the
        // providers of this (entity, specialty) whose metric ball can touch
        // this county; the old per-mask reach prune is build-time work now.
        // Bits are unchanged: the index bound is the same adequacy_reach bound
        // with the kChordBand margin, and the pair test below stays exact.
        const auto rit = reach_index.find(reach_key(county, spec, ent));
        for (int p : (rit == reach_index.end() ? kNoProviders : rit->second)) {
            const double* pu = &provider_unit[size_t(p) * 3];
            for (int i = 0; i < to - from; ++i) {
                const int m = members_of_county[from + i];
                const double* mu = &member_unit[size_t(m) * 3];
                const double slack = 1.0 - (pu[0] * mu[0] + pu[1] * mu[1] + pu[2] * mu[2]);
                const bool covered =
                    (slack > slack_cap - kChordBand && slack < slack_cap + kChordBand)
                        ? haversine_rad(member_lat[m], member_lon[m],
                                        provider_lat[p], provider_lon[p]) <= radius
                        : slack <= slack_cap;
                if (covered) {
                    mask[size_t(i) >> 6] |= (1ULL << (i & 63));
                }
            }
        }
        // Double-checked insert: another worker may compute the same mask while
        // this thread does the haversine work. The expensive loop above runs
        // outside the lock; only cache access is guarded.
        const size_t add = size_t(words) * sizeof(uint64_t);
        std::lock_guard<std::mutex> lk(mask_cache_mutex);
        auto it = mask_cache.find(k);
        if (it != mask_cache.end()) return it->second.data();
        if (cache_evict && mask_cache_bytes + add > MASK_CACHE_CAP_BYTES) {
            mask_cache.clear();
            mask_cache_bytes = 0;
        }
        mask_cache_bytes += add;
        return mask_cache.emplace(k, std::move(mask)).first->second.data();
    }

    // S3: covered members in cell c under (roster ∪ {extra}), from the
    // maintained union plus one popcount of (cand & ~union). extra is honoured
    // only when it is neither in the roster nor set aside (same rule as before).
    int cell_covered_with(int c, int extra) const {
        const int covered = union_covered[c];
        if (extra < 0) return covered;
        const int words = words_of_county[cell_county[c]];
        const uint64_t* cand = mask_for(extra, c);
        const uint64_t* u = union_mask[c].data();
        int gain = 0;
        for (int w = 0; w < words; ++w) gain += __builtin_popcountll(cand[w] & ~u[w]);
        return covered + gain;
    }

    // S3: fold one entity's masks into the per-cell union. sign=+1 on add,
    // -1 on remove. Refcounts keep the union exact under removal: a bit clears
    // only when the last covering entity leaves. Integer-only bookkeeping,
    // serial by design — adds and removes are not hot paths.
    void union_apply(int ent, int sign) {
        for (int c = 0; c < cell_count; ++c) {
            const int spec = cell_specialty[c];
            if (spec < 0 || spec >= specialty_count) continue;
            if (!entity_can_serve(ent, spec)) continue;
            const uint64_t* m = mask_for(ent, c);
            const int words = words_of_county[cell_county[c]];
            std::vector<uint64_t>& u = union_mask[c];
            std::vector<uint8_t>& r = union_refs[c];
            for (int w = 0; w < words; ++w) {
                uint64_t bits = m[w];
                while (bits) {
                    const int b = __builtin_ctzll(bits);
                    bits &= bits - 1;
                    const size_t i = size_t(w) * 64 + b;
                    if (sign > 0) {
                        if (r[i]++ == 0) { u[w] |= (1ULL << b); ++union_covered[c]; }
                    } else if (--r[i] == 0) {
                        u[w] &= ~(1ULL << b); --union_covered[c];
                    }
                }
            }
        }
    }

    double score_with_extra(std::vector<int> extra) const {
        if (cell_count == 0) return 0.0;
        int extra_idx = -1;
        if (!extra.empty()) {
            const int e0 = extra[0];
            if (e0 >= 0 && e0 < entity_count && !in_roster[e0] && !aside[e0]) extra_idx = e0;
        }
        // Small scopes stay serial: spawning threads would cost more than the work.
        if (cell_count < 96) {
            double sum = 0.0;
            for (int c = 0; c < cell_count; ++c) {
                const int total = members_in_county(c);
                const int covered = cell_covered_with(c, extra_idx);
                sum += total > 0 ? (double(covered) / double(total)) : 0.0;
            }
            return sum / double(cell_count) * 100.0;
        }
        // Coverage ratios are independent per cell (disjoint member sets), so
        // workers compute them in parallel into a per-cell array. The final sum
        // runs sequentially in cell order, which keeps the result bit-identical
        // to the serial loop above.
        std::vector<double> ratios(cell_count, 0.0);
        const int nthreads = parallel_threads();
        {
            EvictGate gate(cache_evict);
            std::atomic<int> next(0);
            auto worker = [&]() {
                for (int c = next.fetch_add(1); c < cell_count; c = next.fetch_add(1)) {
                    const int total = members_in_county(c);
                    const int covered = cell_covered_with(c, extra_idx);
                    ratios[c] = total > 0 ? (double(covered) / double(total)) : 0.0;
                }
            };
            std::vector<std::thread> threads;
            threads.reserve(size_t(nthreads));
            for (int t = 0; t < nthreads; ++t) threads.emplace_back(worker);
            for (auto& th : threads) th.join();
        }
        double sum = 0.0;
        for (int c = 0; c < cell_count; ++c) sum += ratios[c];
        return sum / double(cell_count) * 100.0;
    }

    // ── per-(entity, county) min distance, materialized on demand ──
    const std::vector<uint16_t>& dist_for(int ent, int county, int spec) const {
        // S4 specialty scoping: the cache key and the provider range both carry
        // the specialty, so m1n[member][spec] only ever sees providers of that
        // specialty — the same gate the coverage masks already used.
        if (spec < 0 || spec >= specialty_count) return kEmptyDist;
        const uint64_t k = (uint64_t(uint32_t(ent)) << 32 | uint32_t(county))
                           * uint64_t(specialty_count) + uint32_t(spec);
        {
            std::lock_guard<std::mutex> lk(dist_cache_mutex);
            auto it = dist_cache.find(k);
            if (it != dist_cache.end()) { ++dist_cache_hits; return it->second; }
        }
        ++dist_cache_misses;
        const int from = county_start[county];
        const int to = county_start[county + 1];
        // Seeded with the clamp: a member no relevant provider reaches stores
        // the clamp value, which every consumer caps at the cell radius exactly
        // as the old placeholder did.
        const double clamp = county_clamp_mi[county];
        const uint16_t seed = uint16_t(int(clamp * DIST_MI_SCALE + 0.5));
        std::vector<uint16_t> d(size_t(to - from), seed);
        const auto rit = reach_index.find(reach_key(county, spec, ent));
        for (int p : (rit == reach_index.end() ? kNoProviders : rit->second)) {
            const double plat = provider_lat[p];
            const double plon = provider_lon[p];
            for (int i = 0; i < to - from; ++i) {
                const int m = members_of_county[from + i];
                const double v = std::min(
                    haversine_rad(member_lat[m], member_lon[m], plat, plon) * EARTH_RADIUS_MI, clamp);
                const uint16_t q = uint16_t(int(v * DIST_MI_SCALE + 0.5));
                if (q < d[size_t(i)]) d[size_t(i)] = q;
            }
        }
        // Double-checked insert, same pattern as mask_for: the expensive loop
        // runs outside the lock; only cache access is guarded.
        const size_t add = d.size() * sizeof(uint16_t);
        std::lock_guard<std::mutex> lk(dist_cache_mutex);
        auto it = dist_cache.find(k);
        if (it != dist_cache.end()) return it->second;
        if (cache_evict && dist_cache_bytes + add > DIST_CACHE_CAP_BYTES) {
            dist_cache.clear();
            dist_cache_bytes = 0;
        }
        dist_cache_bytes += add;
        return dist_cache.emplace(k, std::move(d)).first->second;
    }

    // ── distance objective ──
    // Cell access = 100 × mean over members of max(0, 1 − min(m1n, r)/r),
    // r = the cell radius in miles. The ramp is linear and the cap equals the
    // radius, so members at or beyond the radius contribute exactly 0: access
    // only improves inside the adequacy radius. cell_distance_max keeps the
    // mile scale (capped) for the pruning threshold.
    void recompute_cell_distance(int c) {
        if (!cell_has_members(c)) return;
        const int county = cell_county[c];
        const int specialty = cell_specialty[c];
        const double r = cell_radius_rad[c] * EARTH_RADIUS_MI;
        if (specialty < 0 || r <= 0.0) {
            cell_distance[c] = 0.0;
            cell_distance_max[c] = 0.0;
            return;
        }
        const int from = county_start[county];
        const int to = county_start[county + 1];
        double capped_sum = 0.0;
        double best = 0.0;
        for (int i = from; i < to; ++i) {
            const double v = std::min(m1n[m1n_index(members_of_county[i], specialty)], r);
            capped_sum += v;
            if (v > best) best = v;
        }
        cell_distance[c] = 100.0 * (1.0 - capped_sum / (double(to - from) * r));
        cell_distance_max[c] = best;
    }

    // Recompute the per-county pruning threshold from its cells. cell_count is
    // small (hundreds), so a full pass is cheaper than bookkeeping.
    void refresh_county_threshold() {
        std::fill(county_threshold.begin(), county_threshold.end(), 0.0);
        for (int c = 0; c < cell_count; ++c) {
            if (!cell_has_members(c)) continue;
            const int county = cell_county[c];
            if (cell_distance_max[c] > county_threshold[county]) {
                county_threshold[county] = cell_distance_max[c];
            }
        }
    }

    void recompute_all_cell_distances() {
        for (int c = 0; c < cell_count; ++c) recompute_cell_distance(c);
    }

    // m1n[member][specialty] = min distance to any roster provider of that
    // specialty. Only counties carrying a cell of that specialty are touched —
    // other m1n slots are never read. Counties hold disjoint member sets, so
    // the per-county updates run in parallel; each (entity, county) distance
    // array is computed exactly once, and min-updates are order-independent,
    // so the result is bit-identical to the serial loop.
    void recompute_m1n() {
        std::fill(m1n.begin(), m1n.end(), kPlaceholderDistance);
        if (county_count <= 0) return;
        // Specialties each county carries a cell of, and roster entities per
        // specialty — both cheap next to the distance work they gate.
        std::vector<std::vector<int>> specs_of_county{size_t(county_count)};
        for (int c = 0; c < cell_count; ++c) {
            const int s = cell_specialty[c];
            if (s >= 0 && s < specialty_count) specs_of_county[cell_county[c]].push_back(s);
        }
        std::vector<std::vector<int>> roster_by_spec{size_t(specialty_count)};
        for (int ent = 0; ent < entity_count; ++ent) {
            if (!in_roster[ent]) continue;
            for (int s = 0; s < specialty_count; ++s) {
                if (entity_can_serve(ent, s)) roster_by_spec[s].push_back(ent);
            }
        }
        const int nthreads = parallel_threads();
        std::atomic<int> next(0);
        auto worker = [&]() {
            for (int county = next.fetch_add(1); county < county_count;
                 county = next.fetch_add(1)) {
                const auto& specs = specs_of_county[county];
                if (specs.empty()) continue;
                const int from = county_start[county];
                const int to = county_start[county + 1];
                for (int s : specs) {
                    for (int ent : roster_by_spec[s]) {
                        const std::vector<uint16_t>& d = dist_for(ent, county, s);
                        for (int i = 0; i < to - from; ++i) {
                            const int m = members_of_county[from + i];
                            const int idx = m1n_index(m, s);
                            const double dv = double(d[size_t(i)]) / DIST_MI_SCALE;
                            if (dv < m1n[idx]) m1n[idx] = dv;
                        }
                    }
                }
            }
        };
        if (nthreads > 1 && county_count >= 4) {
            EvictGate gate(cache_evict);
            std::vector<std::thread> threads;
            threads.reserve(size_t(nthreads));
            for (int t = 0; t < nthreads; ++t) threads.emplace_back(worker);
            for (auto& th : threads) th.join();
        } else {
            worker();
        }
    }

    void recompute_distance_state() {
        // Removal also raises m1n, so the carried-over county thresholds are
        // too low to prune safely: a provider beyond a stale threshold may
        // still be the new nearest for a member whose m1n rose past it, and
        // skipping it would leave that member at the placeholder. Placeholder
        // thresholds disable pruning for this recompute; the resulting
        // distance arrays are complete, stay valid for any threshold, and
        // refresh_county_threshold() restores the pruning bounds after.
        std::fill(county_threshold.begin(), county_threshold.end(),
                  kPlaceholderDistance);
        recompute_m1n();
        recompute_all_cell_distances();
        refresh_county_threshold();
    }

    // S4: recompute m1n for only the (county, specialty) pairs a removal can
    // change. Unaffected slots keep their exact values. Pruning is disabled on
    // the affected counties first (thresholds rise on removal), then restored
    // by refresh_county_threshold(). Counties hold disjoint member sets, so the
    // per-county work runs in parallel; min-updates are order-independent.
    void recompute_m1n_scoped(const std::vector<int>& specs, const std::vector<int>& counties) {
        if (specs.empty() || counties.empty()) return;
        std::vector<std::vector<int>> roster_by_spec{size_t(specialty_count)};
        for (int ent = 0; ent < entity_count; ++ent) {
            if (!in_roster[ent]) continue;
            for (int s = 0; s < specialty_count; ++s) {
                if (entity_can_serve(ent, s)) roster_by_spec[s].push_back(ent);
            }
        }
        const int nthreads = parallel_threads();
        std::atomic<int> next(0);
        const int nk = int(counties.size());
        auto worker = [&]() {
            for (int j = next.fetch_add(1); j < nk; j = next.fetch_add(1)) {
                const int k = counties[j];
                const int from = county_start[k];
                const int to = county_start[k + 1];
                for (int s : specs) {
                    for (int i = from; i < to; ++i) {
                        m1n[m1n_index(members_of_county[i], s)] = kPlaceholderDistance;
                    }
                    for (int ent : roster_by_spec[s]) {
                        const std::vector<uint16_t>& d = dist_for(ent, k, s);
                        for (int i = 0; i < to - from; ++i) {
                            const int m = members_of_county[from + i];
                            const int idx = m1n_index(m, s);
                            const double dv = double(d[size_t(i)]) / DIST_MI_SCALE;
                            if (dv < m1n[idx]) m1n[idx] = dv;
                        }
                    }
                }
            }
        };
        if (nthreads > 1 && nk >= 4) {
            EvictGate gate(cache_evict);
            std::vector<std::thread> threads;
            threads.reserve(size_t(nthreads));
            for (int t = 0; t < nthreads; ++t) threads.emplace_back(worker);
            for (auto& th : threads) th.join();
        } else {
            worker();
        }
    }

    // S4: the removal path for the distance state. Recomputes only the
    // (county, specialty) pairs the leaving entity served; cell distances for
    // those cells follow, then thresholds refresh. Bit-identical to the full
    // recompute on the affected slots, untouched elsewhere.
    void remove_roster_state(int entity_idx) {
        std::vector<int> specs;
        for (int s = 0; s < specialty_count; ++s) {
            if (entity_can_serve(entity_idx, s)) specs.push_back(s);
        }
        std::vector<char> seen(size_t(county_count), 0);
        std::vector<int> counties;
        for (int s : specs) {
            for (int k : counties_with_specialty[s]) {
                if (!seen[size_t(k)]) { seen[size_t(k)] = 1; counties.push_back(k); }
            }
        }
        if (specs.empty() || counties.empty()) return;
        // Pruning inside dist_for is roster-independent now, so cached arrays
        // stay valid; only the m1n slots this removal can raise are recomputed.
        for (int k : counties) county_threshold[size_t(k)] = kPlaceholderDistance;
        recompute_m1n_scoped(specs, counties);
        const std::vector<char> in_county(seen.begin(), seen.end());
        for (int c = 0; c < cell_count; ++c) {
            const int spec = cell_specialty[c];
            if (spec < 0 || spec >= specialty_count) continue;
            if (!entity_can_serve(entity_idx, spec)) continue;
            if (!in_county[size_t(cell_county[c])]) continue;
            recompute_cell_distance(c);
        }
        refresh_county_threshold();
    }

    // Mean cell access over scored cells — already 0–100, no normalization.
    double raw_distance() const {
        if (scored_cell_count == 0) return 0.0;
        double sum = 0.0;
        for (int c = 0; c < cell_count; ++c) {
            if (cell_has_members(c)) sum += cell_distance[c];
        }
        return sum / double(scored_cell_count);
    }

    double score_distance() const {
        double v = raw_distance();
        if (v < 0.0) v = 0.0;
        else if (v > 100.0) v = 100.0;
        return v;
    }

    // Access if `extra` were added to the roster (same radius-normalized ramp).
    double raw_distance_with(int extra) const {
        if (scored_cell_count == 0) return 0.0;
        double sum = 0.0;
        for (int c = 0; c < cell_count; ++c) {
            if (!cell_has_members(c)) continue;
            const int specialty = cell_specialty[c];
            const double r = cell_radius_rad[c] * EARTH_RADIUS_MI;
            if (specialty < 0 || r <= 0.0 || !entity_can_serve(extra, specialty)) {
                sum += cell_distance[c];
                continue;
            }
            const int county = cell_county[c];
            const int from = county_start[county];
            const int to = county_start[county + 1];
            const std::vector<uint16_t>& d = dist_for(extra, county, specialty);
            double capped_sum = 0.0;
            for (int i = 0; i < to - from; ++i) {
                const int m = members_of_county[from + i];
                double v = m1n[m1n_index(m, specialty)];
                const double dv = double(d[size_t(i)]) / DIST_MI_SCALE;
                if (dv < v) v = dv;
                capped_sum += std::min(v, r);
            }
            sum += 100.0 * (1.0 - capped_sum / (double(to - from) * r));
        }
        return sum / double(scored_cell_count);
    }

    // ── weighted objective (unchanged) ──
    double normalize_metric(double v, int c) const {
        if (metric_max[c] == metric_min[c]) return 50.0;
        return (v - metric_min[c]) / (metric_max[c] - metric_min[c]) * 100.0;
    }

    double metric_weight_sum() const {
        double s = 0.0;
        for (int c = 0; c < metric_count; ++c) s += objective_weights[c];
        return s;
    }

    void roster_add_metric(int entity_idx) {
        roster_provider_count += entity_provider_count[entity_idx];
        if (metric_count == 0) return;
        const double* sums = &entity_metric_sums[entity_idx * metric_count];
        for (int c = 0; c < metric_count; ++c) roster_metric_sums[c] += sums[c];
    }

    void roster_remove_metric(int entity_idx) {
        roster_provider_count -= entity_provider_count[entity_idx];
        if (metric_count == 0) return;
        const double* sums = &entity_metric_sums[entity_idx * metric_count];
        for (int c = 0; c < metric_count; ++c) roster_metric_sums[c] -= sums[c];
    }

    void roster_reset_metric() {
        std::fill(roster_metric_sums.begin(), roster_metric_sums.end(), 0.0);
        roster_provider_count = 0;
    }

    double score_weighted_impl(int candidate_idx) const {
        const bool is_candidate =
            candidate_idx >= 0 && candidate_idx < entity_count &&
            !aside[candidate_idx] && !in_roster[candidate_idx];
        const int total_provider_count =
            roster_provider_count + (is_candidate ? entity_provider_count[candidate_idx] : 0);
        if (total_provider_count == 0) return 0.0;

        const double access = score_with_extra(is_candidate ? std::vector<int>{candidate_idx} : std::vector<int>{});
        // Distance is already 0–100 (radius-normalized ramp); no normalization step.
        const double distance = is_candidate
            ? raw_distance_with(candidate_idx)
            : score_distance();

        const double non_access_w = distance_weight + metric_weight_sum();
        if (non_access_w <= 0.0) return access;
        const double access_w = std::max(0.0, 1.0 - non_access_w);

        double score = access_w * access;
        if (distance_weight > 0.0) score += distance_weight * distance;

        const double* cand_sums = (is_candidate && metric_count > 0)
                                ? &entity_metric_sums[candidate_idx * metric_count] : nullptr;
        for (int c = 0; c < metric_count; ++c) {
            const double w = objective_weights[c];
            if (w == 0.0) continue;
            double v = roster_metric_sums[c];
            if (cand_sums) v += cand_sums[c];
            score += w * normalize_metric(v / double(total_provider_count), c);
        }
        return score;
    }
};

const std::vector<uint64_t> EngineImpl::kZeroMask;
const std::vector<uint16_t> EngineImpl::kEmptyDist;
const std::vector<int> EngineImpl::kNoProviders;


constexpr uint32_t kCacheMagic = 0x524F454E;  // "ROEN"
constexpr uint32_t kCacheVersion = 2;  // v2: dead per-cell eligible store removed (2026-12-09)

template <typename T>
void cache_append(std::vector<char>& out, const T* p, size_t n) {
    const char* q = reinterpret_cast<const char*>(p);
    out.insert(out.end(), q, q + n * sizeof(T));
}
template <typename T>
void cache_append_vec(std::vector<char>& out, const std::vector<T>& v) {
    cache_append<T>(out, v.data(), v.size());
}
template <typename T>
void cache_append_one(std::vector<char>& out, T x) { cache_append<T>(out, &x, 1); }

struct CacheReader {
    const char* p;
    size_t n;
    size_t at = 0;
    void need(size_t bytes) {
        if (at + bytes > n) throw std::runtime_error("cache buffer truncated");
    }
    template <typename T> T one() {
        need(sizeof(T));
        T v;
        memcpy(&v, p + at, sizeof(T));
        at += sizeof(T);
        return v;
    }
    template <typename T> std::vector<T> vec(size_t count) {
        need(count * sizeof(T));
        std::vector<T> v(count);
        if (count) memcpy(v.data(), p + at, count * sizeof(T));
        at += count * sizeof(T);
        return v;
    }
};

void cache_serialize_into(EngineImpl* p, std::vector<char>& out) {
    cache_append_one<uint32_t>(out, kCacheMagic);
    cache_append_one<uint32_t>(out, kCacheVersion);
    cache_append_one<int>(out, p->member_count);
    cache_append_one<int>(out, p->provider_count);
    cache_append_one<int>(out, p->cell_count);
    cache_append_one<int>(out, p->entity_count);
    cache_append_one<int>(out, p->specialty_count);
    cache_append_one<int>(out, p->county_count);
    cache_append_one<int>(out, p->metric_count);
    cache_append_vec(out, p->member_lat);
    cache_append_vec(out, p->member_lon);
    cache_append_vec(out, p->member_county);
    cache_append_vec(out, p->member_unit);
    cache_append_vec(out, p->provider_lat);
    cache_append_vec(out, p->provider_lon);
    cache_append_vec(out, p->provider_entity);
    cache_append_vec(out, p->provider_specialty);
    cache_append_vec(out, p->provider_unit);
    cache_append_vec(out, p->cell_county);
    cache_append_vec(out, p->cell_specialty);
    cache_append_vec(out, p->cell_radius_rad);
    cache_append_vec(out, p->members_of_county);
    cache_append_vec(out, p->county_start);
    cache_append_vec(out, p->words_of_county);
    std::vector<int64_t> off64(p->prov_spec_off.size());
    for (size_t i = 0; i < p->prov_spec_off.size(); ++i) off64[i] = int64_t(p->prov_spec_off[i]);
    cache_append_vec(out, off64);
    cache_append_vec(out, p->prov_spec_arena);
    std::vector<uint64_t> rk;
    rk.reserve(p->reach_index.size());
    for (const auto& kv : p->reach_index) rk.push_back(kv.first);
    std::sort(rk.begin(), rk.end());
    std::vector<int> rv;
    std::vector<int> ro(rk.size() + 1);
    size_t acc = 0;
    for (size_t i = 0; i < rk.size(); ++i) {
        const auto& v = p->reach_index[rk[i]];
        rv.insert(rv.end(), v.begin(), v.end());
        ro[i] = int(acc);
        acc += v.size();
    }
    ro.back() = int(acc);
    cache_append_one<int32_t>(out, int32_t(rk.size()));
    cache_append_vec(out, rk);
    cache_append_vec(out, ro);
    cache_append_vec(out, rv);
    std::vector<int> cwo(p->counties_with_specialty.size() + 1);
    std::vector<int> cw;
    acc = 0;
    for (size_t i = 0; i < p->counties_with_specialty.size(); ++i) {
        cw.insert(cw.end(), p->counties_with_specialty[i].begin(), p->counties_with_specialty[i].end());
        cwo[i] = int(acc);
        acc += p->counties_with_specialty[i].size();
    }
    cwo.back() = int(acc);
    cache_append_vec(out, cwo);
    cache_append_vec(out, cw);
    cache_append_vec(out, p->county_min_lat);
    cache_append_vec(out, p->county_max_lat);
    cache_append_vec(out, p->county_min_lon);
    cache_append_vec(out, p->county_max_lon);
    cache_append_vec(out, p->county_centroid_lat);
    cache_append_vec(out, p->county_centroid_lon);
    cache_append_vec(out, p->county_radius);
    cache_append_vec(out, p->county_unit);
    cache_append_vec(out, p->county_clamp_mi);
    cache_append_vec(out, p->county_threshold);
    cache_append_one<int>(out, p->scored_cell_count);
    cache_append_vec(out, p->entity_metric_sums);
    cache_append_vec(out, p->metric_min);
    cache_append_vec(out, p->metric_max);
}

}  // namespace

extern "C" {

Engine* engine_build(int member_count, int provider_count, int cell_count,
                     const double* member_lat, const double* member_lon,
                     const int* member_county,
                     const double* provider_lat, const double* provider_lon,
                     const int* provider_entity, const int* provider_specialty,
                     const int* cell_county, const int* cell_specialty,
                     const double* cell_radius_rad,
                     int metric_count,
                     const double* entity_metric_sums,
                     const double* metric_min, const double* metric_max) {
    if (member_count <= 0 || cell_count <= 0) return nullptr;

    auto* e = new EngineImpl();
    e->member_count = member_count;
    e->member_lat.assign(member_lat, member_lat + member_count);
    e->member_lon.assign(member_lon, member_lon + member_count);
    e->member_county.assign(member_county, member_county + member_count);

    e->provider_count = provider_count;
    if (provider_count > 0) {
        e->provider_lat.assign(provider_lat, provider_lat + provider_count);
        e->provider_lon.assign(provider_lon, provider_lon + provider_count);
        e->provider_entity.assign(provider_entity, provider_entity + provider_count);
        e->provider_specialty.assign(provider_specialty, provider_specialty + provider_count);
    }
    // S9: unit vectors are per-point writes into pre-sized arrays, so the
    // trig loops split across threads with no locking and no order effects.
    e->member_unit.assign(size_t(member_count) * 3, 0.0);
    e->provider_unit.assign(size_t(provider_count) * 3, 0.0);
    for (int m = 0; m < member_count; ++m) {
        const double phi = member_lat[m] * M_PI / 180.0;
        const double lam = member_lon[m] * M_PI / 180.0;
        const double cphi = std::cos(phi);
        e->member_unit[size_t(m) * 3 + 0] = cphi * std::cos(lam);
        e->member_unit[size_t(m) * 3 + 1] = cphi * std::sin(lam);
        e->member_unit[size_t(m) * 3 + 2] = std::sin(phi);
    }
    for (int p = 0; p < provider_count; ++p) {
        const double phi = provider_lat[p] * M_PI / 180.0;
        const double lam = provider_lon[p] * M_PI / 180.0;
        const double cphi = std::cos(phi);
        e->provider_unit[size_t(p) * 3 + 0] = cphi * std::cos(lam);
        e->provider_unit[size_t(p) * 3 + 1] = cphi * std::sin(lam);
        e->provider_unit[size_t(p) * 3 + 2] = std::sin(phi);
    }

    e->cell_count = cell_count;
    e->cell_county.assign(cell_county, cell_county + cell_count);
    e->cell_specialty.assign(cell_specialty, cell_specialty + cell_count);
    e->cell_radius_rad.assign(cell_radius_rad, cell_radius_rad + cell_count);

    int max_entity = -1, max_county = -1, max_specialty = -1;
    for (int i = 0; i < member_count; ++i) max_county = std::max(max_county, member_county[i]);
    for (int i = 0; i < provider_count; ++i) {
        max_entity = std::max(max_entity, provider_entity[i]);
        max_specialty = std::max(max_specialty, provider_specialty[i]);
    }
    for (int i = 0; i < cell_count; ++i) {
        max_county = std::max(max_county, cell_county[i]);
        max_specialty = std::max(max_specialty, cell_specialty[i]);
    }
    if (max_entity < 0) max_entity = 0;
    if (max_county < 0) max_county = 0;
    if (max_specialty < 0) max_specialty = 0;

    e->entity_count = max_entity + 1;
    e->county_count = max_county + 1;
    e->specialty_count = max_specialty + 1;
    e->entity_provider_count.assign(e->entity_count, 0);

    // County-local member layout + per-county word counts + bounding boxes.
    e->county_start.assign(e->county_count + 1, 0);
    for (int m = 0; m < member_count; ++m) ++e->county_start[e->member_county[m] + 1];
    for (int k = 0; k < e->county_count; ++k) e->county_start[k + 1] += e->county_start[k];
    e->members_of_county.assign(member_count, 0);
    {
        std::vector<int> cursor(e->county_start.begin(), e->county_start.end());
        for (int m = 0; m < member_count; ++m) {
            const int k = e->member_county[m];
            e->members_of_county[cursor[k]++] = m;
        }
    }
    e->words_of_county.assign(e->county_count, 0);
    e->county_min_lat.assign(e->county_count, std::numeric_limits<double>::max());
    e->county_max_lat.assign(e->county_count, -std::numeric_limits<double>::max());
    e->county_min_lon.assign(e->county_count, std::numeric_limits<double>::max());
    e->county_max_lon.assign(e->county_count, -std::numeric_limits<double>::max());
    for (int k = 0; k < e->county_count; ++k) {
        e->words_of_county[k] = EngineImpl::num_words(e->county_start[k + 1] - e->county_start[k]);
        for (int i = e->county_start[k]; i < e->county_start[k + 1]; ++i) {
            const int m = e->members_of_county[i];
            e->county_min_lat[k] = std::min(e->county_min_lat[k], e->member_lat[m]);
            e->county_max_lat[k] = std::max(e->county_max_lat[k], e->member_lat[m]);
            e->county_min_lon[k] = std::min(e->county_min_lon[k], e->member_lon[m]);
            e->county_max_lon[k] = std::max(e->county_max_lon[k], e->member_lon[m]);
        }
    }
    // Metric ball per county (bbox centre + farthest-member radius) for the
    // provable provider pruning in provider_can_improve.
    e->county_centroid_lat.assign(e->county_count, 0.0);
    e->county_centroid_lon.assign(e->county_count, 0.0);
    e->county_radius.assign(e->county_count, 0.0);
    for (int k = 0; k < e->county_count; ++k) {
        const int from = e->county_start[k];
        const int to = e->county_start[k + 1];
        if (to == from) continue;
        const double clat = 0.5 * (e->county_min_lat[k] + e->county_max_lat[k]);
        const double clon = 0.5 * (e->county_min_lon[k] + e->county_max_lon[k]);
        e->county_centroid_lat[k] = clat;
        e->county_centroid_lon[k] = clon;
        double r = 0.0;
        for (int i = from; i < to; ++i) {
            const int m = e->members_of_county[i];
            const double d = e->haversine_rad(e->member_lat[m], e->member_lon[m], clat, clon)
                             * EARTH_RADIUS_MI;
            if (d > r) r = d;
        }
        e->county_radius[k] = r;
    }
    // S4: per-county clamp for the persistent distance cache.
    e->county_clamp_mi.assign(e->county_count, 0.0);
    for (int c = 0; c < cell_count; ++c) {
        const int k = e->cell_county[c];
        const double rmi = e->cell_radius_rad[c] * EARTH_RADIUS_MI;
        if (rmi > e->county_clamp_mi[size_t(k)]) e->county_clamp_mi[size_t(k)] = rmi;
    }
    e->county_unit.assign(size_t(e->county_count) * 3, 0.0);
    for (int k = 0; k < e->county_count; ++k) {
        const double phi = e->county_centroid_lat[k] * M_PI / 180.0;
        const double lam = e->county_centroid_lon[k] * M_PI / 180.0;
        const double cphi = std::cos(phi);
        e->county_unit[size_t(k) * 3 + 0] = cphi * std::cos(lam);
        e->county_unit[size_t(k) * 3 + 1] = cphi * std::sin(lam);
        e->county_unit[size_t(k) * 3 + 2] = std::sin(phi);
    }
    // Counties with no members: collapse the empty bbox to a point so the
    // corner bound stays finite (their masks are empty anyway).
    for (int k = 0; k < e->county_count; ++k) {
        if (e->county_start[k] == e->county_start[k + 1]) {
            e->county_min_lat[k] = e->county_max_lat[k] = 0.0;
            e->county_min_lon[k] = e->county_max_lon[k] = 0.0;
        }
    }

    // Provider buckets: per entity, and per (entity, specialty).
    e->providers_of_entity.assign(e->entity_count, {});
    const size_t es = size_t(e->entity_count) * e->specialty_count;
    e->prov_spec_off.assign(es + 1, 0);
    e->entity_has_spec.assign(es, 0);
    for (int p = 0; p < provider_count; ++p) {
        const int ent = e->provider_entity[p];
        const int spec = e->provider_specialty[p];
        e->providers_of_entity[ent].push_back(p);
        if (spec >= 0 && spec < e->specialty_count) {
            ++e->prov_spec_off[size_t(ent) * e->specialty_count + spec + 1];
        }
    }
    for (size_t i = 0; i < es; ++i) e->prov_spec_off[i + 1] += e->prov_spec_off[i];
    e->prov_spec_arena.assign(provider_count, 0);
    {
        // cursor starts at each slot's arena offset (counting sort) — a
        // zero-initialised cursor would make every slot write from arena 0.
        std::vector<size_t> cursor(e->prov_spec_off.begin(), e->prov_spec_off.end());
        for (int p = 0; p < provider_count; ++p) {
            const int ent = e->provider_entity[p];
            const int spec = e->provider_specialty[p];
            if (spec < 0 || spec >= e->specialty_count) continue;
            const size_t slot = size_t(ent) * e->specialty_count + spec;
            e->prov_spec_arena[cursor[slot]++] = p;
            e->entity_has_spec[slot] = 1;
        }
    }
    for (int ent = 0; ent < e->entity_count; ++ent) {
        e->entity_provider_count[ent] = int(e->providers_of_entity[ent].size());
    }

    // counties_with_specialty (the reach-pruned-by-specialty contributor
    // index that replaces scanning every entity per cell).
    e->counties_with_specialty.assign(e->specialty_count, {});
    {
        std::vector<std::vector<char>> seen(e->specialty_count, std::vector<char>(e->county_count, 0));
        for (int c = 0; c < cell_count; ++c) {
            const int spec = e->cell_specialty[c];
            if (spec < 0 || spec >= e->specialty_count) continue;
            if (!seen[spec][e->cell_county[c]]) {
                seen[spec][e->cell_county[c]] = 1;
                e->counties_with_specialty[spec].push_back(e->cell_county[c]);
            }
        }
    }
    // eligible_pairs: the number the old per-cell eligible lists produced
    // (sum over cells of the entities holding that cell's specialty), computed
    // without storing anything — no scoring path reads those lists.
    {
        std::vector<int> ents_of_spec(e->specialty_count, 0);
        for (int ent = 0; ent < e->entity_count; ++ent) {
            for (int s = 0; s < e->specialty_count; ++s) {
                if (e->entity_has_spec[size_t(ent) * e->specialty_count + s]) ++ents_of_spec[s];
            }
        }
        for (int c = 0; c < cell_count; ++c) {
            const int spec = e->cell_specialty[c];
            if (spec < 0 || spec >= e->specialty_count) continue;
            e->eligible_pairs += size_t(ents_of_spec[spec]);
        }
    }

    e->scored_cell_count = 0;
    for (int c = 0; c < cell_count; ++c) {
        if (e->members_in_county(c) > 0) e->scored_cell_count++;
    }

    // S3: per-cell union + refcounts start empty; engine_add folds each roster
    // entity in, engine_remove folds it back out.
    e->union_mask.assign(size_t(cell_count), std::vector<uint64_t>());
    e->union_refs.assign(size_t(cell_count), std::vector<uint8_t>());
    e->union_covered.assign(cell_count, 0);
    for (int c = 0; c < cell_count; ++c) {
        e->union_mask[c].assign(size_t(e->words_of_county[e->cell_county[c]]), 0ULL);
        e->union_refs[c].assign(size_t(e->members_in_county(c)), 0);
    }

    // Thresholds are seeded with a fixed placeholder instead of a computed
    // worst case: the radius ramp caps every distance at the cell radius, so
    // the exact dataset-wide maximum never enters a decision. The old sweep
    // cost ~90% of the build for a number no consumer reads exactly.

    // Sized here rather than at the end of build(): pruning arrays must exist
    // before any dist_for call. The placeholder threshold keeps pruning
    // disabled until recompute_distance_state() computes real cell distances.
    e->cell_distance_max.assign(cell_count, kPlaceholderDistance);
    e->county_threshold.assign(e->county_count, kPlaceholderDistance);

    e->in_roster.assign(e->entity_count, false);
    e->aside.assign(e->entity_count, false);

    e->metric_count = (metric_count > 0 && entity_metric_sums && metric_min && metric_max)
                      ? metric_count : 0;
    if (e->metric_count > 0) {
        e->entity_metric_sums.assign(entity_metric_sums,
                                    entity_metric_sums + e->entity_count * e->metric_count);
        e->metric_min.assign(metric_min, metric_min + e->metric_count);
        e->metric_max.assign(metric_max, metric_max + e->metric_count);
    }
    e->roster_metric_sums.assign(e->metric_count, 0.0);
    e->objective_weights.assign(e->metric_count, 0.0);
    e->roster_provider_count = 0;
    e->distance_weight = 0.0;

    // S5: build the provider reach index. For every (entity, specialty)
    // provider range, keep the provider in the reach list of each county whose
    // metric ball it can touch (clamp + rho bound, the adequacy_reach form).
    // reach_prunes counts the providers the bound discards at build time.
    // S9: work items are (entity, specialty) ranges. Each item writes only
    // reach keys carrying its own (ent, s), so per-thread buffers merge
    // without a lock and per-key order stays provider order.
    {
        const int nthreads = parallel_threads();
        const int items = e->entity_count * e->specialty_count;
        std::vector<std::vector<std::pair<uint64_t, int>>> local{size_t(nthreads)};
        std::vector<uint64_t> local_prunes(size_t(nthreads), 0);
        std::atomic<int> next(0);
        auto worker = [&](int t) {
            for (int i = next.fetch_add(1); i < items; i = next.fetch_add(1)) {
                const int ent = i / e->specialty_count;
                const int s = i % e->specialty_count;
                const size_t pso = size_t(ent) * e->specialty_count + s;
                for (size_t pi = e->prov_spec_off[pso]; pi < e->prov_spec_off[pso + 1]; ++pi) {
                    const int p = e->prov_spec_arena[pi];
                    const double* pu = &e->provider_unit[size_t(p) * 3];
                    for (int k : e->counties_with_specialty[s]) {
                        const double clamp = e->county_clamp_mi[k];
                        if (clamp <= 0.0) continue;
                        const double cap = std::cos((clamp + e->county_radius[k]) / EARTH_RADIUS_MI);
                        const double* cu = &e->county_unit[size_t(k) * 3];
                        const double dot = pu[0] * cu[0] + pu[1] * cu[1] + pu[2] * cu[2];
                        if (dot > cap - kChordBand) {
                            local[t].emplace_back(e->reach_key(k, s, ent), p);
                        } else {
                            ++local_prunes[t];
                        }
                    }
                }
            }
        };
        if (nthreads > 1) {
            std::vector<std::thread> threads;
            threads.reserve(size_t(nthreads));
            for (int t = 1; t < nthreads; ++t) threads.emplace_back(worker, t);
            worker(0);
            for (auto& th : threads) th.join();
        } else {
            worker(0);
        }
        for (int t = 0; t < nthreads; ++t) {
            for (const auto& kp : local[t]) e->reach_index[kp.first].push_back(kp.second);
            e->reach_prunes += local_prunes[t];
        }
    }

    e->m1n.assign(size_t(e->member_count) * e->specialty_count, kPlaceholderDistance);
    e->cell_distance.assign(cell_count, 0.0);
    e->recompute_distance_state();

    return (Engine*)e;
}

void engine_free(Engine* e) {
    delete (EngineImpl*)e;
}

int engine_entity_count(Engine* e) { return ((EngineImpl*)e)->entity_count; }
int engine_cell_count(Engine* e) { return ((EngineImpl*)e)->cell_count; }

int engine_is_in_roster(Engine* e, int entity_idx) {
    auto* p = (EngineImpl*)e;
    if (entity_idx < 0 || entity_idx >= p->entity_count) return 0;
    return p->in_roster[entity_idx] ? 1 : 0;
}

int engine_is_aside(Engine* e, int entity_idx) {
    auto* p = (EngineImpl*)e;
    if (entity_idx < 0 || entity_idx >= p->entity_count) return 0;
    return p->aside[entity_idx] ? 1 : 0;
}

double engine_score(Engine* e) {
    return ((EngineImpl*)e)->score_with_extra(std::vector<int>{});
}

double engine_score_candidate(Engine* e, int entity_idx) {
    auto* p = (EngineImpl*)e;
    if (entity_idx < 0 || entity_idx >= p->entity_count) return engine_score(e);
    return p->score_with_extra(std::vector<int>{entity_idx});
}

double engine_score_distance(Engine* e) {
    return ((EngineImpl*)e)->score_distance();
}

double engine_score_distance_candidate(Engine* e, int entity_idx) {
    auto* p = (EngineImpl*)e;
    if (entity_idx < 0 || entity_idx >= p->entity_count) return engine_score_distance(e);
    if (p->aside[entity_idx]) return engine_score_distance(e);
    if (p->in_roster[entity_idx]) return engine_score_distance(e);
    return p->raw_distance_with(entity_idx);
}

void engine_add(Engine* e, int entity_idx) {
    auto* p = (EngineImpl*)e;
    if (entity_idx < 0 || entity_idx >= p->entity_count) return;
    if (p->aside[entity_idx]) return;
    if (p->in_roster[entity_idx]) return;
    p->in_roster[entity_idx] = true;
    p->roster_add_metric(entity_idx);
    p->union_apply(entity_idx, +1);

    // Incremental m1n update, restricted to counties carrying a cell of each
    // of this entity's specialties. Counties hold disjoint member sets, so the
    // updates run in parallel; dist_for is entity-level, so each county's
    // distance array is computed once and applied to every served specialty
    // the county carries. Min-updates are order-independent: bit-identical.
    {
        std::vector<std::vector<int>> specs_of_county{size_t(p->county_count)};
        for (int s = 0; s < p->specialty_count; ++s) {
            if (!p->entity_can_serve(entity_idx, s)) continue;
            for (int county : p->counties_with_specialty[s]) {
                specs_of_county[county].push_back(s);
            }
        }
        const int nthreads = parallel_threads();
        std::atomic<int> next(0);
        auto worker = [&]() {
            for (int county = next.fetch_add(1); county < p->county_count;
                 county = next.fetch_add(1)) {
                const auto& specs = specs_of_county[county];
                if (specs.empty()) continue;
                const int from = p->county_start[county];
                const int to = p->county_start[county + 1];
                for (int s : specs) {
                    const std::vector<uint16_t>& d = p->dist_for(entity_idx, county, s);
                    for (int i = 0; i < to - from; ++i) {
                        const int m = p->members_of_county[from + i];
                        const int idx = p->m1n_index(m, s);
                        const double dv = double(d[size_t(i)]) / DIST_MI_SCALE;
                        if (dv < p->m1n[idx]) p->m1n[idx] = dv;
                    }
                }
            }
        };
        if (nthreads > 1 && p->county_count >= 4) {
            EvictGate gate(p->cache_evict);
            std::vector<std::thread> threads;
            threads.reserve(size_t(nthreads));
            for (int t = 0; t < nthreads; ++t) threads.emplace_back(worker);
            for (auto& th : threads) th.join();
        } else {
            worker();
        }
    }
    for (int c = 0; c < p->cell_count; ++c) {
        if (p->entity_can_serve(entity_idx, p->cell_specialty[c])) p->recompute_cell_distance(c);
    }
    p->refresh_county_threshold();
}

void engine_remove(Engine* e, int entity_idx) {
    auto* p = (EngineImpl*)e;
    if (entity_idx < 0 || entity_idx >= p->entity_count) return;
    if (!p->in_roster[entity_idx]) return;
    p->in_roster[entity_idx] = false;
    p->roster_remove_metric(entity_idx);
    p->union_apply(entity_idx, -1);
    p->remove_roster_state(entity_idx);
}

void engine_clear_roster(Engine* e) {
    auto* p = (EngineImpl*)e;
    std::fill(p->in_roster.begin(), p->in_roster.end(), false);
    p->roster_reset_metric();
    for (int c = 0; c < p->cell_count; ++c) {
        std::fill(p->union_mask[c].begin(), p->union_mask[c].end(), 0ULL);
        std::fill(p->union_refs[c].begin(), p->union_refs[c].end(), 0);
        p->union_covered[c] = 0;
    }
    p->recompute_distance_state();
}

void engine_set_objective(Engine* e, const double* weights, double distance_weight) {
    auto* p = (EngineImpl*)e;
    if (weights && p->metric_count > 0) {
        for (int c = 0; c < p->metric_count; ++c) p->objective_weights[c] = weights[c];
    }
    p->distance_weight = distance_weight;
}

double engine_score_weighted(Engine* e) { return ((EngineImpl*)e)->score_weighted_impl(-1); }

double engine_score_weighted_candidate(Engine* e, int entity_idx) {
    auto* p = (EngineImpl*)e;
    if (entity_idx < 0 || entity_idx >= p->entity_count) return engine_score_weighted(e);
    return p->score_weighted_impl(entity_idx);
}

void engine_set_aside(Engine* e, int entity_idx, int aside) {
    auto* p = (EngineImpl*)e;
    if (entity_idx < 0 || entity_idx >= p->entity_count) return;
    const bool was_aside = p->aside[entity_idx];
    p->aside[entity_idx] = (aside != 0);
    if (p->aside[entity_idx] && p->in_roster[entity_idx]) {
        p->in_roster[entity_idx] = false;
        p->roster_remove_metric(entity_idx);
        p->union_apply(entity_idx, -1);
        p->remove_roster_state(entity_idx);
    } else if (!p->aside[entity_idx] && was_aside) {
        // Back in the candidate pool, not in the roster: no distance state to
        // recompute (the roster set is unchanged).
    }
}

// Additive diagnostic: cache residency and index sizes (no ABI change to the
// functions above). out = [mask_bytes, mask_entries, mask_hits, mask_misses,
// dist_bytes, dist_entries, dist_hits, dist_misses, eligible_pairs,
// entity_count, mask_cache_cap, dist_cache_cap, reach_prunes]
void engine_stats(Engine* e, long long* out, int n) {
    if (!e || !out || n <= 0) return;
    auto* p = (EngineImpl*)e;
    long long v[13] = {
        static_cast<long long>(p->mask_cache_bytes), static_cast<long long>(p->mask_cache.size()),
        static_cast<long long>(p->mask_cache_hits), static_cast<long long>(p->mask_cache_misses),
        static_cast<long long>(p->dist_cache_bytes), static_cast<long long>(p->dist_cache.size()),
        static_cast<long long>(p->dist_cache_hits), static_cast<long long>(p->dist_cache_misses),
        static_cast<long long>(p->eligible_pairs), static_cast<long long>(p->entity_count),
        static_cast<long long>(MASK_CACHE_CAP_BYTES), static_cast<long long>(DIST_CACHE_CAP_BYTES),
        static_cast<long long>(p->reach_prunes),
    };
    for (int i = 0; i < n && i < 13; ++i) out[i] = v[i];
}

// Additive diagnostic: distance-objective internals. The singleton
// normalization constants and the max_distance diagnostic are retired —
// access is graded against each cell's radius, and the engine seeds its
// thresholds with a fixed placeholder instead of computing a worst case.
// out = [reserved(0), reserved(0), reserved(0), raw access (current roster)]
void engine_distance_stats(Engine* e, double* out, int n) {
    if (!e || !out || n <= 0) return;
    auto* p = (EngineImpl*)e;
    double v[4] = {0.0, 0.0, 0.0, p->raw_distance()};
    for (int i = 0; i < n && i < 4; ++i) out[i] = v[i];
}

// O1: upper-bound prefilter — the contributor set. An entity is touchable iff
// it appears in any reach_index key (it has >=1 provider that can reach some
// cell). A non-touchable entity has weighted delta exactly 0 when all metric
// weights are 0, so the search can skip it without changing the result.
// Returns the number of touchable entities; if out != nullptr and cap >= that
// count, writes the 0-based entity indices into out. Pass out = nullptr to
// query the count first — the set is computed once and cached, so a follow-up
// call with a full buffer agrees.
int engine_touchable_entities(Engine* e, int* out, int cap) {
    if (!e) return 0;
    auto* p = (EngineImpl*)e;
    if (!p->touchable_ready) {
        p->touchable.assign(size_t(p->entity_count), 0);
        for (const auto& kv : p->reach_index) {
            p->touchable[size_t(kv.first % p->entity_count)] = 1;
        }
        p->touchable_ready = true;
    }
    int count = 0;
    for (int i = 0; i < p->entity_count; ++i) {
        if (p->touchable[size_t(i)]) {
            if (out != nullptr && count < cap) out[count] = i;
            ++count;
        }
    }
    return count;
}

// ── S6: disk cache (serialize/deserialize) ──
// Flat little-endian layout: header (magic u32, version u32, seven counts
// i32) then POD blocks in fixed order. Roster state (in_roster, aside, the
// S3 unions, m1n, the lazy mask/distance caches) is not serialized; the
// caller replays adds after load, and the distance state re-seeds from the
// empty roster exactly as a fresh build does.
size_t engine_serialize_size(const Engine* e) {
    if (!e) return 0;
    auto* p = (EngineImpl*)e;
    std::vector<char> out;
    cache_serialize_into(p, out);
    return out.size();
}

size_t engine_serialize(const Engine* e, uint8_t* buf, size_t cap) {
    if (!e || !buf) return 0;
    auto* p = (EngineImpl*)e;
    std::vector<char> out;
    cache_serialize_into(p, out);
    if (out.size() > cap) return 0;
    memcpy(buf, out.data(), out.size());
    return out.size();
}

Engine* engine_deserialize(const uint8_t* buf, size_t len) {
    if (!buf || len == 0) return nullptr;
    try {
        CacheReader r{reinterpret_cast<const char*>(buf), len};
        const uint32_t magic = r.one<uint32_t>();
        const uint32_t version = r.one<uint32_t>();
        if (magic != kCacheMagic || version != kCacheVersion) return nullptr;
        const int M = r.one<int>(), P = r.one<int>(), C = r.one<int>();
        const int E = r.one<int>(), S = r.one<int>(), K = r.one<int>(), mc = r.one<int>();
        auto* p = new EngineImpl();
        p->member_count = M; p->provider_count = P; p->cell_count = C;
        p->entity_count = E; p->specialty_count = S; p->county_count = K; p->metric_count = mc;
        p->member_lat = r.vec<double>(M); p->member_lon = r.vec<double>(M);
        p->member_county = r.vec<int>(M);
        p->member_unit = r.vec<double>(size_t(M) * 3);
        p->provider_lat = r.vec<double>(P); p->provider_lon = r.vec<double>(P);
        p->provider_entity = r.vec<int>(P); p->provider_specialty = r.vec<int>(P);
        p->provider_unit = r.vec<double>(size_t(P) * 3);
        p->cell_county = r.vec<int>(C); p->cell_specialty = r.vec<int>(C);
        p->cell_radius_rad = r.vec<double>(C);
        p->members_of_county = r.vec<int>(M);
        p->county_start = r.vec<int>(K + 1);
        p->words_of_county = r.vec<int>(K);
        auto off64 = r.vec<int64_t>(size_t(E) * S + 1);
        p->prov_spec_off.assign(off64.begin(), off64.end());
        p->prov_spec_arena = r.vec<int>(P);
        const int K2 = r.one<int32_t>();
        auto rk = r.vec<uint64_t>(K2);
        auto ro = r.vec<int>(K2 + 1);
        auto rv = r.vec<int>(ro.empty() ? 0 : ro.back());
        p->reach_index.reserve(K2);
        for (int i = 0; i < K2; ++i) {
            p->reach_index[rk[i]].assign(rv.begin() + ro[i], rv.begin() + ro[i + 1]);
        }
        auto cwo = r.vec<int>(S + 1);
        auto cw = r.vec<int>(cwo.back());
        p->counties_with_specialty.assign(S, {});
        for (int s = 0; s < S; ++s) {
            p->counties_with_specialty[s].assign(cw.begin() + cwo[s], cw.begin() + cwo[s + 1]);
        }
        p->county_min_lat = r.vec<double>(K);
        p->county_max_lat = r.vec<double>(K);
        p->county_min_lon = r.vec<double>(K);
        p->county_max_lon = r.vec<double>(K);
        p->county_centroid_lat = r.vec<double>(K);
        p->county_centroid_lon = r.vec<double>(K);
        p->county_radius = r.vec<double>(K);
        p->county_unit = r.vec<double>(size_t(K) * 3);
        p->county_clamp_mi = r.vec<double>(K);
        p->county_threshold = r.vec<double>(K);
        p->scored_cell_count = r.one<int>();
        p->entity_metric_sums = r.vec<double>(size_t(E) * mc);
        p->metric_min = r.vec<double>(mc);
        p->metric_max = r.vec<double>(mc);
        // Derived bookkeeping and empty-roster seeds: identical to a fresh
        // build, so a loaded engine scores the same as a rebuilt one.
        for (int k = 0; k < K; ++k) {
            p->words_of_county[k] = EngineImpl::num_words(p->county_members(k));
        }
        p->entity_provider_count.assign(E, 0);
        p->entity_has_spec.assign(size_t(E) * S, 0);
        for (size_t i = 0; i < p->prov_spec_arena.size(); ++i) {
            const int prov = p->prov_spec_arena[i];
            const int ent = p->provider_entity[prov];
            const int sp = p->provider_specialty[prov];
            p->entity_provider_count[ent] += 1;
            if (sp >= 0 && sp < S) p->entity_has_spec[size_t(ent) * S + sp] = 1;
        }
        // eligible_pairs: the diagnostic the old per-cell lists produced,
        // recomputed from entity_has_spec — the same value a fresh build gets.
        {
            std::vector<int> ents_of_spec(S, 0);
            for (int ent = 0; ent < E; ++ent) {
                for (int s = 0; s < S; ++s) {
                    if (p->entity_has_spec[size_t(ent) * S + s]) ++ents_of_spec[s];
                }
            }
            for (int c = 0; c < C; ++c) {
                const int spec = p->cell_specialty[c];
                if (spec < 0 || spec >= S) continue;
                p->eligible_pairs += size_t(ents_of_spec[spec]);
            }
        }
        p->providers_of_entity.assign(E, {});
        for (size_t i = 0; i < p->prov_spec_arena.size(); ++i) {
            p->providers_of_entity[p->provider_entity[p->prov_spec_arena[i]]].push_back(p->prov_spec_arena[i]);
        }
        p->in_roster.assign(E, false);
        p->aside.assign(E, false);
        p->union_mask.assign(C, {});
        p->union_refs.assign(C, {});
        p->union_covered.assign(C, 0);
        for (int c = 0; c < C; ++c) {
            p->union_mask[c].assign(EngineImpl::num_words(p->members_in_county(c)), 0);
            p->union_refs[c].assign(p->members_in_county(c), 0);
        }
        p->m1n.assign(size_t(M) * S, kPlaceholderDistance);
        p->cell_distance.assign(C, 0.0);
        p->cell_distance_max.assign(C, 0.0);
        p->county_threshold.assign(K, 0.0);
        p->roster_metric_sums.assign(mc, 0.0);
        p->objective_weights.assign(mc, 0.0);
        p->roster_provider_count = 0;
        p->distance_weight = 0.0;
        p->recompute_all_cell_distances();
        p->refresh_county_threshold();
        return (Engine*)p;
    } catch (...) {
        return nullptr;
    }
}


}  // extern "C"
