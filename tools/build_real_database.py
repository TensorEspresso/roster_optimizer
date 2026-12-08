#!/usr/bin/env python3
"""Build the REAL data-layer database (schema v3) from CMS NPD + CMS QHP census.

Pipeline (see docs/PLAN.md Phase 1):

  sources (data/sources/)                       staging (in the output DB)
  ----------------------                        --------------------------
  01-Organization.ndjson.zst   --stream-->      stg_org
  02-Location.ndjson.zst       --stream-->      stg_loc
  06-Practitioner.ndjson.zst   --stream-->      stg_pract   (NUCC -> 8 specialties)
  07-PractitionerRole.ndjson.zst --stream-->    stg_role    (practitioner -> org, locations)
  QHP population sample (attached sqlite)  -->  members + stg_zip_centroid/stg_zip_geo

  assembly (SQL): provider coords = first role location with position ('site', ~40%)
  else QHP ZIP centroid ('zip_centroid'); county/state = ZIP majority county;
  entity = org (name via 01) else solo practitioner; cells = member counties x the 8
  specialties with radii from county tier (C -> urban, M/I -> suburban, R/L -> rural);
  counties = the county -> county-type map from the same classes (schema v10).

Usage:
    python tools/build_real_database.py [--db data/roster_real.db]
        [--sources data/sources] [--qhp-db ~/projects/healthcare-desert/data/healthcare.db]
        [--limit N]        smoke: stream only the first N records of each NPD file
        [--keep-staging]   keep the staging tables (bigger DB, faster re-assembly)
"""

from __future__ import annotations

import argparse
import hashlib
import io
import json
import re
import sqlite3
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from roster_optimizer.schema import SCHEMA_VERSION, create_schema, drop_schema  # noqa: E402

# --- the locked v1 specialty set (docs/PLAN.md §2.3): the 8 benchmarked specialties.
# Mapped by REAL NUCC taxonomy semantics (verified against NPD's own code→display labels
# 2026-11-30 — the healthcare-desert `requirements` NUCC column is wrong; the benchmark
# is the specialty NAME + radius, which we carry per name in RADII below).
# Order matters: most specific first (a cardiologist's codes also match the IM tree).
SPEC_FAMILIES = [
    (re.compile(r"^207RC0000X$|^207RI0001X$|^207RI0200X$"), "cardiology"),
    (re.compile(r"^2084P080[0-9]X$"), "psychiatry"),
    (re.compile(r"^2084N040[0-9]X$|^2084V0102X$|^2084E0001X$"), "neurology"),
    (re.compile(r"^207X"), "orthopedics"),
    (re.compile(r"^207V"), "obstetrics_gynecology"),
    (re.compile(r"^2080"), "pediatrics"),
    (re.compile(r"^207R"), "internal_medicine"),
    (re.compile(r"^207Q"), "family_medicine"),
]
SPECIALTY_NAMES = [name for _, name in SPEC_FAMILIES]

# CMS/state-benchmarked radii (measured from healthcare-desert `requirements`, 2026-11-30)
RADII = {
    "urban":    {"family_medicine": 10, "internal_medicine": 10, "neurology": 25, "psychiatry": 25,
                 "cardiology": 15, "pediatrics": 12, "obstetrics_gynecology": 15, "orthopedics": 15},
    "suburban": {"family_medicine": 15, "internal_medicine": 15, "neurology": 45, "psychiatry": 45,
                 "cardiology": 30, "pediatrics": 20, "obstetrics_gynecology": 25, "orthopedics": 30},
    "rural":    {"family_medicine": 30, "internal_medicine": 30, "neurology": 60, "psychiatry": 60,
                 "cardiology": 45, "pediatrics": 35, "obstetrics_gynecology": 40, "orthopedics": 45},
}
# CMS QHP 5-tier class scale, validated against ERS RUCC 2023 (healthcare-desert
# scripts/fix_county_types.py): L = largest metro, M = mid-size urban, I = intermediate,
# R = rural-adjacent, C = core/tiny rural. -> 3-tier model: L,M urban; I suburban; R,C rural.
TIER_BY_CLASS = {"L": "urban", "M": "urban", "I": "suburban", "R": "rural", "C": "rural"}

