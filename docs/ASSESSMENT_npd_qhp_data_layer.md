# Data Layer Assessment — CMS NPD as the Universe, CMS QHP Census as the Membership

**Date:** 2026-11-30 · **Verdict:** Both are usable. The mapping to the eight-table schema is clean
except for two structural gaps (provider coordinates and entity grouping) that have proven workarounds.
Michigan is the natural first scope. All numbers below were measured today, not estimated.

> **Evidence document — kept as a record.** The measurements below (2026-11-30) remain the basis
> of the data layer; counts have moved slightly since (national entities: 264,731 — the builder
> re-ran), and it was written against the then-eight-table schema (the schema is now thirteen
> tables, `SCHEMA_VERSION = 10`). Both structural gaps it named were worked around: provider
> coordinates via the ZIP-centroid fallback with a `location_confidence` flag, and entity grouping
> via the org-NPI/solo tail + mirror families. Superseded plan editions it references are retired;
> full text in git.

---

## 1. The two sources (verified live 2026-11-30)

| | Healthcare universe | Membership population |
|---|---|---|
| **Source** | CMS **National Provider Directory** (NPD) — `https://directory.cms.gov/downloads/06-Practitioner.ndjson.zst` | CMS **QHP Population Sample File (PY2025)** — the network-adequacy population model, page: `https://www.qhpcertification.cms.gov/QHP/applicationmaterials/Network-Adequacy` (download sits behind the portal SPA) |
| **Format** | zstd NDJSON, FHIR resources | CSV, ~2.1M sample points with lat/lon |
| **Size** | ~845 MB compressed; full scan **today: 7,538,602 records** (all `active: true`) | **2,166,060 rows** (already ingested in `healthcare-desert/data/healthcare.db`) |
| **Freshness** | `meta.lastUpdated` = 2026-11-03 | PY2025 vintage |
| **Access** | No auth; `curl -L` follows signed redirects | Ingest already done by `healthcare-desert/scripts/ingest_qhp_population.py` |
| **Coverage** | National | **51 states, 3,141 counties, 2.17M points** |

### NPD bulk inventory (all nine resources pulled 2026-11-30; sizes compressed)

| Resource | Size | Records | State |
|---|---|---|---|
| 01-Organization | 287 MB | **2,074,486** | NPI Type-2 orgs: legal name, address, pseudo-EIN |
| 02-Location | 194 MB | **2,569,108** | address + **`position.latitude/longitude`** |
| 03-Endpoint | 52 MB | 1,269,382 | messaging — not needed |
| 04-InsurancePlan | — | **0 (empty stub)** | not published |
| 05-CoverageArea | — | **0 (empty stub)** | not published |
| 06-Practitioner | 845 MB | **7,538,602** | the universe |
| 07-PractitionerRole | 901 MB | **11,192,937** | **the join table** (see below) |
| 08-Network | — | **0 (empty stub)** | not published |
| 09-NetworkCoverageArea | — | **0 (empty stub)** | not published |

The four empty stubs are the payer-network half of NPD — CMS has not published it yet.
Everything the optimizer needs is live.

The QHP file is already a solved problem: the provider-desert project ingested it in full
(`population_samples` table). Michigan holds **53,839 sample points across 83 counties / 1,169 ZIPs**.

### NPD Practitioner record (verified shape)

| Field | Present? | Notes |
|---|---|---|
| NPI | ✅ | `identifier[]`, system `.../npi` |
| active | ✅ | **every published record is active** — no active filter needed |
| name | ✅ | given/family |
| address | ✅ | `physical` + `postal`, city/state/ZIP — **no county, no lat/lon** |
| specialty | ✅ | `qualification[].coding` — NUCC taxonomy codes **plus degree codes (MD, NP, DO, PA) mixed in** |
| flags | ✅ | `cms-identity-verified` (45 total — useless), `cms-medicare-enrollment` (2,979,942), `hhs-in-exclusion-list` (**7,715**), `cms-aligned-with-data-network` |
| → Location link | ✅ via PractitionerRole | **79.5% of the 11,192,937 roles carry `location[]` refs** (full-scan verified 2026-11-30). Locations carry `position.lat/lon` |
| → Organization link | ✅ via PractitionerRole | **86.8% of roles carry `organization` ref** (NPI-based, resolves to 01-Organization legal name). `specialty` on roles: 2,979,859 |

