# Learning Plan: The Native Scoring Engine

**Audience:** Python developers (numpy / PyTorch / sklearn) with no C++ background.
**Subject:** `engine/native/` — the bitset scoring engine, the only scoring implementation
in the project since commit `d09df97` (2026-12-08).
**Companion artifact:** [`engine_tour.html`](engine_tour.html) — interactive tour with a live
toy simulator. Every step below says which tour tab matches it. The tour is also served inside
the app — Documentation → **Engine Tour** (`/#docs/tour`), at `/assets/engine-tour`.

**How to use this plan:** each step has *read → run → check*. Do not skip the *run* parts —
the engine is only half-understood until you've built it, benched it, and broken it on purpose.
Total commitment: roughly 2 evenings + a half-day lab, at your pace.

---

## Step 0 — Orientation (30 min, tour: intro)

Get the shape of the thing before any detail.

| Read | What you're looking for |
|---|---|
| `engine/native/engine.h` (133 lines) | The entire public surface: 22 `extern "C"` functions. Note the doc comments — they carry the S2–S6 design rationale. |
| `docs/PLAN.md` §4 | The contract: three scores (adequacy / access / weighted), the internal register, cost model. |
| `docs/HISTORY.md` §2 | The S1–S9 decision log — *why* the engine looks like this. Skim; Step 4 reads it closely. |

**Check:** you should be able to say, in one sentence each: what the engine computes, what one
"cell" is, and why the roster lives in the engine rather than in Python.

---

## Step 1 — The mental model: bitsets as numpy (1–2 h, tour: tab 1)

The whole engine is one idea: **precompute membership as bitsets, then answer questions with
OR and popcount.** You already know the numpy equivalent:

```python
# coverage_matrix: bool array, entities × members (True = this provider covers this member)
masks    = np.packbits(coverage_matrix, axis=1)          # build-time, once per entity
covered  = np.bitwise_count(masks[in_roster].any(axis=0))  # query-time, per candidate
```

The C++ version stores `uint64_t` words per (entity, cell), ORs them in `union_apply`, and
counts bits with `__builtin_popcountll`. Nothing else is conceptually new — the other ~1,400
lines are *making that idea fast and bounded* (lazy materialization, caches, reach indexes,
threading). That framing is the single most important takeaway from this project.

| Read | Why |
|---|---|
| `engine/native/engine.cpp:1–51` (header comment block) | The 46.7 GiB dense-build story and how the current layout avoids it. |
| Tour tab 1, the simulator | 2 counties · 10 members · 5 entities. Toggle entities, watch masks OR; hover a candidate and the badge predicts the delta — then click and confirm prediction == actual. |

**Exercise (15 min, pure Python):** in a scratch file, build a 4-entity × 6-member random
boolean coverage matrix, `np.packbits` it, and compute adequacy both ways (boolean mean and
popcount path). Confirm they agree. This is the engine's core in 10 lines.

**Check:** you can explain why *candidate scoring is not a simulation* — a candidate's delta
is computed as the add itself (`cand & ~union`, one popcount per cell), which is why the
optimizer can evaluate thousands of candidates per second.

---

## Step 2 — The bridge: Python ↔ C (1–2 h, tour: tab 2)

| Read | What you're looking for |
|---|---|
| `src/roster_optimizer/fast_engine.py` (438 lines) | The ctypes bridge. Start at `_locate_lib` (:29) and `_load_lib` (:50) — how `libengine.dylib` is found and loaded; then `_prepare` (:132) — how pandas DataFrames become flat C arrays. |
| `engine/native/engine.h` again | The other side of every call. `Engine*` is an opaque handle: C++ state behind a `void*`, exactly like a Python object behind `PyObject*`. |

**Key concepts to nail (all visible in the code):**

| Python thing you know | C-side counterpart |
|---|---|
| `tensor.data_ptr()` | `arr.ctypes.data` — a raw pointer into the same memory, zero copy |
| `torch.save` / `state_dict` | `engine_serialize` / `engine_deserialize` (:1394–:1412) — flat byte buffer, magic `0x524F454E`, version 2 |
| object lifetime / GC | `engine_free` (:1204) + `__del__` (:267) — *you* own the lifetime |
| GIL | the engine holds its own mutexes; scoring runs release the GIL where it matters |

