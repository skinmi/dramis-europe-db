#!/usr/bin/env python3
"""
DRAMIS NAVIGATOR PRO – G009 Offline Road Safety, Lane Assist & POI Database Builder.
Source: OpenStreetMap / Geofabrik .osm.pbf (License: ODbL 1.0 © OpenStreetMap contributors).
Zero invented locations, speed limits, cameras, or lane arrows.
Requires: osmium-tool (osmium tags-filter + osmium export) and Python 3 standard library.
"""
import argparse, hashlib, json, math, os, sqlite3, subprocess, sys
from datetime import datetime, timezone
from pathlib import Path

def cell_id(lat: float, lon: float) -> int:
    # ~1.1 km x 0.8 km grid cell index — portable across all Android SQLite versions
    return (int(math.floor(lat * 100)) << 16) | (int(math.floor(lon * 100)) & 0xFFFF)

def centroid(geom):
    t = geom.get("type")
    c = geom.get("coordinates")
    if not c:
        return None
    if t == "Point":
        return float(c[1]), float(c[0])
    if t == "LineString":
        mid = c[len(c) // 2]
        return float(mid[1]), float(mid[0])
    if t == "Polygon" and c[0]:
        pts = c[0]
        return sum(p[1] for p in pts) / len(pts), sum(p[0] for p in pts) / len(pts)
    if t == "MultiLineString" and c[0]:
        mid = c[0][len(c[0]) // 2]
        return float(mid[1]), float(mid[0])
    if t == "MultiPolygon" and c[0] and c[0][0]:
        pts = c[0][0]
        return sum(p[1] for p in pts) / len(pts), sum(p[0] for p in pts) / len(pts)
    return None

def osmium_extract(pbf: Path, tmp_dir: Path, name: str, filters: list) -> Path:
    filtered = tmp_dir / f"{name}.osm.pbf"
    geojson = tmp_dir / f"{name}.geojsonseq"
    cmd1 = ["osmium", "tags-filter", "-O", "-o", str(filtered), str(pbf)] + filters
    subprocess.run(cmd1, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    cmd2 = ["osmium", "export", "-O", "-f", "geojsonseq", "-o", str(geojson), str(filtered)]
    subprocess.run(cmd2, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    return geojson

def iter_features(geojsonseq: Path):
    with geojsonseq.open("r", encoding="utf-8", errors="replace") as f:
        for line in f:
            line = line.strip()
            if line.startswith("\x1e"):
                line = line[1:]
            if not line:
                continue
            try:
                yield json.loads(line)
            except json.JSONDecodeError:
                continue

def init_db(db_path: Path, region: str, source_name: str, updated_at: str) -> sqlite3.Connection:
    if db_path.exists():
        db_path.unlink()
    conn = sqlite3.connect(str(db_path))
    cur = conn.cursor()
    cur.executescript("""
    PRAGMA journal_mode=OFF;
    PRAGMA synchronous=OFF;
    CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
    CREATE TABLE cameras (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        cell INTEGER NOT NULL,
        lat REAL NOT NULL,
        lon REAL NOT NULL,
        kind TEXT NOT NULL,
        maxspeed INTEGER NOT NULL DEFAULT 0,
        direction TEXT NOT NULL DEFAULT '',
        source TEXT NOT NULL,
        updated_at TEXT NOT NULL
    );
    CREATE INDEX idx_cameras_cell ON cameras(cell);

    CREATE TABLE hazards (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        cell INTEGER NOT NULL,
        lat REAL NOT NULL,
        lon REAL NOT NULL,
        kind TEXT NOT NULL,
        name TEXT NOT NULL DEFAULT '',
        detail TEXT NOT NULL DEFAULT '',
        source TEXT NOT NULL,
        updated_at TEXT NOT NULL
    );
    CREATE INDEX idx_hazards_cell ON hazards(cell);

    CREATE TABLE pois (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        cell INTEGER NOT NULL,
        lat REAL NOT NULL,
        lon REAL NOT NULL,
        category TEXT NOT NULL,
        name TEXT NOT NULL DEFAULT '',
        brand TEXT NOT NULL DEFAULT '',
        source TEXT NOT NULL,
        updated_at TEXT NOT NULL
    );
    CREATE INDEX idx_pois_cell ON pois(cell);
    CREATE INDEX idx_pois_cat_cell ON pois(category, cell);

    CREATE TABLE lanes (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        cell INTEGER NOT NULL,
        lat REAL NOT NULL,
        lon REAL NOT NULL,
        turn_lanes TEXT NOT NULL,
        lanes_count INTEGER NOT NULL DEFAULT 0,
        road_ref TEXT NOT NULL DEFAULT '',
        road_name TEXT NOT NULL DEFAULT '',
        destination TEXT NOT NULL DEFAULT '',
        source TEXT NOT NULL,
        updated_at TEXT NOT NULL
    );
    CREATE INDEX idx_lanes_cell ON lanes(cell);
    """)
    meta_rows = [
        ("schema_version", "1"),
        ("region", region),
        ("source", source_name),
        ("license", "ODbL 1.0 - © OpenStreetMap contributors"),
        ("attribution_url", "https://www.openstreetmap.org/copyright"),
        ("updated_at", updated_at),
    ]
    cur.executemany("INSERT INTO meta(key,value) VALUES (?,?)", meta_rows)
    conn.commit()
    return conn

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--pbf", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--region", default="Serbia")
    args = ap.parse_args()

    pbf = Path(args.pbf)
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    tmp_dir = Path("/tmp/dramis_db_build")
    tmp_dir.mkdir(parents=True, exist_ok=True)
    now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    conn = init_db(out, args.region, pbf.name, now)
    cur = conn.cursor()
    counts = {}

    # 1. Cameras (fixed speed, red light, average speed)
    cam_gj = osmium_extract(pbf, tmp_dir, "cameras", [
        "nwr/highway=speed_camera",
        "nwr/enforcement=maxspeed",
        "nwr/enforcement=average_speed",
        "nwr/enforcement=traffic_signals",
    ])
    seen = set()
    rows = []
    for feat in iter_features(cam_gj):
        props = feat.get("properties") or {}
        pos = centroid(feat.get("geometry") or {})
        if not pos:
            continue
        lat, lon = pos
        enf = str(props.get("enforcement", "")).lower()
        hw = str(props.get("highway", "")).lower()
        if enf == "average_speed":
            kind = "average_speed"
        elif enf == "traffic_signals":
            kind = "traffic_signals"
        elif hw == "speed_camera" or enf == "maxspeed":
            kind = "speed_camera"
        else:
            continue
        dk = (kind, round(lat, 4), round(lon, 4))
        if dk in seen:
            continue
        seen.add(dk)
        ms = 0
        raw_ms = str(props.get("maxspeed", "")).strip()
        if raw_ms.isdigit():
            ms = int(raw_ms)
        direction = str(props.get("direction", "") or props.get("camera:direction", ""))[:16]
        rows.append((cell_id(lat, lon), round(lat, 6), round(lon, 6), kind, ms, direction, "OSM", now))
    cur.executemany("INSERT INTO cameras(cell,lat,lon,kind,maxspeed,direction,source,updated_at) VALUES (?,?,?,?,?,?,?,?)", rows)
    counts["cameras_total"] = len(rows)
    for k in ("speed_camera", "traffic_signals", "average_speed"):
        counts[f"camera_{k}"] = sum(1 for r in rows if r[3] == k)

    # 2. Road hazards (permanent OSM features)
    haz_gj = osmium_extract(pbf, tmp_dir, "hazards", [
        "n/railway=level_crossing",
        "n/traffic_calming=bump,hump,table,chicane",
        "w/highway=construction",
        "nwr/hazard",
        "w/tunnel=yes",
        "n/mountain_pass=yes",
        "n/barrier=toll_booth",
    ])
    seen.clear()
    rows = []
    for feat in iter_features(haz_gj):
        props = feat.get("properties") or {}
        pos = centroid(feat.get("geometry") or {})
        if not pos:
            continue
        lat, lon = pos
        if props.get("railway") == "level_crossing":
            kind = "level_crossing"
        elif props.get("traffic_calming"):
            kind = "speed_bump"
        elif props.get("highway") == "construction":
            kind = "construction"
        elif props.get("barrier") == "toll_booth":
            kind = "toll_booth"
        elif props.get("tunnel") == "yes" and props.get("highway"):
            kind = "tunnel"
        elif props.get("mountain_pass") == "yes":
            kind = "mountain_pass"
        elif props.get("hazard"):
            kind = "hazard_" + str(props.get("hazard"))[:24]
        else:
            continue
        dk = (kind, round(lat, 4), round(lon, 4))
        if dk in seen:
            continue
        seen.add(dk)
        name = str(props.get("name:sr-Latn") or props.get("name") or "")[:64]
        detail = str(props.get("ref") or props.get("incline") or "")[:32]
        rows.append((cell_id(lat, lon), round(lat, 6), round(lon, 6), kind, name, detail, "OSM", now))
    cur.executemany("INSERT INTO hazards(cell,lat,lon,kind,name,detail,source,updated_at) VALUES (?,?,?,?,?,?,?,?)", rows)
    counts["hazards_total"] = len(rows)
    for k in ("level_crossing", "speed_bump", "construction", "toll_booth", "tunnel", "mountain_pass"):
        counts[f"hazard_{k}"] = sum(1 for r in rows if r[3] == k)

    # 3. Smart POIs
    poi_gj = osmium_extract(pbf, tmp_dir, "pois", [
        "nwr/amenity=fuel",
        "nwr/amenity=charging_station",
        "nwr/highway=rest_area,services",
        "nwr/amenity=parking",
        "nwr/shop=car_repair",
        "nwr/amenity=hospital",
    ])
    seen.clear()
    rows = []
    for feat in iter_features(poi_gj):
        props = feat.get("properties") or {}
        pos = centroid(feat.get("geometry") or {})
        if not pos:
            continue
        lat, lon = pos
        am = props.get("amenity")
        hw = props.get("highway")
        sh = props.get("shop")
        if am == "fuel": cat = "fuel"
        elif am == "charging_station": cat = "ev_charging"
        elif hw in ("rest_area", "services"): cat = "rest_area"
        elif am == "parking": cat = "parking"
        elif sh == "car_repair": cat = "car_repair"
        elif am == "hospital": cat = "hospital"
        else: continue
        dk = (cat, round(lat, 4), round(lon, 4))
        if dk in seen:
            continue
        seen.add(dk)
        name = str(props.get("name:sr-Latn") or props.get("name") or "")[:64]
        brand = str(props.get("brand") or props.get("operator") or "")[:40]
        rows.append((cell_id(lat, lon), round(lat, 6), round(lon, 6), cat, name, brand, "OSM", now))
    cur.executemany("INSERT INTO pois(cell,lat,lon,category,name,brand,source,updated_at) VALUES (?,?,?,?,?,?,?,?)", rows)
    counts["pois_total"] = len(rows)
    for k in ("fuel", "ev_charging", "rest_area", "parking", "car_repair", "hospital"):
        counts[f"poi_{k}"] = sum(1 for r in rows if r[3] == k)

    # 4. Lane assist (real turn:lanes ways only!)
    lane_gj = osmium_extract(pbf, tmp_dir, "lanes", [
        "w/turn:lanes",
        "w/turn:lanes:forward",
        "w/turn:lanes:backward",
    ])
    seen.clear()
    rows = []
    for feat in iter_features(lane_gj):
        props = feat.get("properties") or {}
        pos = centroid(feat.get("geometry") or {})
        if not pos:
            continue
        lat, lon = pos
        tl = str(props.get("turn:lanes") or props.get("turn:lanes:forward") or props.get("turn:lanes:backward") or "").strip()
        if not tl:
            continue
        dk = (tl, round(lat, 4), round(lon, 4))
        if dk in seen:
            continue
        seen.add(dk)
        lc = 0
        raw_l = str(props.get("lanes", "")).strip()
        if raw_l.isdigit():
            lc = int(raw_l)
        else:
            lc = tl.count("|") + 1
        ref = str(props.get("ref") or "")[:24]
        name = str(props.get("name:sr-Latn") or props.get("name") or "")[:64]
        dest = str(props.get("destination") or props.get("destination:lanes") or "")[:64]
        rows.append((cell_id(lat, lon), round(lat, 6), round(lon, 6), tl[:96], lc, ref, name, dest, "OSM", now))
    cur.executemany("INSERT INTO lanes(cell,lat,lon,turn_lanes,lanes_count,road_ref,road_name,destination,source,updated_at) VALUES (?,?,?,?,?,?,?,?,?,?)", rows)
    counts["lanes_total"] = len(rows)

    for k, v in counts.items():
        cur.execute("INSERT OR REPLACE INTO meta(key,value) VALUES (?,?)", (k, str(v)))
    conn.commit()
    cur.execute("VACUUM")
    conn.close()

    size = out.stat().st_size
    sha = hashlib.sha256(out.read_bytes()).hexdigest()
    print(f"DB: {out} ({size:,} bytes / {size/1024/1024:.2f} MiB)")
    print(f"SHA256: {sha}")
    for k, v in sorted(counts.items()):
        print(f"  {k}: {v}")

if __name__ == "__main__":
    main()
