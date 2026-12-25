#!/usr/bin/env python3
"""
G011A Final Hotfix: Manifest-aware GitHub Release retention cleanup.
NEVER deletes any db-* release tag referenced by the active manifest.json OR
the previous rollback manifest_state.json, regardless of age.
Only deletes unreferenced obsolete db-* releases older than the newest keep_recent count.
"""
import argparse, json, pathlib, re, subprocess, sys

TAG_RE = re.compile(r"/releases/download/([^/]+)/")

def extract_referenced_tags(manifest_paths) -> set:
    tags = set()
    for mp in manifest_paths:
        p = pathlib.Path(mp)
        if not p.is_file():
            continue
        data = json.loads(p.read_text("utf-8"))
        for entry in data.get("databases", []):
            url = entry.get("url", "")
            m = TAG_RE.search(url)
            if m:
                tags.add(m.group(1))
    return tags

def compute_deletable_tags(all_db_tags, protected_tags, keep_recent=3):
    ordered = sorted({t for t in all_db_tags if t.startswith("db-")}, reverse=True)
    recent_keep = set(ordered[:keep_recent])
    safe_keep = recent_keep | set(protected_tags)
    deletable = [t for t in ordered if t not in safe_keep]
    return deletable, safe_keep

def verify_manifest_coverage(active_manifest_path, surviving_tags):
    p = pathlib.Path(active_manifest_path)
    data = json.loads(p.read_text("utf-8"))
    missing = []
    for entry in data.get("databases", []):
        m = TAG_RE.search(entry.get("url", ""))
        tag = m.group(1) if m else ""
        if not tag or tag not in surviving_tags:
            missing.append((entry.get("code", "?"), tag))
    return len(data.get("databases", [])), missing

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--active-manifest", required=True)
    ap.add_argument("--prev-manifest", default="")
    ap.add_argument("--keep-recent", type=int, default=3)
    ap.add_argument("--repo", default="")
    ap.add_argument("--all-tags-file", default="", help="Optional JSON list for offline testing")
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()

    manifests = [args.active_manifest]
    if args.prev_manifest:
        manifests.append(args.prev_manifest)
    protected = extract_referenced_tags(manifests)

    if args.all_tags_file:
        all_tags = json.loads(pathlib.Path(args.all_tags_file).read_text("utf-8"))
    else:
        raw = subprocess.check_output(
            ["gh", "release", "list", "--repo", args.repo, "--limit", "200",
             "--json", "tagName", "--jq", ".[].tagName"],
            text=True
        )
        all_tags = [line.strip() for line in raw.splitlines() if line.strip()]

    deletable, safe_keep = compute_deletable_tags(all_tags, protected, args.keep_recent)
    surviving = set(all_tags) - set(deletable)
    total_dbs, missing = verify_manifest_coverage(args.active_manifest, surviving)
    if missing:
        print(f"[ERROR] Cleanup aborted! Missing tags for manifest entries: {missing}", file=sys.stderr)
        sys.exit(1)

    print(f"Manifest entries verified: {total_dbs}/{total_dbs} protected.")
    print(f"Protected tags ({len(protected)}): {sorted(protected)}")
    print(f"Deletable obsolete tags ({len(deletable)}): {deletable}")

    if args.dry_run or not args.repo:
        return

    for tag in deletable:
        print(f"Deleting unreferenced obsolete release: {tag}")
        subprocess.run(["gh", "release", "delete", tag, "--repo", args.repo, "--yes", "--cleanup-tag"], check=False)

if __name__ == "__main__":
    main()