NPI_SYSTEM = "http://terminology.hl7.org/NamingSystem/npi"
EXCL_URL_MARK = "hhs-in-exclusion-list"
QHP_DEFAULT = Path.home() / "projects/healthcare-desert/data/healthcare.db"

STAGING_TABLES = ("stg_org", "stg_loc", "stg_pract", "stg_role", "stg_zip_centroid",
                  "stg_zip_geo", "stg_county_tier", "stg_site", "stg_porg", "stg_prov_src",
                  "stg_entity_org", "spec_radii")


def log(msg: str) -> None:
    print(f"[{time.strftime('%H:%M:%S')}] {msg}", flush=True)


def ndjson(path: Path, limit: int | None = None):
    """Stream parsed NDJSON records from a .zst file (never loads the whole file)."""
    proc = subprocess.Popen(["zstd", "-dc", str(path)], stdout=subprocess.PIPE,
                            stderr=subprocess.DEVNULL, bufsize=1 << 20)
    assert proc.stdout is not None
    count = 0
    try:
        for line in io.TextIOWrapper(proc.stdout, encoding="utf-8", errors="replace"):
            if limit is not None and count >= limit:
                break
            count += 1
            try:
                yield json.loads(line)
            except json.JSONDecodeError:
                continue
            if limit is not None and count >= limit:
                break
    finally:
        proc.stdout.close()
        proc.kill()
        proc.wait()


def ref_last(ref: str | None) -> str | None:
    """'Practitioner/Practitioner-1104180975' -> 'Practitioner-1104180975'."""
    if not ref:
        return None
    return ref.rsplit("/", 1)[-1] or None


def npi_from(rec: dict) -> int | None:
    for ident in rec.get("identifier") or []:
        if ident.get("system") == NPI_SYSTEM:
            val = (ident.get("value") or "").strip()
            if val.isdigit():
                return int(val)
    tail = (rec.get("id") or "").rsplit("-", 1)[-1]
    return int(tail) if tail.isdigit() else None


def first_address(rec: dict, want_postal: bool = False) -> dict | None:
    addr = rec.get("address")
    if isinstance(addr, dict):
        return addr
    if isinstance(addr, list) and addr:
        if want_postal:
            for a in addr:
                if a.get("use") == "postal" or a.get("type") == "postal":
                    return a
        return addr[0]
    return None


def zip5_of(addr: dict | None) -> str | None:
    if not addr:
        return None
    pc = (addr.get("postalCode") or "").strip()
    return pc[:5] if re.fullmatch(r"\d{5}", pc[:5] or "") else None


# ---------------------------------------------------------------- staging ingest ----

def ingest_org(path: Path, conn: sqlite3.Connection, limit: int | None) -> None:
    conn.execute("CREATE TABLE stg_org (ref TEXT PRIMARY KEY, name TEXT, npi INTEGER)")
    batch, total = [], 0
    for rec in ndjson(path, limit):
        name = (rec.get("name") or "").strip().upper()
        batch.append((rec.get("id"), name or None, npi_from(rec)))
        if len(batch) >= 200_000:
            conn.executemany("INSERT OR IGNORE INTO stg_org VALUES (?,?,?)", batch)
            total += len(batch)
            batch = []
            if total % 2_000_000 == 0:
                log(f"  org {total:,}")
    conn.executemany("INSERT OR IGNORE INTO stg_org VALUES (?,?,?)", batch)
    conn.commit()
    log(f"stg_org: {total + len(batch):,} records")


