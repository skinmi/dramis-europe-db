#!/usr/bin/env python3
"""
G011A Final: Incremental, source-checked DRAMIS Europe DB builder & manifest merger.
- Checks Geofabrik .osm.pbf.md5 (or HTTP HEAD ETag/Last-Modified) BEFORE downloading PBF archives.
- Skips unchanged countries and preserves their previous immutable SQLite URL & manifest entry.
- Supports merging parallel GitHub Actions matrix outputs into one consistent manifest.json.
- Deletes temporary PBFs immediately after processing.
"""
import argparse, datetime, hashlib, json, pathlib, shutil, sqlite3, subprocess, urllib.request

UA = "DRAMIS-AutoBuilder/G011A-Final (+https://www.openstreetmap.org/copyright)"

def sha256_file(p: pathlib.Path) -> str:
    h = hashlib.sha256()
    with p.open("rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()

def verify_sqlite(p: pathlib.Path) -> bool:
    con = sqlite3.connect(str(p))
    try:
        qc = con.execute("PRAGMA quick_check").fetchone()[0]
        sv = con.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()
        return qc.lower() == "ok" and sv is not None
    finally:
        con.close()

def fetch_source_fingerprint(pbf_url: str) -> str:
    """Checks tiny .md5 file first (~60 B), falls back to HTTP HEAD ETag/Last-Modified/Length."""
    md5_url = pbf_url + ".md5"
    try:
        req = urllib.request.Request(md5_url, headers={"User-Agent": UA})
        with urllib.request.urlopen(req, timeout=20) as r:
            body = r.read(256).decode("utf-8", "ignore").strip()
            token = body.split()[0] if body else ""
            if len(token) == 32 and all(c in "0123456789abcdefABCDEF" for c in token):
                return f"md5:{token.lower()}"
    except Exception:
        pass
    try:
        req = urllib.request.Request(pbf_url, method="HEAD", headers={"User-Agent": UA})
        with urllib.request.urlopen(req, timeout=20) as r:
            etag = r.headers.get("ETag", "").strip('"')
            lm = r.headers.get("Last-Modified", "").strip()
            cl = r.headers.get("Content-Length", "").strip()
            if etag:
                return f"etag:{etag}"
            if lm or cl:
                return f"lm:{lm}|len:{cl}"
    except Exception:
        pass
    return ""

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
    """Returns 'reuse' if unchanged and previous entry exists, else 'rebuild'."""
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
        "manifest_version": f"{ver_tag}-g011a-final",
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
        print(f"[BUILD] {code}: downloading {c['pbf_url']} ({source_fp or 'no-fp'})")
        req = urllib.request.Request(c["pbf_url"], headers={"User-Agent": UA})
        with urllib.request.urlopen(req, timeout=300) as r, pbf.open("wb") as f:
            while True:
                b = r.read(1024 * 1024)
                if not b:
                    break
                f.write(b)
        subprocess.check_call(["python3", args.builder, "--input", str(pbf), "--output", str(db_out), "--region", c["name_en"]])
        pbf.unlink(missing_ok=True)
        if not verify_sqlite(db_out):
            db_out.unlink(missing_ok=True)
            if prev_entry:
                print(f"[WARN] {code}: verification failed, keeping previous release entry.")
                entries.append(prev_entry)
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
    print(f"Region manifest written with {len(entries)} entries.")

if __name__ == "__main__":
    main()
