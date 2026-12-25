#!/usr/bin/env python3
"""
G011B: Hardened incremental DRAMIS Europe DB builder & manifest merger.
Fixes from real GitHub Actions run #51852919326 (skinmi/dramis-europe-db):
- Exact CLI match for build_dramis_road_db.py: --pbf, --out, --region.
- IPv4-forced downloads via curl -4 with progressive retries & Range resume (-C -)
  to eliminate '[Errno 101] Network is unreachable' on runners without IPv6 routing.
- Per-country failure isolation: one temporary failure preserves the previous valid
  manifest entry and never blocks the remaining countries in the region.
- Pre-download .osm.pbf.md5 / HEAD check skips unchanged countries completely.
- Immediate deletion of temporary .pbf files after each country build.
"""
import argparse, datetime, hashlib, json, pathlib, shutil, sqlite3, subprocess, sys, time

UA = "DRAMIS-AutoBuilder/G011B (+https://www.openstreetmap.org/copyright)"

def sha256_file(p: pathlib.Path) -> str:
    h = hashlib.sha256()
    with p.open("rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()

def verify_sqlite(p: pathlib.Path) -> bool:
    if not p.is_file() or p.stat().st_size < 16384:
        return False
    con = sqlite3.connect(str(p))
    try:
        qc = con.execute("PRAGMA quick_check").fetchone()[0]
        sv = con.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()
        return qc.lower() == "ok" and sv is not None
    finally:
        con.close()

def curl_text(url: str, head_only: bool = False) -> tuple[bool, str]:
    """IPv4-forced curl fetch with bounded progressive retries."""
    cmd = [
        "curl", "-4", "-fsSL", "--connect-timeout", "20", "--max-time", "45",
        "--retry", "3", "--retry-delay", "3", "--retry-all-errors",
        "-A", UA,
    ]
    if head_only:
        cmd.append("-I")
    cmd.append(url)
    try:
        res = subprocess.run(cmd, capture_output=True, text=True, check=True)
        return True, res.stdout
    except Exception:
        return False, ""

def fetch_source_fingerprint(pbf_url: str) -> str:
    """Checks tiny .md5 file first (~60 B), falls back to HTTP HEAD ETag/Last-Modified/Length."""
    ok, body = curl_text(pbf_url + ".md5", head_only=False)
    if ok and body.strip():
        token = body.strip().split()[0]
        if len(token) == 32 and all(c in "0123456789abcdefABCDEF" for c in token):
            return f"md5:{token.lower()}"
    ok, hdrs = curl_text(pbf_url, head_only=True)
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

def download_pbf_resumable(url: str, dest: pathlib.Path, max_attempts: int = 4) -> bool:
    """IPv4-forced resumable download using curl -4 -C - with progressive backoff."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    for attempt in range(1, max_attempts + 1):
        cmd = [
            "curl", "-4", "-fSL", "--connect-timeout", "25", "--max-time", "900",
            "-C", "-", "-A", UA, "-o", str(dest), url,
        ]
        res = subprocess.run(cmd, capture_output=True, text=True)
        if res.returncode == 0 and dest.is_file() and dest.stat().st_size > 1024:
            return True
        wait_s = min(60, 5 * (2 ** (attempt - 1)))
        err = (res.stderr or "").strip().splitlines()
        msg = err[-1] if err else f"exit={res.returncode}"
        print(f"[WARN] Download attempt {attempt}/{max_attempts} failed for {url}: {msg} (retry in {wait_s}s)")
        if attempt < max_attempts:
            time.sleep(wait_s)
    return False

def load_prev_entries(prev_manifest_path: str) -> dict:
    if not prev_manifest_path:
        return {}
    p = pathlib.Path(prev_manifest_path)
    if not p.is_file():
        return {}
    try:
        data = json.loads(p.read_text("utf-8"))
        return {e["code"].upper(): e for e in data.get("databases", []) if "code" in e}
    except Exception:
        return {}

def decide_action(prev_entry: dict, source_fp: str, force: bool) -> str:
    if not force and prev_entry and source_fp and prev_entry.get("source_fingerprint") == source_fp:
        return "reuse"
    return "rebuild"

def merge_regions(merge_dir: str, out_manifest: str, copy_new_dbs_to: str, catalog_url: str):
    mdir = pathlib.Path(merge_dir)
    dest = pathlib.Path(copy_new_dbs_to)
    dest.mkdir(parents=True, exist_ok=True)
    merged = {}
    for mf_file in sorted(mdir.rglob("region_manifest.json")):
        data = json.loads(mf_file.read_text("utf-8"))
        for entry in data.get("databases", []):
            merged[entry["code"].upper()] = entry
    for sq in sorted(mdir.rglob("*.sqlite")):
        shutil.copy2(sq, dest / sq.name)
    now_iso = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    ver_tag = datetime.datetime.now(datetime.timezone.utc).strftime("%Y.%m.%d")
    out = {
        "manifest_version": f"{ver_tag}-g011b",
        "generated_at": now_iso,
        "license": "ODbL 1.0 - © OpenStreetMap contributors",
        "attribution_url": "https://www.openstreetmap.org/copyright",
        "catalog_url": catalog_url,
        "databases": [merged[k] for k in sorted(merged.keys())],
    }
    pathlib.Path(out_manifest).write_text(json.dumps(out, indent=2), encoding="utf-8")
    print(f"Merged {len(merged)} country entries into {out_manifest}")

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--catalog")
    ap.add_argument("--builder")
    ap.add_argument("--prev-manifest", default="")
    ap.add_argument("--countries", default="")
    ap.add_argument("--work-dir", default="/tmp/dramis_pbf")
    ap.add_argument("--out-dir")
    ap.add_argument("--base-url", default="")
    ap.add_argument("--force", action="store_true")
    ap.add_argument("--skip-download-if-exists", action="store_true",
                    help="Local integration test helper: reuse existing PBF inside work-dir")
    ap.add_argument("--merge-dir", default="")
    ap.add_argument("--out-manifest", default="")
    ap.add_argument("--copy-new-dbs-to", default="")
    ap.add_argument("--catalog-url", default="")
    args = ap.parse_args()

    if args.merge_dir:
        merge_regions(args.merge_dir, args.out_manifest, args.copy_new_dbs_to, args.catalog_url)
        return

    cat = json.loads(pathlib.Path(args.catalog).read_text("utf-8"))
    by_code = {c["code"].upper(): c for c in cat["countries"]}
    wanted = [x.strip().upper() for x in args.countries.split(",") if x.strip()] if args.countries else sorted(by_code.keys())
    prev = load_prev_entries(args.prev_manifest)
    work = pathlib.Path(args.work_dir); work.mkdir(parents=True, exist_ok=True)
    out = pathlib.Path(args.out_dir); out.mkdir(parents=True, exist_ok=True)
    now_iso = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    ver_tag = datetime.datetime.now(datetime.timezone.utc).strftime("%Y.%m.%d")

    entries = []
    failed_without_prev = []
    for code in wanted:
        c = by_code.get(code)
        if not c or not c.get("pbf_url"):
            continue
        source_fp = fetch_source_fingerprint(c["pbf_url"])
        prev_entry = prev.get(code)
        if decide_action(prev_entry, source_fp, args.force) == "reuse":
            print(f"[SKIP] {code}: source unchanged ({source_fp}), keeping previous release entry.")
            entries.append(prev_entry)
            continue

        pbf = work / f"{code.lower()}-latest.osm.pbf"
        db_name = "dramis_safety_serbia.sqlite" if code == "RS" else f"dramis_safety_{code.lower()}.sqlite"
        db_out = out / db_name

        if args.skip_download_if_exists and pbf.is_file() and pbf.stat().st_size > 1024:
            print(f"[TEST] {code}: reusing existing local PBF {pbf}")
        else:
            print(f"[BUILD] {code}: downloading {c['pbf_url']} ({source_fp or 'no-fp'})")
            if not download_pbf_resumable(c["pbf_url"], pbf):
                pbf.unlink(missing_ok=True)
                if prev_entry:
                    print(f"[WARN] {code}: download failed, preserving previous valid entry.")
                    entries.append(prev_entry)
                else:
                    print(f"[ERROR] {code}: download failed with no previous entry; continuing remaining countries.")
                    failed_without_prev.append(code)
                continue

        # Exact CLI flags required by build_dramis_road_db.py: --pbf, --out, --region
        try:
            subprocess.check_call([
                sys.executable, args.builder,
                "--pbf", str(pbf),
                "--out", str(db_out),
                "--region", c["name_en"],
            ])
        except subprocess.CalledProcessError as e:
            print(f"[ERROR] {code}: builder failed ({e}); continuing remaining countries.")
            db_out.unlink(missing_ok=True)
            if prev_entry:
                entries.append(prev_entry)
            else:
                failed_without_prev.append(code)
            continue
        finally:
            if not args.skip_download_if_exists:
                pbf.unlink(missing_ok=True)

        if not verify_sqlite(db_out):
            print(f"[ERROR] {code}: SQLite verification failed; discarding candidate.")
            db_out.unlink(missing_ok=True)
            if prev_entry:
                entries.append(prev_entry)
            else:
                failed_without_prev.append(code)
            continue

        entries.append({
            "code": code,
            "version": f"{ver_tag}-1",
            "updated_at": now_iso,
            "source_fingerprint": source_fp,
            "size_bytes": db_out.stat().st_size,
            "sha256": sha256_file(db_out),
            "url": f"{args.base_url.rstrip('/')}/{db_name}",
            "license": "ODbL 1.0",
        })

    (out / "region_manifest.json").write_text(json.dumps({"databases": entries}, indent=2), encoding="utf-8")
    print(f"Region manifest written with {len(entries)} entries (unrecoverable_failed={failed_without_prev}).")
    if not entries and failed_without_prev:
        sys.exit(1)

if __name__ == "__main__":
    main()