def ingest_loc(path: Path, conn: sqlite3.Connection, limit: int | None) -> None:
    conn.execute("CREATE TABLE stg_loc (ref TEXT PRIMARY KEY, lat REAL, lon REAL, zip5 TEXT)")
    batch, total, kept = [], 0, 0
    for rec in ndjson(path, limit):
        total += 1
        pos = rec.get("position") or {}
        lat, lon = pos.get("latitude"), pos.get("longitude")
        if lat is None or lon is None:
            continue
        addr = first_address(rec)
        batch.append((rec.get("id"), float(lat), float(lon), zip5_of(addr)))
        kept += 1
        if len(batch) >= 200_000:
            conn.executemany("INSERT OR IGNORE INTO stg_loc VALUES (?,?,?,?)", batch)
            batch = []
    conn.executemany("INSERT OR IGNORE INTO stg_loc VALUES (?,?,?,?)", batch)
    conn.commit()
    log(f"stg_loc: {kept:,} with position (of {total:,})")


def ingest_role(path: Path, conn: sqlite3.Connection, limit: int | None) -> None:
    conn.execute("CREATE TABLE stg_role (pr_npi INTEGER, org_ref TEXT, loc_ref TEXT)")
    batch, total, kept = [], 0, 0
    for rec in ndjson(path, limit):
        total += 1
        pr = ref_last((rec.get("practitioner") or {}).get("reference"))
        if not pr:
            continue
        tail = pr.rsplit("-", 1)[-1]
        if not tail.isdigit():
            continue
        pr_npi = int(tail)
        org = ref_last((rec.get("organization") or {}).get("reference")) if rec.get("organization") else None
        locs = [(loc.get("reference") and ref_last(loc.get("reference"))) or None
                for loc in (rec.get("location") or [])]
        locs = [ref for ref in locs if ref]
        if locs:
            for ref in locs:
                batch.append((pr_npi, org, ref))
                kept += 1
        elif org:
            batch.append((pr_npi, org, None))
            kept += 1
        if len(batch) >= 200_000:
            conn.executemany("INSERT INTO stg_role VALUES (?,?,?)", batch)
            batch = []
            if total % 2_000_000 < 200_000:
                log(f"  role {total:,} records -> {kept:,} edges")
    conn.executemany("INSERT INTO stg_role VALUES (?,?,?)", batch)
    conn.commit()
    log(f"stg_role: {kept:,} edges from {total:,} role records")


def ingest_pract(path: Path, conn: sqlite3.Connection, limit: int | None) -> None:
    conn.execute("CREATE TABLE stg_pract (npi INTEGER PRIMARY KEY, name TEXT, zip5 TEXT, "
                 "spec TEXT, excluded INTEGER NOT NULL DEFAULT 0)")
    batch, total, excluded, with_spec = [], 0, 0, 0
    for rec in ndjson(path, limit):
        total += 1
        npi = npi_from(rec)
        if npi is None:
            continue
        excluded_flag = 0
        for ext in rec.get("extension") or []:
            if EXCL_URL_MARK in (ext.get("url") or "") and ext.get("valueBoolean"):
                excluded_flag = 1
                break
        spec = None
        matched = set()
        for qual in rec.get("qualification") or []:
            for coding in (qual.get("code") or {}).get("coding") or []:
                code = coding.get("code") or ""
                if code.isdigit():  # legacy all-numeric NPPES taxonomy — not NUCC-alphanumeric
                    continue
                for i, (pat, _name) in enumerate(SPEC_FAMILIES):
                    if pat.search(code):
                        matched.add(i)
                        break
        if matched:
            spec = SPEC_FAMILIES[min(matched)][1]  # most specific family wins
        names = rec.get("name") or []
        person = None
        for nm in names:
            if nm.get("use") == "official":
                person = nm
                break
        person = person or (names[0] if names else None)
        name = None
        if person:
            family = (person.get("family") or "").strip().title()
            given = ((person.get("given") or [""])[0] or "").strip().title()
            name = f"{family}, {given}".strip(", ") or None
        zip5 = zip5_of(first_address(rec, want_postal=True))
        if excluded_flag:
            excluded += 1
        if spec:
            with_spec += 1
        batch.append((npi, name, zip5, spec, excluded_flag))
        if len(batch) >= 200_000:
            conn.executemany("INSERT OR REPLACE INTO stg_pract VALUES (?,?,?,?,?)", batch)
            batch = []
    conn.executemany("INSERT OR REPLACE INTO stg_pract VALUES (?,?,?,?,?)", batch)
    conn.commit()
    log(f"stg_pract: {total:,} (in-8-specialties {with_spec:,}, excluded {excluded:,})")


