#!/usr/bin/env python3
"""Snap GTFS stop coords onto walkable platform geometry — MOTIS sidecar.

Reads `data/gtfs_routed/` (the pfaedle output that the map pipeline also
consumes) and writes `data/gtfs_motis/` with a modified `stops.txt` in
which every stop whose `platform_code` matches an OSM
`public_transport=platform` way's `local_ref` at the same station is
snapped to that way's centroid. Every other file (trips.txt, shapes.txt,
calendar.txt, frequencies.txt, …) is hardlinked from `data/gtfs_routed/`
— no duplication, no re-pfaedle, only the modified `stops.txt` uses new
disk.

Why: MOTIS stores each GTFS stop at its coord and the OSR walk router
snaps that coord onto the nearest walkable OSM node. GTFS parent centroids
frequently land on the road / tram track (canonical case: Bern Eigerplatz
platform :C's GTFS coord sits ~2 m from the tram track). MOTIS then
computes the last-mile walk into that stop through short OSR edges tagged
`sidewalk=separate` on the primary road — each such edge costs +45 s in
the foot profile, stacking hundreds of seconds of penalty onto a
15 m real-world walk. Moving the stop onto its OSM platform (where a
passenger physically waits) puts MOTIS's snap target on a
`public_transport=platform` way, which the OSR foot profile whitelists
directly — the road-side last-mile disappears.

Scoped to the MOTIS-only sidecar directory so map rendering (which reads
`data/gtfs_routed/`) is untouched — the pipeline's stop-dot / pill-arrow
placement is unaffected. Only MOTIS sees the shift.

Two tiers, best first:

1. **Quay anchors** (`data/osm/quay_anchors.json`, written by
   `build_station_walk_network.py`): the point on the platform's routable
   walk line nearest the published coord. This is the tier that matters
   for walking legs — Valhalla snaps a requested coord to the nearest
   edge in plan view, so unless the stop sits *on* routable platform
   geometry the walk can end on a deck two levels up (Bern tracks 9/10).
   See `.claude/concepts/station-walk-network.md`.
2. **Platform-code snap** (below): the original tier, kept for stops the
   walk network does not cover — notably platforms with no mapped body.

Match rule for tier 2: exact (uic_ref, local_ref) equality between the GTFS stop's
`(parent-UIC, platform_code)` and an OSM platform way's tags. Nearest-in-
space isn't good enough — at Eigerplatz platform :C sits 3 m farther from
the GTFS centroid than :D, so nearest-wins snaps to the wrong direction.
Stops whose OSM match doesn't exist (no `platform_code`, unmatched code,
or no platform mapped in OSM) keep their raw GTFS coord — bounded
fallback that never makes routing worse.

Second own file: `transfers.txt`, with **same-day stay-seated forks on
buses removed** (`_prune_bus_seated_forks` below). A stay-seated transfer
(`transfer_type=4`) joins two trips into one through-ride; nigiri expands
every seated component into one concatenated transport per entry→exit
path, so a vehicle whose trips each list two seated successors running on
the same day doubles the paths at every link. A bus cannot physically
continue as two trips, so such forks are feed errors (canonical case:
Stadtbus Singen, where duplicate trip copies under two services made each
link a fork — 20 links, ~1 M concatenated transports, `tt.bin` 1 → 6 GB).
Every seated link touching such a bus fork is dropped; the ride then shows
as a regular transfer. Train forks are real (coupled units splitting) and
stay.

Idempotent: re-running rebuilds `data/gtfs_motis/` from scratch. Cheap
(hardlinks + two own files). Run after any transit-pipeline rebuild that
updates `data/gtfs_routed/`, and before `docker compose up` for MOTIS.
"""

import csv
import datetime as dt
import json
import os
import subprocess
import sys
from collections import Counter, defaultdict
from math import cos, radians
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
GTFS_IN = ROOT / "data" / "gtfs_routed"
GTFS_OUT = ROOT / "data" / "gtfs_motis"
PLATFORMS = ROOT / "data" / "osm" / "platform_ways.geojson"

# Sanity check on the exact-match snap: platforms whose centroid is farther
# than this from the GTFS parent centroid are treated as coincidental
# `local_ref` collisions (unrelated station with the same platform label)
# and skipped. 250 m accommodates long train platforms.
SANITY_RADIUS_M = 250.0