**Run:** `python -c "from roster_optimizer.fast_engine import NativeEngine; help(NativeEngine.score_candidate)"` — or better, trace one call: put a breakpoint in
`engine_score_weighted_candidate` (`engine.cpp:1335`) with `pdb` and watch the arguments arrive.

**Check:** you can trace `weighted_score_candidate("E0")` from the Python method
(`fast_engine.py:347`) through ctypes into `score_weighted_impl(-1 → candidate_idx)`
(`engine.cpp:742`) and back.

---

## Step 3 — Guided code tour of `engine.cpp` (2–4 h, tour: tab 3)

1,525 lines, one file, C++17. Read it in this order — each stop builds on the previous.
Line numbers verified against the current tree (engine sources unchanged since `aba1d6d`):

| # | Stop | Where | The idea |
|---|---|---|---|
| 1 | `EngineImpl` struct | :117 | The whole state object: member/provider arrays, county-local cell layout, provider buckets, reach index, mask/distance caches, roster bitsets. Data-oriented — no inheritance, no polymorphism. |
| 2 | `EvictGate` + `kChordBand` | :110, :96 | RAII thread-safety guard; the squared-chord-vs-haversine boundary slack (~6 µm on the ground) that lets the coverage gate be a dot product instead of a transcendental. |
| 3 | `engine_build` | :897 | Counting-sort buckets, reach-index construction (S5), parallel with per-thread buffers merged lock-free. Determinism is a hard requirement — order of operations is fixed. |
| 4 | `mask_for` / `dist_for` | :273 / :420 | Lazy materialization: masks are computed on first request per (entity, cell), byte-capped cache with hit/miss counters; distance rows are `uint16` hundredths-of-a-mile, clamped at the county radius. |
| 5 | The scores | :376, :675, :742 | `score_with_extra` (adequacy), `score_distance` (access), `score_weighted_impl` (the combined objective). Note `cell_covered_with` (:336) — candidate gain without any rebuild. |
| 6 | `union_apply` + add/remove | :351, :1245, :1303 | The S3 refcount: bits are reference-counted so remove only clears what nothing else covers. This is the fix for "remove one entity → recompute everything." |
| 7 | Threading + serialization | :897 body, :1394–:1412 | Where threads are and aren't used; the on-disk cache format (S6). |

**Run alongside:** open `engine_tour.html` tab 3 — each stop has the verbatim excerpt,
annotated with what changed and why.