def ingest_qhp(conn: sqlite3.Connection, qhp_db: Path) -> None:
    conn.execute("ATTACH DATABASE ? AS hd", (str(qhp_db),))
    conn.execute("""
        INSERT INTO members (state, county, lat, lon)
        SELECT lower(state_fips), lower(county_name), lat, lon
        FROM hd.population_samples
    """)
    conn.commit()
    n = conn.execute("SELECT COUNT(*) FROM members").fetchone()[0]
    log(f"members: {n:,} from QHP population_samples")

    conn.execute("CREATE TABLE stg_zip_centroid (zip5 TEXT PRIMARY KEY, lat REAL, lon REAL)")
    conn.execute("""
        INSERT INTO stg_zip_centroid
        SELECT zip_code, AVG(lat), AVG(lon) FROM hd.population_samples
        WHERE zip_code IS NOT NULL GROUP BY zip_code
    """)
    conn.execute("""
        CREATE TABLE stg_zip_geo (zip5 TEXT PRIMARY KEY, county TEXT, state TEXT, county_class TEXT)
    """)
    conn.execute("""
        INSERT INTO stg_zip_geo
        SELECT zip5, county, state, county_class FROM (
            SELECT zip_code AS zip5, lower(county_name) AS county, lower(state_fips) AS state,
                   county_class,
                   ROW_NUMBER() OVER (PARTITION BY zip_code
                                      ORDER BY COUNT(*) DESC, lower(county_name)) AS rn
            FROM hd.population_samples
            WHERE zip_code IS NOT NULL
            GROUP BY zip_code, lower(county_name), lower(state_fips), county_class
        ) WHERE rn = 1
    """)
    conn.execute("""
        CREATE TABLE stg_county_tier (state TEXT, county TEXT, tier TEXT, PRIMARY KEY (state, county))
    """)
    conn.execute("""
        INSERT INTO stg_county_tier
        SELECT state, county, COALESCE(tier_raw, 'rural')
        FROM (
            SELECT lower(state_fips) AS state, lower(county_name) AS county,
                   CASE county_class WHEN 'L' THEN 'urban' WHEN 'M' THEN 'urban'
                        WHEN 'I' THEN 'suburban' WHEN 'R' THEN 'rural' WHEN 'C' THEN 'rural'
                        ELSE NULL END AS tier_raw,
                   ROW_NUMBER() OVER (PARTITION BY lower(state_fips), lower(county_name)
                                      ORDER BY COUNT(*) DESC) AS rn
            FROM hd.population_samples
            GROUP BY lower(state_fips), lower(county_name), county_class
        ) WHERE rn = 1
    """)
    conn.commit()
    conn.execute("DETACH DATABASE hd")
    zips = conn.execute("SELECT COUNT(*) FROM stg_zip_geo").fetchone()[0]
    counties = conn.execute("SELECT COUNT(*) FROM stg_county_tier").fetchone()[0]
    log(f"stg_zip_geo: {zips:,} ZIPs · stg_county_tier: {counties:,} counties")


# ------------------------------------------------------------------- assembly ----

