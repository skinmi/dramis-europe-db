#!/usr/bin/env python3
"""
G011C4: Legacy G011B Manifest Compatibility for Smart Europe Database Self-Recovery.
Targeted fixes from Miloš's independent G011C1 audit:
1. merge_regions (--require-complete) validates required metadata, SHA-256, size_bytes,
   and SQLite integrity for new artifacts, plus reference validity for reused entries.
2. check_monotonic_status strictly enforces ^db-YYYYMMDD-HHMM$ for release tags
   (rejects "invalid"), with controlled migration for legitimate legacy G011B manifests.
3. verify_sqlite catches sqlite3.Error / DatabaseError cleanly and returns False so
   corrupt candidates preserve the previous valid DB or enter pending_retry.
"""
import argparse, datetime, hashlib, json, pathlib, re, shutil, sqlite3, subprocess, sys, time

UA = "DRAMIS-AutoBuilder/G011C4 (+https://www.openstreetmap.org/copyright)"

RELEASE_TAG_RE = re.compile(r"^db-\d{8}-\d{4}$")
HEX64_RE = re.compile(r"^[0-9a-fA-F]{64}$")
BASE_REQUIRED_ENTRY_FIELDS = (
    "code", "version", "updated_at",
    "source_fingerprint", "size_bytes", "sha256", "url", "license",
)

OSM_FR_SLUGS = {
    "RS": "serbia", "BA": "bosnia_herzegovina", "ME": "montenegro", "SI": "slovenia",
    "MK": "macedonia", "HU": "hungary", "RO": "romania", "BG": "bulgaria",
    "AL": "albania", "GR": "greece", "HR": "croatia", "AT": "austria",
    "DE": "germany", "IT": "italy", "CH": "switzerland", "SE": "sweden",
    "NO": "norway", "FI": "finland", "DK": "denmark", "IS": "iceland",
    "FR": "france", "ES": "spain", "PT": "portugal", "NL": "netherlands",
    "BE": "belgium", "LU": "luxembourg", "PL": "poland", "CZ": "czech_republic",
    "SK": "slovakia", "GB": "united_kingdom", "IE": "ireland", "UA": "ukraine",
    "MD": "moldova", "EE": "estonia", "LV": "latvia", "LT": "lithuania", "BY": "belarus",
}

def mirror_urls_for(code: str, primary_url: str) -> list[str]:
    urls = [primary_url]
    if "://download.geofabrik.de/" in primary_url:
        urls.append(primary_url.replace(
            "https://download.geofabrik.de/",
            "https://ftp5.gwdg.de/pub/misc/openstreetmap/download.geofabrik.de/"
        ))
    slug = OSM_FR_SLUGS.get(code.upper())
    if slug:
        urls.append(f"https://download.openstreetmap.fr/extracts/europe/{slug}-latest.osm.pbf")
    return urls