def _load_platforms():
    """Load OSM platform ways, indexed by (uic_ref, local_ref) with a
    spatial grid for radius-limited lookup. Returns (index, grid, cell_x,
    cell_y). index maps (uic, ref) → [(centroid_lon, centroid_lat), ...];
    grid maps cell → [(lon, lat, uic, ref), ...] for the fallback path if
    both uic_ref and local_ref happen to be missing on the OSM side."""
    if not PLATFORMS.exists():
        sys.exit(f"missing {PLATFORMS} — run 03_bbox_osm.py first")
    data = json.loads(PLATFORMS.read_text())
    index: dict = defaultdict(list)
    for feat in data.get("features", []):
        geom = feat.get("geometry") or {}
        if geom.get("type") != "LineString":
            continue
        coords = geom.get("coordinates") or []
        if len(coords) < 2:
            continue
        props = feat.get("properties") or {}
        uic = (props.get("uic_ref") or "").strip()
        ref = (props.get("local_ref") or "").strip()
        if not uic or not ref:
            continue
        n = len(coords)
        cx = sum(c[0] for c in coords) / n
        cy = sum(c[1] for c in coords) / n
        index[(uic, ref)].append((cx, cy))
    return index


def _snap_stop(index, uic: str, ref: str, anchor_lon: float, anchor_lat: float):
    """Return (lon, lat) of the OSM platform matching (uic, ref) within
    SANITY_RADIUS_M of the anchor, or None if no match. When multiple OSM
    ways share the same (uic, ref) — rare — pick the nearest."""
    candidates = index.get((uic, ref))
    if not candidates:
        return None
    cos_lat = cos(radians(anchor_lat))
    best_d_sq = (SANITY_RADIUS_M ** 2)
    best_pt = None
    for plon, plat in candidates:
        dx = (anchor_lon - plon) * 111320.0 * cos_lat
        dy = (anchor_lat - plat) * 111320.0
        d_sq = dx * dx + dy * dy
        if d_sq < best_d_sq:
            best_d_sq = d_sq
            best_pt = (plon, plat)
    return best_pt


ANCHORS_JSON = ROOT / "data" / "osm" / "quay_anchors.json"


def _load_anchors() -> dict:
    """Quay anchors from the station walk network, if it has been built.

    A missing file is a soft absence: the platform-code snap below still
    runs, and every stop keeps a usable coord. It only means walks into
    stacked stations stay as wrong as they were."""
    if not ANCHORS_JSON.exists():
        print(f"note: {ANCHORS_JSON.name} absent — "
              "run scripts/routing/build_station_walk_network.py for platform anchors")
        return {}
    return json.loads(ANCHORS_JSON.read_text())


IDENTITY_JSON = ROOT / "data" / "gtfs_filtered" / "stop_identity.json"


def _load_identity() -> dict:
    """Step 04's stop identity table (see sloid-stop-identity.md): the
    per-stop UIC / track / sector, which the SLOID-scheme stop_ids no
    longer carry and pfaedle's stops.txt strips."""
    if not IDENTITY_JSON.exists():
        sys.exit(f"missing {IDENTITY_JSON} — run pipeline step 4 first")
    return json.loads(IDENTITY_JSON.read_text())


SEATED = "4"  # GTFS transfer_type: stay seated, same vehicle continues

# Road vehicles that cannot split into two: basic GTFS bus (3) and
# trolleybus (11), extended bus (700–799, incl. 715 demand-responsive) and
# trolleybus (800).
def _is_bus(route_type: str) -> bool:
    try:
        rt = int(route_type)
    except (TypeError, ValueError):
        return False
    return rt in (3, 11, 800) or 700 <= rt <= 799


def _service_days() -> dict:
    """service_id → bitmask of active days (bit i = day i after the
    base below)."""
    def parse(s: str) -> dt.date:
        return dt.date(int(s[:4]), int(s[4:6]), int(s[6:8]))

    cal_path = GTFS_IN / "calendar.txt"
    cal = []
    if cal_path.exists():
        with open(cal_path, encoding="utf-8-sig", newline="") as f:
            cal = list(csv.DictReader(f))
    # Base a year before the earliest calendar start; calendar_dates.txt
    # (~250 MB) is streamed, and the rare date before the base is ignored —
    # the masks only need to show which trips share a day.
    base = (min(parse(r["start_date"]) for r in cal) if cal
            else dt.date.today()) - dt.timedelta(days=366)
    weekdays = ("monday", "tuesday", "wednesday", "thursday", "friday",
                "saturday", "sunday")
    days: dict = {}
    for r in cal:
        a, b = parse(r["start_date"]), parse(r["end_date"])
        on = [r[w] == "1" for w in weekdays]
        m = 0
        for i in range((a - base).days, (b - base).days + 1):
            if on[(base + dt.timedelta(days=i)).weekday()]:
                m |= 1 << i
        days[r["service_id"]] = m
    dates_path = GTFS_IN / "calendar_dates.txt"
    if dates_path.exists():
        with open(dates_path, encoding="utf-8-sig", newline="") as f:
            reader = csv.reader(f)
            header = next(reader, [])
            i_sid = header.index("service_id")
            i_date = header.index("date")
            i_kind = header.index("exception_type")
            for row in reader:
                i = (parse(row[i_date]) - base).days
                if i < 0:
                    continue
                sid = row[i_sid]
                m = days.get(sid, 0)
                days[sid] = (m | (1 << i)) if row[i_kind] == "1" else (m & ~(1 << i))
    return days