def assemble(conn: sqlite3.Connection) -> None:
    log("assembly: joining staging ...")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_stg_role_pr ON stg_role(pr_npi)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_stg_role_loc ON stg_role(loc_ref)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_stg_role_org ON stg_role(org_ref)")

    conn.execute("""
        CREATE TABLE stg_site AS
        SELECT r.pr_npi, MIN(l.ref) AS loc_ref
        FROM stg_role r JOIN stg_loc l ON l.ref = r.loc_ref
        GROUP BY r.pr_npi
    """)
    conn.execute("""
        CREATE TABLE stg_porg AS
        SELECT pr_npi, MIN(org_ref) AS org_ref
        FROM stg_role WHERE org_ref IS NOT NULL GROUP BY pr_npi
    """)
    conn.commit()

    conn.execute("""
        CREATE TABLE stg_prov_src AS
        SELECT p.npi, p.name, p.spec,
               COALESCE(l.lat, zc.lat) AS lat,
               COALESCE(l.lon, zc.lon) AS lon,
               COALESCE(g1.county, g2.county) AS county,
               COALESCE(g1.state, g2.state)  AS state,
               CASE WHEN s.loc_ref IS NOT NULL THEN 'site' ELSE 'zip_centroid' END AS conf,
               po.org_ref
        FROM stg_pract p
        LEFT JOIN stg_site s        ON s.pr_npi = p.npi
        LEFT JOIN stg_loc l         ON l.ref = s.loc_ref
        LEFT JOIN stg_zip_geo g1    ON g1.zip5 = l.zip5
        LEFT JOIN stg_zip_geo g2    ON g2.zip5 = p.zip5
        LEFT JOIN stg_zip_centroid zc ON zc.zip5 = p.zip5
        LEFT JOIN stg_porg po       ON po.pr_npi = p.npi
        WHERE p.spec IS NOT NULL AND p.excluded = 0
    """)
    conn.execute("CREATE INDEX IF NOT EXISTS idx_prov_src_org ON stg_prov_src(org_ref)")
    conn.commit()
    total = conn.execute("SELECT COUNT(*) FROM stg_prov_src").fetchone()[0]
    placed = conn.execute("SELECT COUNT(*) FROM stg_prov_src WHERE county IS NOT NULL AND lat IS NOT NULL AND lon IS NOT NULL").fetchone()[0]
    log(f"stg_prov_src: {total:,} practitioners in the 8 specialties · {placed:,} placeable")

    # --- entities: orgs first (ids 1..n), solo practitioners use their NPI as entity id ---
    org_rows = conn.execute("""
        SELECT DISTINCT s.org_ref, COALESCE(o.name, 'Organization ' || s.org_ref), o.npi
        FROM stg_prov_src s LEFT JOIN stg_org o ON o.ref = s.org_ref
        WHERE s.org_ref IS NOT NULL
    """).fetchall()
    seen_names: dict[str, int] = {}
    entity_batch, org_map_batch = [], []
    for i, (ref, name, npi_org) in enumerate(sorted(org_rows), start=1):
        name = name or f"Organization {ref}"
        if name in seen_names:  # alias collision — disambiguate with the ref
            name = f"{name} ({ref})"
        seen_names[name] = i
        entity_batch.append((i, name, "[]", "org", npi_org))
        org_map_batch.append((ref, i))
    conn.executemany("INSERT INTO entities (id, name, lobs, kind, npi_org) VALUES (?,?,?,?,?)",
                     entity_batch)
    conn.execute("CREATE TABLE stg_entity_org (org_ref TEXT PRIMARY KEY, entity_id INTEGER)")
    conn.executemany("INSERT INTO stg_entity_org VALUES (?,?)", org_map_batch)
    log(f"entities: {len(entity_batch):,} orgs")

    conn.execute("""
        INSERT OR IGNORE INTO entities (id, name, lobs, kind, npi_org)
        SELECT npi, COALESCE(name, 'Practitioner') || ' (' || npi || ')', '[]', 'solo', NULL
        FROM stg_prov_src
        WHERE org_ref IS NULL AND county IS NOT NULL AND lat IS NOT NULL AND lon IS NOT NULL
    """)
    solo = conn.execute("SELECT COUNT(*) FROM entities WHERE kind = 'solo'").fetchone()[0]
    log(f"entities: + {solo:,} solo practitioners")

    conn.execute("""
        INSERT INTO providers (id, entity_id, specialty, state, county, lat, lon,
                               effectiveness, efficiency, npi, location_confidence)
        SELECT ps.rowid,
               CASE WHEN ps.org_ref IS NULL THEN ps.npi ELSE eo.entity_id END,
               ps.spec, ps.state, ps.county, ps.lat, ps.lon, NULL, NULL, ps.npi, ps.conf
        FROM stg_prov_src ps
        LEFT JOIN stg_entity_org eo ON eo.org_ref = ps.org_ref
        WHERE ps.county IS NOT NULL AND ps.lat IS NOT NULL AND ps.lon IS NOT NULL
    """)
    conn.commit()
    prov = conn.execute("SELECT COUNT(*) FROM providers").fetchone()[0]
    site = conn.execute("SELECT COUNT(*) FROM providers WHERE location_confidence = 'site'").fetchone()[0]
    log(f"providers: {prov:,} (site {site:,} · zip_centroid {prov - site:,})")

    # --- cells: every member county x 8 specialties, radius from county tier ----
    conn.execute("CREATE TABLE spec_radii (tier TEXT, specialty TEXT, radius_mi REAL)")
    conn.executemany("INSERT INTO spec_radii VALUES (?,?,?)",
                     [(tier, spec, rad) for tier, specs in RADII.items() for spec, rad in specs.items()])
    conn.execute("""
        INSERT OR REPLACE INTO cells (state, county, specialty, radius_mi)
        SELECT t.state, t.county, r.specialty, r.radius_mi
        FROM stg_county_tier t JOIN spec_radii r ON r.tier = t.tier
    """)
    conn.commit()
    cells = conn.execute("SELECT COUNT(*) FROM cells").fetchone()[0]
    log(f"cells: {cells:,}")

    # --- counties (v10): the county -> county-type map. Copy stg_county_tier —
    # the very table the cells above are built from — so the network editor's
    # county-type radii score against the same tier assignment.
    conn.execute("DELETE FROM counties")
    conn.execute("INSERT INTO counties SELECT state, county, tier FROM stg_county_tier")
    conn.commit()
    counties = conn.execute("SELECT COUNT(*) FROM counties").fetchone()[0]
    log(f"counties: {counties:,} typed (urban/suburban/rural)")