> Correction 2026-11-30: the earlier notes ("PractitionerRole useless — practitioner +
> endpoint only") came from `head -3` samples that happened to be minimal records. A full
> scan of all 11.19M roles shows the join table is the strongest resource in NPD.

### Michigan slice (measured by streaming the whole file)

| Metric | Value |
|---|---|
| MI practitioners (physical work address in MI) | **260,770** |
| MI on HHS exclusion list | 288 (drop) |
| MI distinct ZIPs | 713 |
| Top specialties (qualification counts) | 207R00000X internal med 11,940 · 207Q00000X family med 10,367 · 163W00000X RN 10,370 · 1223G0001X dentist 7,433 · 363A00000X PA 10,852 |
| Address-quality caution | Farmington Hills alone carries 37,101 practitioners — billing-aggregator addresses; ZIP-centroid placement puts those providers where the *mail* is, not where they practice |

---

## 2. Mapping to the eight-table schema

| roster_optimizer | Real-data source | Transform |
|---|---|---|
| `members` (id, state, county, lat, lon) | **QHP `population_samples`** | 1:1 — point → member. Normalize: state `MI`→`mi`; county name lowercase; their `county_fips` is the 3-digit **county** part, state is separate. Wayne 8,762 · Washtenaw 1,469 samples |
| `providers` (entity_id, specialty, lat, lon, state, county, effectiveness, efficiency) | **NPD Practitioner** | NPI → provider; specialty from NUCC codes (see §4); lat/lon via **ZIP→centroid** (§3); county via **ZIP→majority-county from the QHP file itself** (§3); effectiveness/efficiency = `NULL` (§5) |
| `entities` (name, lobs) | **NPPES org-name join** (see §3) | NPD has no grouping key — the one real design decision |
| `cells` (state, county, specialty → radius_mi) | **healthcare-desert `requirements` + QHP `countyclass`** | requirements = CMS/state-benchmarked distance by county-tier × NUCC specialty; QHP `countyclass` gives each county its tier (C/I/L/M/R). `fix_county_types.py` already does the 5→3 tier mapping. Deterministic generation for any county set |
| `weights`, `roster`, `runs`, `build_info` | unchanged | weights drop to access+distance (§5) |

### PractitionerRole join measurement (MI, end-to-end, 2026-11-30)

| Measurement | Value |
|---|---|
| MI practitioners → roles | 359,693 roles for 260,770 practitioners |
| with location refs → resolvable coords | **103,910 → 103,858 (39.8% of all)** |
| coords physically in MI | 100,448 |
| distinct locations referenced (MI) | 50,605 — 99.7% carry `position` |
| with org refs | 107,024 (41.0%) → **26,497 distinct orgs** |
| nationwide: practitioners appearing in roles | **3,495,941 / 7,538,602 (46.4%)** |
| nationwide: distinct orgs / locations referenced | 928,437 / 932,444 |

So ~40% of the universe attaches to **exact site coordinates**; the rest fall back to
ZIP-centroids (from the QHP crosswalk) with a confidence flag. Sanity sample coords land in
Lansing/Grand Rapids/Sterling Heights/Gray as expected.

## 3. The gaps, restated (PractitionerRole is the join table)

1. **Coordinates:** PractitionerRole.location (79.5% of roles) → Location.position = exact
   site lat/lon. For the ~60% without: ZIP→centroid from the QHP file itself
   (the `ingest_nppes.py` crosswalk pattern). Confidence flagged per provider.
2. **County:** derived from ZIP→majority-county (QHP crosswalk) for every provider — works
   for site-coord and centroid rows alike.
3. **Entity grouping:** PractitionerRole.organization (86.8% of roles) → 01-Organization
   legal name. **No NPPES join needed** (earlier recommendation retracted). Tail decision:
   org+solo vs org-only — see `PLAN_national_real_data.md` §3.

## 4. Specialty normalization (CORRECTED 2026-11-30, full-file scan)

`qualification[]` mixes NUCC taxonomy with degree codes (`MD`, `NP`, `DO`, `PA`) and non-standard
entries. Two findings from scanning the full Practitioner + PractitionerRole files:

1. **NPD's taxonomy is genuine NUCC** — its own `code→display` labels confirm it
   (`208000000X` = "Pediatrics Physician", `2084P0800X` = "Psychiatry Physician",
   `2084N0400X` = "Neurology Physician"). The healthcare-desert `requirements` table's
   **NUCC column is wrong** (it labels `208000000X` "Family Medicine", `208500000X` "Pediatrics").
   The benchmark that is actually CMS/state-benchmarked is the specialty **name + radius**, so we
   map by name and carry the radii independently.
2. **Primary care uses the 207\* physician trees** (confirmed counts, full file):
   `207R00000X` internal medicine 360,314 · `207Q00000X` family medicine 322,083 ·
   `207V00000X` OB/GYN 91,215 · `207RC0000X`+`207RI0*` cardiovascular (cardiology) ~58k ·
   `207X00000X` orthopedic surgery 54,863 · `208000000X`+`2080*` pediatrics ~174k+subspecialties ·
   `2084P080*X` psychiatry ~117k · `2084N*`/`2084V0102X`/`2084E0001X` neurology ~48k.

The builder's `SPEC_FAMILIES` map (tools/build_real_database.py) encodes exactly this, most
specific first (a cardiologist's codes also match the internal-medicine tree).
`npi-web-pilot/mirror_families.json` turned out to be dedup noise for NPPES lookups, not needed.

## 5. What real data does to scoring (honest)

- **effectiveness/efficiency have no real values** (claims would be needed). With both constant,
  their weighted terms collapse to a constant — the objective is effectively **access + distance**
  until claims data exists. Set the weights to 0 rather than fake values.
- **Distance objective** is computed from the data itself — unaffected, works as-is.
- **QHP points are population-model samples, not your members.** Coverage % then means
  "share of modeled county population with a provider in threshold" — literally the metric CMS
  network adequacy uses. Defensible, but label it as population access, not member access.
- **Unweighted-mean scoring over real counties** now spans very different county sizes — the
  stratification caveat in PLAN.md §2.2 gets real. Weight cells by county sample count, or keep
  unweighted and flag it.

## 6. Scale budget (arithmetic from today's measured counts; the 12 s build figure is from PLAN.md)

| Scenario | Providers | Members | Engine build today |
|---|---|---|---|
| Synthetic MI (current) | 13,710 | 7,307 | ~12 s (measured) |
| NPD MI, specialty-filtered to demo set | ~60–90 K est. | 53,839 (actual) | ~5–10 min extrapolated |
| NPD MI, full 260,770 | 260,482 | 53,839 (actual) | ~25–35 min extrapolated — interactive only after Phase 1.1 prune |

Bitset memory at full MI universe ≈ 260K entities × ~6.7 KB ≈ **~1.75 GB** (estimate) — fits, but
Phase 1.1 (county+specialty prune) and 1.2 (build-once cache) remain the gate. The PLAN's ordering
(Phase 1 before real data) is confirmed, and NPD's specialty-pure practitioner entities prune well.

## 7. Proposed pipeline

```
tools/build_real_database.py
  --npd 06-Practitioner.ndjson.zst   (streamed zstd+json, filter state=MI, drop exclusions)
  --qhp  <QHP PY2025 csv>            (members + ZIP centroid/county crosswalk)
  --nppes <nppes flat csv>           (entity names via NPI join — option A)
  --requirements <healthcare.db>     (cells: tier × NUCC → radius, QHP countyclass → tier)
  --layout real_michigan
→ data/roster_real.db  (same eight tables + build_info fingerprint → Phase 1.2 cache keys off it)
```

Sequencing: **Phase 1.1–1.2 → real MI layout → geography picker gains `real-michigan`** → national
NPD ingest rides the same code path. Members stay real (QHP) — that is the headline change from the
deferred Phase 4 ("members stay synthetic") and improves realism.

## 8. Open decisions (owner's call)

1. Entity grouping A vs B (§3) — A keeps extension economics.
2. Demo specialty set vs the full NUCC set — start with the 8–11 the requirements table covers.
3. Cell scoring: unweighted mean vs sample-count-weighted (§5).
4. NPPES join adds a second download (~300 MB monthly) — accept, or start with option B for a quick spike?

## 9. Corrections to PLAN.md Phase 4 (measured today)

- Practitioner file: **7,538,602 records**, not ~10M; **every record is already active**.
- `cms-identity-verified` is effectively always false (45 true nationwide) — drop it from plans.
- Location file confirmed at **2,569,108** records, no practitioner link (as planned).
- Members no longer "stay synthetic": QHP PY2025 census (2.17M points) becomes the member source.