**Check:** you can answer *why masks are county-local* (words are sized `ceil(county_members/64)`,
so the dense national matrix's dead words never exist) and *why the distance cache is per
(entity, county, specialty)* (S4 — a provider's distance row is only meaningful for the
specialties it serves).

---

## Step 4 — Design history: how it got this shape (1–2 h, tour: tab 4)

| Read | The story |
|---|---|
| `docs/HISTORY.md` §2 (S1–S9) | Every optimization with its measurement: S2 county-local masks (SE-Michigan 1.00 → 0.28 ms/candidate), S3 union refcounts (score phase 0.013 → <0.001 s), S4 distance down (CA remove 24.9 s → 0.006 s), S5 reach index, S6 disk cache, S8 scale budgets. |
| `engine/bench/baseline_2026-12-08.txt` | Current real-data numbers: five networks, candidate deltas 1.5–4.5 ms end-to-end through the bridge; TX worst at 4.49 ms/cand; all `match True`. |
| `git show d09df97` | The numpy parity reference retired — owner decision "keep it simple"; the engine is the only scoring implementation. |
| `git show aba1d6d` | Dead eligible-list store dropped: bundles 174/398 → 63/79 MB, RSS −414 MB. |

**The meta-lesson:** every step followed the same loop — *measure on real data → find the
dominant cost → restructure the data layout, not the algorithm → re-measure → pin a test or
budget*. The retired parity gates were replaced by structural gates (`test_s3_union_parity.py`,
`test_s6_disk_cache.py`, scale budgets in `test_network_scale.py`).

**Check:** you can pick any S-item and say what the dominant cost was *before* it.

---

## Step 5 — Hands-on lab (half day, tour: tab 5)

### 5a. Build and bench it yourself

```bash
cd engine/native
cmake -B build -G "Unix Makefiles" -DCMAKE_BUILD_TYPE=Release
cmake --build build            # → build/libengine.dylib
cd ../.. && source .venv/bin/activate
python tools/bench_scoring_engine.py   # compare against baseline_2026-12-08.txt
```

Then instrument: in any session, `engine.cache_stats()` after scoring a network — watch
mask-cache hits/misses climb and confirm the cap evicts.

### 5b. Write the ~100-line numpy mini-engine

Reproduce the coverage semantics **from `engine.h` alone** (that's the point — the header is
the spec):

1. Given members, providers (lat/lon, specialty, entity), cells (state, county, specialty,
   radius): for each (entity, cell), mark covered = any matching-specialty provider within
   `radius_mi` (haversine, `R = 3958.8` mi).
2. Adequacy = mean over cells of `covered_c / members_c` × 100.
3. Access = mean over cells of `max(0, 1 − d/r)` × 100, `d` = min distance capped at `r`.
4. Validate against the live engine on a small network from `data/roster.db`
   (`python tools/build_database.py` if you need one — synthetic, seconds).

Gotchas you'll hit (all documented in the source): distance is capped at the county clamp;
providers are scoped by *reach*, never geographically (S5); the adequacy denominator is
members *in the cell*, and cells are per (state, county, specialty).

### 5c. A small C++ exercise (optional but recommended)

Write `mini_engine.cpp` (~60 lines): given two `std::vector<uint64_t>` masks, implement
OR + Kernighan popcount (`while (bits) { bits &= bits - 1; ++count; }`), then a refcounted
add/remove over a tiny fixture. Compile with the same flags as `CMakeLists.txt`
(`-O3 -Wall -Wextra`, C++17). You now speak the engine's dialect.

**Lab check:** your mini-engine's adequacy matches `NativeEngine.score()` to ≥6 decimals on
the same network, and you can explain every mismatch you had to fix.

---

## Verification checklist

You "know" the engine when you can answer all of these without looking:

1. Why is a candidate evaluation just `cand & ~union` + popcount, and why does that make the
   optimizer's inner loop cheap?
2. What does `union_refs` protect against, and which S-item introduced it?
3. Why are masks county-local, and what did the dense layout cost before that?
4. What is `kChordBand` protecting, and what happens to a pair inside the band?
5. Why does `engine_deserialize` not restore the roster — and who replays it?
6. What invalidates the warm-engine LRU in `web_app.py` (`_score_network`)?
7. Why was the numpy parity reference retired, and what replaced it as the guard?
8. Where does the GIL sit relative to a scoring call, and why does it not matter here?

---

## File map

| File | Lines | Role |
|---|---|---|
| `engine/native/engine.h` | 133 | The C ABI — the spec (22 functions) |
| `engine/native/engine.cpp` | 1,525 | The whole engine, one file, C++17 |
| `engine/native/CMakeLists.txt` | 15 | Build: `-O3 -Wall -Wextra`, shared lib |
| `src/roster_optimizer/fast_engine.py` | 438 | ctypes bridge — the only Python-side engine user |
| `tools/bench_scoring_engine.py` | — | Bench harness behind the baselines |
| `engine/bench/baseline_2026-12-08.txt` | — | Current real-data numbers (5 networks) |
| `docs/PLAN.md` §4 | — | Scoring contract (three scores, register, cost model) |
| `docs/HISTORY.md` §2 | — | S1–S9 decision log with measurements |
| `tests/test_s3_union_parity.py` | — | Gate: union/OR semantics |
| `tests/test_s6_disk_cache.py` | — | Gate: disk cache round-trip |
| `tests/test_network_scale.py` | — | Manual scale script (not collected; re-point network ids first) |

**Current state (2026-12-09):** suite is 55 tests (`python -m pytest tests/`); the C++ bench
binary is still open work (the Python bench harness is the reference); S7b deferred.