def finalize(conn: sqlite3.Connection, keep_staging: bool) -> None:
    weights = [("efficiency", 0.0), ("effectiveness", 0.0)]  # no claims source — access is the metric
    conn.executemany("INSERT OR REPLACE INTO weights (metric, value) VALUES (?,?)", weights)
    conn.commit()
    if not keep_staging:
        for t in STAGING_TABLES:
            conn.execute(f"DROP TABLE IF EXISTS {t}")
        conn.commit()
        log("VACUUM ...")
        conn.execute("VACUUM")


def write_build_info(conn: sqlite3.Connection, sources: Path, qhp_db: Path, limit: int | None) -> str:
    h = hashlib.sha256()
    sums = sources / "SHA256SUMS"
    if sums.exists():
        h.update(sums.read_bytes())
    else:
        for p in sorted(sources.glob("*.ndjson.zst")):
            h.update(p.name.encode())
            with p.open("rb") as f:
                for chunk in iter(lambda: f.read(1 << 20), b""):
                    h.update(chunk)
    cfg = json.dumps({"specialty_families": {name: pat.pattern for pat, name in SPEC_FAMILIES},
                      "radii": RADII, "tier": TIER_BY_CLASS}, sort_keys=True)
    h.update(cfg.encode())
    fingerprint = h.hexdigest()

    def count(sql: str) -> str:
        return str(conn.execute(sql).fetchone()[0])

    info = {
        "schema_version": str(SCHEMA_VERSION),
        "fingerprint": fingerprint,
        "built_at": datetime.now(timezone.utc).isoformat(),
        "source": "cms-npd + cms-qhp" + (f" (limit {limit})" if limit else ""),
        "providers": count("SELECT COUNT(*) FROM providers"),
        "providers_site": count("SELECT COUNT(*) FROM providers WHERE location_confidence='site'"),
        "entities": count("SELECT COUNT(*) FROM entities"),
        "entities_org": count("SELECT COUNT(*) FROM entities WHERE kind='org'"),
        "entities_solo": count("SELECT COUNT(*) FROM entities WHERE kind='solo'"),
        "members": count("SELECT COUNT(*) FROM members"),
        "member_states": count("SELECT COUNT(DISTINCT state) FROM members"),
        "member_counties": count("SELECT COUNT(DISTINCT state || '|' || county) FROM members"),
        "cells": count("SELECT COUNT(*) FROM cells"),
        "counties": count("SELECT COUNT(*) FROM counties"),
        "roster_entities": count("SELECT COUNT(*) FROM roster"),
    }
    conn.executemany("INSERT OR REPLACE INTO build_info (key, value) VALUES (?,?)", list(info.items()))
    conn.commit()
    for k, v in info.items():
        print(f"  {k}: {v}")
    return fingerprint