def _prune_bus_seated_forks(out_path: Path) -> bool:
    """Write `transfers.txt` to out_path without same-day bus seated forks.

    A fork: one trip with ≥2 seated successors (or predecessors) of which
    at least two run on a common day. When that pivot trip is a bus, every
    seated link at the fork is dropped. All other rows pass through
    unchanged, in order. Returns False (nothing written — the caller
    hardlinks the file) when the feed has no trip-level transfer columns."""
    src = GTFS_IN / "transfers.txt"
    # Two streaming passes (the file is ~1.3 M rows): collect the seated
    # links, then rewrite. Rows are copied as parsed, columns untouched.
    with open(src, encoding="utf-8-sig", newline="") as f:
        reader = csv.reader(f)
        header = next(reader, [])
        if not {"transfer_type", "from_trip_id", "to_trip_id"} <= set(header):
            print("transfers.txt: no trip-level columns — hardlinked unchanged")
            return False
        i_type = header.index("transfer_type")
        i_from = header.index("from_trip_id")
        i_to = header.index("to_trip_id")
        succ: dict = defaultdict(list)
        pred: dict = defaultdict(list)
        for row in reader:
            if len(row) > i_type and row[i_type] == SEATED:
                a, b = row[i_from], row[i_to]
                if a and b:
                    succ[a].append(b)
                    pred[b].append(a)
    candidates = {t for t, v in succ.items() if len(v) > 1}
    candidates |= {t for t, v in pred.items() if len(v) > 1}

    drop: set = set()
    if candidates:
        neighbours = set()
        for t in candidates:
            neighbours.update(succ.get(t, ()))
            neighbours.update(pred.get(t, ()))
        wanted = candidates | neighbours
        bus_routes = set()
        with open(GTFS_IN / "routes.txt", encoding="utf-8-sig", newline="") as f:
            for r in csv.DictReader(f):
                if _is_bus(r.get("route_type", "")):
                    bus_routes.add(r["route_id"])
        service = _service_days()
        trip_days: dict = {}
        trip_bus: dict = {}
        with open(GTFS_IN / "trips.txt", encoding="utf-8-sig", newline="") as f:
            for r in csv.DictReader(f):
                t = r["trip_id"]
                if t in wanted:
                    trip_days[t] = service.get(r["service_id"], 0)
                    trip_bus[t] = r["route_id"] in bus_routes

        def same_day(trips) -> bool:
            seen = 0
            for t in trips:
                d = trip_days.get(t, 0)
                if seen & d:
                    return True
                seen |= d
            return False

        for t in candidates:
            if not trip_bus.get(t):
                continue
            if len(succ.get(t, ())) > 1 and same_day(succ[t]):
                drop.update((t, b) for b in succ[t])
            if len(pred.get(t, ())) > 1 and same_day(pred[t]):
                drop.update((a, t) for a in pred[t])

    n_seated = 0
    n_dropped = 0
    by_agency_route: Counter = Counter()
    tmp = out_path.with_suffix(".txt.tmp")
    with open(src, encoding="utf-8-sig", newline="") as fin, \
         open(tmp, "w", encoding="utf-8", newline="") as fout:
        reader = csv.reader(fin)
        writer = csv.writer(fout, lineterminator="\n")
        writer.writerow(next(reader))
        for row in reader:
            if len(row) > i_type and row[i_type] == SEATED:
                n_seated += 1
                key = (row[i_from], row[i_to])
                if key in drop:
                    n_dropped += 1
                    # Trip ids carry the route ('.ojp-92-4-F.1.TA.11.j26').
                    t = key[0]
                    by_agency_route[t.split(".")[1] if t.startswith(".") else t] += 1
                    continue
            writer.writerow(row)
    tmp.replace(out_path)
    top = ", ".join(f"{k} {v}" for k, v in by_agency_route.most_common(5))
    print(f"transfers.txt: dropped {n_dropped} of {n_seated} stay-seated "
          f"links at same-day bus forks" + (f" (top: {top})" if top else ""))
    return True