def sha256_file(p: pathlib.Path) -> str:
    h = hashlib.sha256()
    with p.open("rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()

def expected_db_name(code: str) -> str:
    c = code.upper()
    return "dramis_safety_serbia.sqlite" if c == "RS" else f"dramis_safety_{c.lower()}.sqlite"

def verify_sqlite(p: pathlib.Path) -> bool:
    """Returns True only for a valid, readable SQLite DB >=16 KiB passing quick_check + schema_version."""
    if not p.is_file():
        return False
    try:
        if p.stat().st_size < 16384:
            return False
        con = sqlite3.connect(str(p))
        try:
            qc = con.execute("PRAGMA quick_check").fetchone()
            sv = con.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()
            return (
                qc is not None and str(qc[0]).lower() == "ok"
                and sv is not None and bool(str(sv[0]).strip())
            )
        finally:
            con.close()
    except (sqlite3.Error, OSError, ValueError, TypeError):
        return False

def is_valid_release_tag(tag: str) -> bool:
    return bool(isinstance(tag, str) and RELEASE_TAG_RE.fullmatch(tag.strip()))

def is_valid_http_url(url: str) -> bool:
    return isinstance(url, str) and (url.startswith("https://") or url.startswith("http://")) and len(url) > 10

def validate_entry_metadata(entry: dict, require_source_url: bool = True) -> list[str]:
    errors = []
    if not isinstance(entry, dict):
        return ["entry_not_dict"]
    code = str(entry.get("code", "")).upper().strip() or "<UNKNOWN>"
    for f in BASE_REQUIRED_ENTRY_FIELDS:
        if f not in entry or entry[f] is None:
            errors.append(f"{code}:missing_{f}")
    if require_source_url:
        if "source_url" not in entry or entry["source_url"] is None:
            errors.append(f"{code}:missing_source_url")
        elif not is_valid_http_url(entry["source_url"]):
            errors.append(f"{code}:invalid_source_url")
    elif "source_url" in entry and entry["source_url"] is not None:
        # If source_url IS present on a reused entry, it must still be a valid URL
        if not is_valid_http_url(entry["source_url"]):
            errors.append(f"{code}:invalid_source_url")
    if "size_bytes" in entry and (not isinstance(entry["size_bytes"], int) or isinstance(entry["size_bytes"], bool) or entry["size_bytes"] < 16384):
        errors.append(f"{code}:invalid_size_bytes")
    sha = entry.get("sha256")
    if not isinstance(sha, str) or not HEX64_RE.fullmatch(sha):
        errors.append(f"{code}:invalid_sha256")
    if not is_valid_http_url(entry.get("url", "")):
        errors.append(f"{code}:invalid_url")
    for text_field in ("version", "updated_at", "source_fingerprint", "license"):
        val = entry.get(text_field)
        if not isinstance(val, str) or not val.strip():
            errors.append(f"{code}:empty_{text_field}")
    return errors

def _is_legitimate_legacy_manifest(data: dict) -> bool:
    """Allows controlled migration only from a real legacy G011B manifest (no release_tag)."""
    dbs = data.get("databases")
    if not isinstance(dbs, list):
        return False
    if len(dbs) == 0:
        # Empty manifest is legitimate only if it carries known manifest metadata
        return bool(data.get("manifest_version") or data.get("license"))
    for e in dbs:
        if not isinstance(e, dict):
            return False
        if not (e.get("code") and is_valid_http_url(e.get("url", "")) and isinstance(e.get("sha256"), str) and HEX64_RE.fullmatch(e.get("sha256", ""))):
            return False
    return True

def curl_probe(url: str, head_only: bool = True, max_time: int = 20) -> tuple[bool, str, int]:
    cmd = ["curl", "-4", "-fsSL", "--connect-timeout", "12", "--max-time", str(max_time), "-A", UA]
    if head_only:
        cmd.append("-I")
    cmd.append(url)
    try:
        res = subprocess.run(cmd, capture_output=True, text=True)
        return (res.returncode == 0, res.stdout or "", res.returncode)
    except Exception:
        return (False, "", -1)

def fetch_source_fingerprint(url: str) -> str:
    ok, body, _ = curl_probe(url + ".md5", head_only=False, max_time=25)
    if ok and body.strip():
        token = body.strip().split()[0]
        if len(token) == 32 and all(c in "0123456789abcdefABCDEF" for c in token):
            return f"md5:{token.lower()}"
    ok, hdrs, _ = curl_probe(url, head_only=True, max_time=20)
    if ok and hdrs:
        etag = lm = cl = ""
        for line in hdrs.splitlines():
            low = line.lower()
            if low.startswith("etag:"):
                etag = line.split(":", 1)[1].strip().strip('"')
            elif low.startswith("last-modified:"):
                lm = line.split(":", 1)[1].strip()
            elif low.startswith("content-length:"):
                cl = line.split(":", 1)[1].strip()
        if etag:
            return f"etag:{etag}"
        if lm or cl:
            return f"lm:{lm}|len:{cl}"
    return ""

def download_with_mirrors(code: str, primary_url: str, dest: pathlib.Path,
                          max_attempts_per_mirror: int = 2,
                          sleep_fn=time.sleep, runner=subprocess.run) -> tuple[bool, str]:
    dest.parent.mkdir(parents=True, exist_ok=True)
    mirrors = mirror_urls_for(code, primary_url)
    for m_idx, url in enumerate(mirrors):
        if m_idx > 0:
            ok_pf, _, pf_rc = curl_probe(url, head_only=True, max_time=15)
            if not ok_pf:
                print(f"[MIRROR-SKIP] {code}: {url} unavailable (curl rc={pf_rc})")
                continue
        for attempt in range(1, max_attempts_per_mirror + 1):
            part_flag = ["-C", "-"] if (attempt > 1 and dest.is_file() and dest.stat().st_size > 0) else []
            cmd = ["curl", "-4", "-fSL", "--connect-timeout", "20", "--max-time", "900",
                   *part_flag, "-A", UA, "-o", str(dest), url]
            res = runner(cmd, capture_output=True, text=True)
            if res.returncode == 0 and dest.is_file() and dest.stat().st_size > 1024:
                return (True, url)
            wait_s = min(60, 5 * (2 ** (attempt - 1)))
            print(f"[WARN] {code}: mirror={url} attempt {attempt}/{max_attempts_per_mirror} rc={res.returncode} (wait {wait_s}s)")
            if attempt < max_attempts_per_mirror:
                sleep_fn(wait_s)
        dest.unlink(missing_ok=True)
    return (False, "")

def check_monotonic_status(live_manifest_path: str, candidate_tag: str, first_release: bool = False) -> tuple[bool, str]:
    """
    Fail-CLOSED monotonic guard:
    - candidate_tag MUST match ^db-YYYYMMDD-HHMM$.
    - first_release=True (explicit HTTP 404 confirmed by workflow) allows first publish.
    - Missing/unreadable/corrupt JSON or invalid schema -> DENY (fail closed).
    - Existing release_tag present but invalid format (e.g. "invalid") -> DENY.
    - Existing valid release_tag > candidate_tag -> DENY (STALE_TAG_BLOCKED).
    - Missing/empty release_tag allowed ONLY for legitimate legacy G011B manifest migration.
    """
    if not is_valid_release_tag(candidate_tag):
        return (False, f"CANDIDATE_TAG_INVALID_FORMAT ({candidate_tag!r})")
    if first_release:
        return (True, "FIRST_RELEASE_ALLOWED")
    p = pathlib.Path(live_manifest_path)
    if not p.is_file():
        return (False, "LIVE_MANIFEST_MISSING_FAIL_CLOSED")
    try:
        data = json.loads(p.read_text("utf-8"))
        if not isinstance(data, dict) or not isinstance(data.get("databases"), list):
            return (False, "LIVE_MANIFEST_INVALID_SCHEMA")
        raw_tag = data.get("release_tag")
        if raw_tag is None or (isinstance(raw_tag, str) and raw_tag.strip() == ""):
            if _is_legitimate_legacy_manifest(data):
                return (True, "UPGRADE_FROM_LEGACY_MANIFEST")
            return (False, "LIVE_MANIFEST_INVALID_LEGACY_SCHEMA")
        if not isinstance(raw_tag, str) or not is_valid_release_tag(raw_tag):
            return (False, f"LIVE_TAG_INVALID_FORMAT ({raw_tag!r})")
        live_tag = raw_tag.strip()
        if candidate_tag < live_tag:
            return (False, f"STALE_TAG_BLOCKED ({candidate_tag} < {live_tag})")
        return (True, "MONOTONIC_OK")
    except Exception as e:
        return (False, f"LIVE_MANIFEST_UNREADABLE_FAIL_CLOSED: {e}")

def load_prev_entries(prev_manifest_path: str) -> dict:
    if not prev_manifest_path:
        return {}
    p = pathlib.Path(prev_manifest_path)
    if not p.is_file():
        return {}
    try:
        data = json.loads(p.read_text("utf-8"))
        return {e["code"].upper(): e for e in data.get("databases", []) if isinstance(e, dict) and "code" in e}
    except Exception:
        return {}

def decide_action(prev_entry: dict, source_fp: str, force: bool) -> str:
    if not force and prev_entry and source_fp and prev_entry.get("source_fingerprint") == source_fp:
        return "reuse"
    return "rebuild"

def merge_retry_into_base(base_dir: str, retry_dir: str) -> dict:
    """Safely merges Pass 2 retry results into Pass 1 region directory without overwriting built DBs."""
    base = pathlib.Path(base_dir)
    retry = pathlib.Path(retry_dir)
    b_mf = json.loads((base / "region_manifest.json").read_text("utf-8"))
    by_code = {e["code"].upper(): e for e in b_mf.get("databases", [])}
    r_mf_path = retry / "region_manifest.json"
    if r_mf_path.is_file():
        r_mf = json.loads(r_mf_path.read_text("utf-8"))
        for e in r_mf.get("databases", []):
            by_code[e["code"].upper()] = e
        for sq in retry.glob("*.sqlite"):
            shutil.copy2(sq, base / sq.name)
    still_pending = sorted({c.upper() for c in b_mf.get("pending_retry", []) if c.upper() not in by_code})
    merged = {"databases": [by_code[k] for k in sorted(by_code)], "pending_retry": still_pending}
    (base / "region_manifest.json").write_text(json.dumps(merged, indent=2), encoding="utf-8")
    print(f"Merged retry: {len(by_code)} ok, still_pending={still_pending}")
    return merged

def _derive_expected_release_url(code: str, release_tag: str, catalog_url: str, base_url: str = "") -> str:
    db_name = expected_db_name(code)
    if base_url:
        return f"{base_url.rstrip('/')}/{db_name}"
    if release_tag and catalog_url and "/releases/download/latest-db/" in catalog_url:
        prefix = catalog_url.split("/releases/download/latest-db/", 1)[0]
        return f"{prefix}/releases/download/{release_tag}/{db_name}"
    return ""

def merge_regions(merge_dir: str, out_manifest: str, copy_new_dbs_to: str,
                  catalog_url: str, release_tag: str = "", prev_manifest: str = "",
                  catalog_path: str = "", require_complete: bool = False,
                  base_url: str = "") -> tuple[bool, dict]:
    mdir = pathlib.Path(merge_dir)
    dest = pathlib.Path(copy_new_dbs_to)
    prev_trusted = load_prev_entries(prev_manifest)
    merged = dict(prev_trusted)
    pending = set()
    for mf_file in sorted(mdir.rglob("region_manifest.json")):
        data = json.loads(mf_file.read_text("utf-8"))
        for entry in data.get("databases", []):
            if isinstance(entry, dict) and entry.get("code"):
                merged[entry["code"].upper()] = entry
        for pcode in data.get("pending_retry", []):
            if pcode.upper() not in merged:
                pending.add(pcode.upper())

    missing_from_catalog = []
    if catalog_path:
        cat = json.loads(pathlib.Path(catalog_path).read_text("utf-8"))
        expected = {c["code"].upper() for c in cat.get("countries", [])}
        missing_from_catalog = sorted(expected - set(merged.keys()))

    # Index newly built SQLite files present inside merge_dir
    built_sqlite: dict[str, pathlib.Path] = {}
    for sq in sorted(mdir.rglob("*.sqlite")):
        built_sqlite[sq.name] = sq

    integrity_errors: list[str] = []
    if require_complete:
        for code, entry in sorted(merged.items()):
            db_name = expected_db_name(code)
            sq_path = built_sqlite.get(db_name)
            is_new = sq_path is not None
            # New artifacts strictly require source_url; reused G011B legacy entries may omit it
            # ONLY when strictly identical to prev_trusted[code] (no fabricated source_url!).
            meta_errs = validate_entry_metadata(entry, require_source_url=is_new)
            integrity_errors.extend(meta_errs)
            url = str(entry.get("url", ""))
            expected_url = _derive_expected_release_url(code, release_tag, catalog_url, base_url)
            if is_new:
                # New artifact: MUST pass SQLite integrity, exact size, exact SHA-256, and exact current release URL
                if not verify_sqlite(sq_path):
                    integrity_errors.append(f"{code}:corrupt_sqlite")
                else:
                    actual_size = sq_path.stat().st_size
                    if entry.get("size_bytes") != actual_size:
                        integrity_errors.append(f"{code}:size_mismatch")
                    actual_sha = sha256_file(sq_path)
                    if str(entry.get("sha256", "")).lower() != actual_sha.lower():
                        integrity_errors.append(f"{code}:sha256_mismatch")
                if expected_url:
                    if url != expected_url:
                        integrity_errors.append(f"{code}:current_url_mismatch")
                elif release_tag and not (f"/releases/download/{release_tag}/{db_name}" in url and url.startswith("https://github.com/")):
                    integrity_errors.append(f"{code}:current_url_mismatch")
            else:
                # Reused entry: MUST exist in prev_manifest AND match it strictly verbatim
                if code not in prev_trusted:
                    integrity_errors.append(f"{code}:untrusted_or_missing_prev_entry")
                elif entry != prev_trusted[code]:
                    integrity_errors.append(f"{code}:reused_entry_mismatch_prev")

    if require_complete and (pending or missing_from_catalog or integrity_errors):
        print(
            f"[BLOCK] Refusing to publish incomplete or invalid manifest! "
            f"pending_retry={sorted(pending)} missing_catalog={missing_from_catalog} "
            f"integrity_errors={integrity_errors}",
            file=sys.stderr,
        )
        return (False, {
            "pending_retry": sorted(pending),
            "missing_catalog": missing_from_catalog,
            "integrity_errors": integrity_errors,
        })

    dest.mkdir(parents=True, exist_ok=True)
    for sq in sorted(built_sqlite.values()):
        shutil.copy2(sq, dest / sq.name)

    now_iso = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    ver_tag = datetime.datetime.now(datetime.timezone.utc).strftime("%Y.%m.%d")
    out = {
        "manifest_version": f"{ver_tag}-g011c4",
        "release_tag": release_tag,
        "generated_at": now_iso,
        "license": "ODbL 1.0 - © OpenStreetMap contributors",
        "attribution_url": "https://www.openstreetmap.org/copyright",
        "catalog_url": catalog_url,
        "pending_retry": sorted(pending),
        "databases": [merged[k] for k in sorted(merged.keys())],
    }
    pathlib.Path(out_manifest).write_text(json.dumps(out, indent=2), encoding="utf-8")
    print(f"Merged {len(merged)} country entries into {out_manifest} (pending_retry={sorted(pending)})")
    return (True, out)

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--catalog", default="")
    ap.add_argument("--builder")
    ap.add_argument("--prev-manifest", default="")
    ap.add_argument("--countries", default="")
    ap.add_argument("--work-dir", default="/tmp/dramis_pbf")
    ap.add_argument("--out-dir")
    ap.add_argument("--base-url", default="")
    ap.add_argument("--release-tag", default="")
    ap.add_argument("--force", action="store_true")
    ap.add_argument("--allow-pending-exit0", action="store_true",
                    help="Allow Pass 1 to exit 0 with pending_retry so Pass 2 cooldown retry executes")
    ap.add_argument("--merge-retry", nargs=2, metavar=("BASE_DIR", "RETRY_DIR"))
    ap.add_argument("--merge-dir", default="")
    ap.add_argument("--out-manifest", default="")
    ap.add_argument("--copy-new-dbs-to", default="")
    ap.add_argument("--catalog-url", default="")
    ap.add_argument("--require-complete", action="store_true")
    ap.add_argument("--check-monotonic", default="")
    ap.add_argument("--first-release", action="store_true")
    args = ap.parse_args()

    if args.check_monotonic or args.first_release:
        ok, reason = check_monotonic_status(args.check_monotonic, args.release_tag, args.first_release)
        print(reason)
        sys.exit(0 if ok else 2)

    if args.merge_retry:
        merge_retry_into_base(args.merge_retry[0], args.merge_retry[1])
        return

    if args.merge_dir:
        ok, _ = merge_regions(args.merge_dir, args.out_manifest, args.copy_new_dbs_to,
                              args.catalog_url, args.release_tag, args.prev_manifest,
                              args.catalog, args.require_complete, args.base_url)
        sys.exit(0 if ok else 1)

    cat = json.loads(pathlib.Path(args.catalog).read_text("utf-8"))
    by_code = {c["code"].upper(): c for c in cat["countries"]}
    wanted = [x.strip().upper() for x in args.countries.split(",") if x.strip()] if args.countries else sorted(by_code.keys())
    prev = load_prev_entries(args.prev_manifest)
    work = pathlib.Path(args.work_dir); work.mkdir(parents=True, exist_ok=True)
    out = pathlib.Path(args.out_dir); out.mkdir(parents=True, exist_ok=True)
    now_iso = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    ver_tag = datetime.datetime.now(datetime.timezone.utc).strftime("%Y.%m.%d")

    entries = []
    pending_retry = []
    for code in wanted:
        c = by_code.get(code)
        if not c or not c.get("pbf_url"):
            continue
        primary_url = c["pbf_url"]
        primary_fp = fetch_source_fingerprint(primary_url)
        prev_entry = prev.get(code)
        if decide_action(prev_entry, primary_fp, args.force) == "reuse":
            print(f"[SKIP] {code}: primary source unchanged ({primary_fp}), keeping previous release entry.")
            entries.append(prev_entry)
            continue

        pbf = work / f"{code.lower()}-latest.osm.pbf"
        db_name = expected_db_name(code)
        db_out = out / db_name

        ok_dl, used_url = download_with_mirrors(code, primary_url, pbf)
        if not ok_dl:
            pbf.unlink(missing_ok=True)
            if prev_entry:
                print(f"[WARN] {code}: all mirrors failed; preserving previous valid entry.")
                entries.append(prev_entry)
            else:
                print(f"[PENDING] {code}: all mirrors failed (first generation); queued for retry.")
                pending_retry.append(code)
            continue

        if used_url == primary_url:
            actual_fp = primary_fp or fetch_source_fingerprint(used_url) or f"pbf_sha256:{sha256_file(pbf)}"
        else:
            actual_fp = fetch_source_fingerprint(used_url) or f"pbf_sha256:{sha256_file(pbf)}"

        try:
            subprocess.check_call([
                sys.executable, args.builder,
                "--pbf", str(pbf),
                "--out", str(db_out),
                "--region", c["name_en"],
            ])
        except subprocess.CalledProcessError as e:
            print(f"[ERROR] {code}: builder failed ({e}); preserving previous or queueing retry.")
            db_out.unlink(missing_ok=True)
            if prev_entry:
                entries.append(prev_entry)
            else:
                pending_retry.append(code)
            continue
        finally:
            pbf.unlink(missing_ok=True)

        if not verify_sqlite(db_out):
            print(f"[ERROR] {code}: SQLite verification failed; discarding candidate.")
            db_out.unlink(missing_ok=True)
            if prev_entry:
                entries.append(prev_entry)
            else:
                pending_retry.append(code)
            continue

        entries.append({
            "code": code,
            "version": f"{ver_tag}-1",
            "updated_at": now_iso,
            "source_url": used_url,
            "source_is_mirror": (used_url != primary_url),
            "source_fingerprint": actual_fp,
            "size_bytes": db_out.stat().st_size,
            "sha256": sha256_file(db_out),
            "url": f"{args.base_url.rstrip('/')}/{db_name}",
            "license": "ODbL 1.0",
        })

    (out / "region_manifest.json").write_text(
        json.dumps({"databases": entries, "pending_retry": pending_retry}, indent=2),
        encoding="utf-8"
    )
    print(f"Region manifest written: {len(entries)} ok, pending_retry={pending_retry}")
    if not entries and pending_retry and not args.allow_pending_exit0:
        sys.exit(1)

if __name__ == "__main__":
    main()