def main() -> None:
    ap = argparse.ArgumentParser(
        description="Build the REAL data-layer DB (schema v3) from CMS NPD + QHP census")
    ap.add_argument("--db", default="data/roster_real.db")
    ap.add_argument("--sources", default="data/sources")
    ap.add_argument("--qhp-db", default=str(QHP_DEFAULT))
    ap.add_argument("--limit", type=int, default=None,
                    help="smoke: stream only the first N records of each NPD file")
    ap.add_argument("--keep-staging", action="store_true")
    args = ap.parse_args()

    sources = Path(args.sources)
    for f in ("01-Organization.ndjson.zst", "02-Location.ndjson.zst",
              "06-Practitioner.ndjson.zst", "07-PractitionerRole.ndjson.zst"):
        if not (sources / f).exists():
            sys.exit(f"Missing source {sources / f} — see docs/PLAN.md Phase 1.1")
    qhp_db = Path(args.qhp_db).expanduser()
    if not qhp_db.exists():
        sys.exit(f"Missing QHP census db {qhp_db} (healthcare-desert)")

    out = Path(args.db)
    out.parent.mkdir(parents=True, exist_ok=True)
    if out.exists():
        out.unlink()

    t0 = time.time()
    conn = sqlite3.connect(str(out))
    conn.execute("PRAGMA journal_mode=MEMORY")
    conn.execute("PRAGMA synchronous=OFF")
    conn.execute("PRAGMA temp_store=MEMORY")
    conn.execute("PRAGMA cache_size=-262144")

    try:
        drop_schema(conn)
        create_schema(conn)
        for t in STAGING_TABLES:
            conn.execute(f"DROP TABLE IF EXISTS {t}")
        conn.commit()

        log("staging: 01-Organization")
        ingest_org(sources / "01-Organization.ndjson.zst", conn, args.limit)
        log("staging: 02-Location")
        ingest_loc(sources / "02-Location.ndjson.zst", conn, args.limit)
        log("staging: 07-PractitionerRole")
        ingest_role(sources / "07-PractitionerRole.ndjson.zst", conn, args.limit)
        log("staging: 06-Practitioner")
        ingest_pract(sources / "06-Practitioner.ndjson.zst", conn, args.limit)
        log("staging: QHP census")
        ingest_qhp(conn, qhp_db)

        assemble(conn)
        finalize(conn, args.keep_staging)
        print("build_info:")
        write_build_info(conn, sources, qhp_db, args.limit)
        print(f"\nWrote {out} in {time.time() - t0:.0f}s")
    finally:
        conn.close()


if __name__ == "__main__":
    main()