def main() -> None:
    if not GTFS_IN.exists():
        sys.exit(f"missing {GTFS_IN} — run pipeline steps 1–5 first")
    index = _load_platforms()
    identity = _load_identity()
    anchors = _load_anchors()

    # Read stops.txt into memory, indexed by stop_id for parent lookup.
    stops_path = GTFS_IN / "stops.txt"
    if not stops_path.exists():
        sys.exit(f"missing {stops_path}")
    with open(stops_path, encoding="utf-8-sig", newline="") as f:
        reader = csv.DictReader(f)
        fieldnames = reader.fieldnames or []
        rows = list(reader)

    parent_coord: dict = {}
    for row in rows:
        if row.get("location_type") == "1":
            try:
                parent_coord[row["stop_id"]] = (
                    float(row["stop_lon"]),
                    float(row["stop_lat"]),
                )
            except (KeyError, TypeError, ValueError):
                continue

    n_snapped = 0
    n_anchored = 0
    n_no_code = 0
    n_no_match = 0
    max_shift_m = 0.0

    def apply_shift(row, lon, lat):
        """Overwrite the row's coord, returning the distance moved."""
        nonlocal max_shift_m
        try:
            old_lon = float(row["stop_lon"])
            old_lat = float(row["stop_lat"])
            cos_lat = cos(radians(old_lat))
            dx = (old_lon - lon) * 111320.0 * cos_lat
            dy = (old_lat - lat) * 111320.0
            shift = (dx * dx + dy * dy) ** 0.5
            if shift > max_shift_m:
                max_shift_m = shift
        except (KeyError, TypeError, ValueError):
            pass
        row["stop_lon"] = f"{lon:.6f}"
        row["stop_lat"] = f"{lat:.6f}"

    for row in rows:
        anchor_rec = anchors.get(row["stop_id"])
        if anchor_rec is not None:
            apply_shift(row, anchor_rec["lon"], anchor_rec["lat"])
            n_anchored += 1
            continue
        ident = identity.get(row["stop_id"]) or {}
        uic = ident.get("uic", "")
        # Sector variants try their sector-range code first (a matching
        # OSM way is the most precise position), then their track; plain
        # stops use their track code (sloid-stop-identity.md § Routing
        # sidecar).
        codes = [c for c in (ident.get("sector", ""), ident.get("track", ""))
                 if c]
        parent_id = (row.get("parent_station") or "").strip()
        if not uic or not codes:
            n_no_code += 1
            continue
        # Anchor snap search from the parent centroid when available (child
        # coord may already be off, e.g. on the road); fall back to child.
        anchor = parent_coord.get(parent_id)
        if anchor is None:
            try:
                anchor = (float(row["stop_lon"]), float(row["stop_lat"]))
            except (KeyError, TypeError, ValueError):
                continue
        snap = None
        for code in codes:
            snap = _snap_stop(index, uic, code, anchor[0], anchor[1])
            if snap is not None:
                break
        if snap is None:
            n_no_match += 1
            continue
        apply_shift(row, snap[0], snap[1])
        n_snapped += 1

    # Rebuild the output dir from scratch — cheap because everything except
    # stops.txt is hardlinked. Nuke-and-rebuild avoids stale files if
    # data/gtfs_routed/ dropped one between runs.
    if GTFS_OUT.exists():
        for f in GTFS_OUT.iterdir():
            if f.is_file() or f.is_symlink():
                f.unlink()
    GTFS_OUT.mkdir(parents=True, exist_ok=True)

    # Write modified stops.txt atomically.
    tmp = GTFS_OUT / "stops.txt.tmp"
    with open(tmp, "w", encoding="utf-8", newline="") as fout:
        writer = csv.DictWriter(fout, fieldnames=fieldnames)
        writer.writeheader()
        writer.writerows(rows)
    tmp.replace(GTFS_OUT / "stops.txt")

    own_files = {"stops.txt"}
    if ((GTFS_IN / "transfers.txt").exists()
            and _prune_bus_seated_forks(GTFS_OUT / "transfers.txt")):
        own_files.add("transfers.txt")

    # Hardlink everything else. Symlinks would work on native Linux but
    # Docker Desktop on macOS may not follow them through the bind mount.
    # On native Linux the pfaedle container writes gtfs_routed/ as root,
    # and fs.protected_hardlinks then rejects hardlinks to files the
    # user cannot write (EPERM) — fall back to `cp --reflink=auto`,
    # which is an instant copy-on-write clone on btrfs/XFS and a plain
    # copy elsewhere. macOS never takes this branch.
    n_hardlinked = 0
    for src in GTFS_IN.iterdir():
        if not src.is_file() or src.name in own_files:
            continue
        dst = GTFS_OUT / src.name
        try:
            os.link(src, dst)
        except OSError:
            subprocess.run(
                ["cp", "--reflink=auto", str(src), str(dst)], check=True
            )
        n_hardlinked += 1

    print(
        f"stops.txt: {n_anchored} anchored on platform walk lines, "
        f"{n_snapped} snapped to OSM platforms, "
        f"{n_no_match} skipped (platform_code set but no OSM match), "
        f"{n_no_code} skipped (no platform_code / not a child stop). "
        f"Max shift {max_shift_m:.0f} m."
    )
    print(f"Hardlinked {n_hardlinked} other GTFS files. → {GTFS_OUT}")


if __name__ == "__main__":
    main()
