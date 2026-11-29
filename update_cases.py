#!/usr/bin/env python3
"""
Daily USDA confirmed-case updater for the screwworm map.

Source: USDA APHIS "Confirmed cases" page, which embeds a public Tableau
dashboard. Its "ExportToCSV" worksheet is the same table as the dashboard's
Download button: one row per confirmed animal case or fly-trap detection with
state, county, case type, species, status and confirmed date.

How: read the dashboard URL off the APHIS page (it changes when USDA
republishes), open it in headless Chromium, capture Tableau's bootstrap
response and decode the worksheet (tableau_decode.py).

Output: cases.json — one record per case with date, day index, state, county,
type, species, status and a map position. USDA gives only the county, so each
case is placed INSIDE its county on a sunflower spiral around the county
center (deterministic: ordered by date, then a hash of USDA's animal ID, so
existing dots never move when new cases are added). Positions are approximate
by design and the map says so. The animal ID itself is never written out.

Safety: refuses to overwrite cases.json if the new table is empty or more
than 20% smaller than the stored one (dashboard broken/filtered), and exits
non-zero so the workflow opens an issue.

Usage: python update_cases.py [--commit]
"""
import argparse
import asyncio
import datetime as dt
import hashlib
import json
import math
import os
import re
import sys
import unicodedata
import urllib.request

import tableau_decode

APHIS_PAGE = ("https://www.aphis.usda.gov/animals/animal-health/livestock-and-poultry-disease/"
              "stop-screwworm/current-status/confirmed")
FALLBACK_VIEW = ("https://publicdashboards.dl.usda.gov/t/MRP_PUB/views/"
                 "NewWorldScrewwormPublicReporting_17805168329840/SummaryDashboard")
SHEET = "ExportToCSV"
NOTE = ("Positions are approximate: placed inside the reported county, within the infested zone "
        "drawn for it when there is one; not the premises.")
MAP_SHEET = "New State Map No Dependencies"
OUT = "cases.json"
COUNTY_FILES = {"Texas": "counties-tx.geojson", "New Mexico": "counties-nm-az.geojson",
                "Arizona": "counties-nm-az.geojson"}
STATE_ABBR = {"Texas": None, "New Mexico": "NM", "Arizona": "AZ"}
DAY_ZERO = dt.date(2026, 5, 30)
SPIRAL_STEP_DEG = 0.05      # ~5.5 km between neighbouring dots in a county
UA = {"User-Agent": "Mozilla/5.0 (screwworm-map case updater; "
                    "+https://github.com/wrcage/Screwworm-Sterile-fly-dispersal-flight-tracks)"}


def log(m):
    print("[cases] " + m, flush=True)


# --- fetch ------------------------------------------------------------------

def dashboard_url():
    try:
        req = urllib.request.Request(APHIS_PAGE, headers=UA)
        html = urllib.request.urlopen(req, timeout=60).read().decode("utf-8", "replace")
        m = re.search(r'src="(https://publicdashboards\.dl\.usda\.gov/[^"]+/views/[^"?]+)', html)
        if m:
            return m.group(1)
        log("WARNING: no dashboard iframe found on APHIS page; using last known URL")
    except Exception as e:
        log("WARNING: APHIS page unreachable (%s); using last known URL" % e)
    return FALLBACK_VIEW


async def fetch_bootstrap(view_url):
    """Return Tableau response bodies that may hold the data: the bootstrap
    first, then any later command responses (USDA's dashboard started deferring
    its data in late Nov 2026). ':render=true' asks for client-side rendering,
    so the data is sent to the browser instead of drawn on the server."""
    from playwright.async_api import async_playwright
    url = view_url + "?:embed=y&:isGuestRedirectFromVizportal=y&:showVizHome=no&:render=true"
    got = []
    errs = []
    async with async_playwright() as p:
        b = await p.chromium.launch()
        pg = await b.new_page(viewport={"width": 1600, "height": 1200})

        async def on_resp(r):
            if "bootstrapSession" in r.url or "/commands/" in r.url:
                try:
                    got.append((r.url, await r.text()))
                except Exception as e:
                    errs.append(str(e))
        pg.on("response", on_resp)
        await pg.goto(url, wait_until="load", timeout=120000)
        for _ in range(60):              # Tableau never goes network-idle
            if any("presModelMap" in t and "dataDictionary" in t for _, t in got):
                await pg.wait_for_timeout(3000)
                break
            await pg.wait_for_timeout(1000)
        await b.close()
    log("captured %d Tableau responses: %s" % (len(got), ", ".join(
        "%s(%dk%s)" % (u.split("/")[-1].split("?")[0], len(t) // 1000, ",data" if "dataDictionary" in t else "")
        for u, t in got)))
    if not got:
        raise RuntimeError("no Tableau bootstrap captured (%s)" % (errs[:1] or "timeout"))
    return got


# --- geometry -----------------------------------------------------------------

def norm(s):
    s = unicodedata.normalize("NFKD", s or "").encode("ascii", "ignore").decode()
    return re.sub(r"[^a-z]", "", s.lower().replace("county", ""))


def load_counties():
    out = {}
    for state, f in COUNTY_FILES.items():
        for ft in json.load(open(f, encoding="utf-8"))["features"]:
            p = ft["properties"]
            if STATE_ABBR[state] and p.get("state") != STATE_ABBR[state]:
                continue
            out[(state, norm(p["name"]))] = ft["geometry"]
    return out


def polys(geom):
    return [geom["coordinates"]] if geom["type"] == "Polygon" else geom["coordinates"]


def inside(lon, lat, geom):
    for poly in polys(geom):
        ring_hits = 0
        for ri, ring in enumerate(poly):
            c = False
            j = len(ring) - 1
            for i in range(len(ring)):
                xi, yi = ring[i][0], ring[i][1]
                xj, yj = ring[j][0], ring[j][1]
                if (yi > lat) != (yj > lat) and lon < (xj - xi) * (lat - yi) / (yj - yi + 1e-15) + xi:
                    c = not c
                j = i
            if ri == 0 and not c:
                break
            if ri > 0 and c:            # inside a hole
                ring_hits = -1
                break
            ring_hits = 1
        if ring_hits == 1:
            return True
    return False


def center(geom):
    """Area-weighted centroid of the largest outer ring; if that falls outside
    (odd shapes), the grid point deepest inside the county."""
    best = max(polys(geom), key=lambda p: len(p[0]))[0]
    a = cx = cy = 0.0
    for i in range(len(best) - 1):
        x0, y0 = best[i][0], best[i][1]
        x1, y1 = best[i + 1][0], best[i + 1][1]
        f = x0 * y1 - x1 * y0
        a += f; cx += (x0 + x1) * f; cy += (y0 + y1) * f
    if a:
        cx, cy = cx / (3 * a), cy / (3 * a)
        if inside(cx, cy, geom):
            return cx, cy
    xs = [p[0] for p in best]; ys = [p[1] for p in best]
    pts = [(min(xs) + (max(xs) - min(xs)) * i / 20, min(ys) + (max(ys) - min(ys)) * j / 20)
           for i in range(1, 20) for j in range(1, 20)]
    pts = [q for q in pts if inside(q[0], q[1], geom)]
    return pts[len(pts) // 2] if pts else (sum(xs) / len(xs), sum(ys) / len(ys))


def spiral_point(c, k, step=SPIRAL_STEP_DEG):
    """k-th point of a sunflower (Vogel) spiral around center c=(lon,lat)."""
    r = step * math.sqrt(k)
    t = k * math.radians(137.508)
    return (c[0] + r * math.cos(t) / math.cos(math.radians(c[1])), c[1] + r * math.sin(t))


# --- build ----------------------------------------------------------------------

def parse_date(s):
    m = re.match(r"(\d{1,2})/(\d{1,2})/(\d{4})", s or "")
    return dt.date(int(m.group(3)), int(m.group(1)), int(m.group(2))) if m else None


def build(tables):
    t = tables.get(SHEET)
    if not t:
        raise RuntimeError("worksheet %r not found; have %s" % (SHEET, list(tables)))
    n = len(t["County"])
    rows = []
    for i in range(n):
        d = parse_date(t["Confirmed Date"][i])
        if not d:
            continue
        rows.append({
            "date": d.isoformat(), "day": (d - DAY_ZERO).days,
            "state": t["State"][i], "county": t["County"][i],
            "type": t["Case Type"][i], "species": t["Species"][i],
            "status": t["Status"][i],
            "_key": hashlib.sha1((t.get("Animal ID", [""] * n)[i] or str(i)).encode()).hexdigest(),
        })
    # fallback county centers from USDA's own map sheet
    fallback = {}
    m = tables.get(MAP_SHEET) or {}
    for i in range(len(m.get("County", []))):
        try:
            fallback[(m["State"][i], norm(m["County"][i]))] = (
                float(m["Longitude (generated)"][i]), float(m["Latitude (generated)"][i]))
        except Exception:
            pass
    rows.sort(key=lambda r: (r["date"], r["_key"]))
    unmatched = place(rows, fallback)
    for r in rows:
        r.pop("_key", None)
    if unmatched:
        log("WARNING: counties not in county files (USDA centroid used): " + "; ".join(sorted(unmatched)))
    return [r for r in rows if r["lon"] is not None]


# --- placement inside infested zones --------------------------------------------
#
# USDA gives only the county. To keep dots honest and readable, each case is put
# inside the INFESTED ZONE that covers its county:
#   1. a zone (new or reshaped) that appeared in that county around the case
#      date (ZONE_MATCH_BEFORE days before .. ZONE_MATCH_AFTER days after) --
#      TAHC/NM/AZ draw a zone right after a confirmed case, so that polygon is
#      where the case is;
#   2. else the zone in force in that county on the case date;
#   3. else the next zone drawn there later, else the last one before;
#   4. else (no infested zone has ever touched the county) the county itself.
# The dot goes at the center of (zone AND county); more cases in the same zone
# spiral out from there and never leave it. Placement is recomputed on every
# run, so a dot moves into its zone once the zone is published.

ZONES_FILE = "zones-timeline.json"
ZONE_MATCH_BEFORE = 3
ZONE_MATCH_AFTER = 21
GRID_N = 60                    # sample grid per county for zone/county overlap


def bbox(geom):
    xs = [p[0] for poly in polys(geom) for ring in poly for p in ring]
    ys = [p[1] for poly in polys(geom) for ring in poly for p in ring]
    return min(xs), min(ys), max(xs), max(ys)


def load_infested():
    try:
        t = json.load(open(ZONES_FILE, encoding="utf-8"))
    except Exception as e:
        log("WARNING: %s unreadable (%s); placing by county only" % (ZONES_FILE, e))
        return []
    out = []
    for i, z in enumerate(t.get("zones", [])):
        if z.get("kind") != "infested" or not z.get("geometry"):
            continue
        out.append({"id": "%s@%s#%d" % (z.get("gid"), z.get("from"), i), "from": z["from"],
                    "to": z.get("to"), "geom": z["geometry"], "bb": bbox(z["geometry"])})
    return out


def county_samples(geom):
    x0, y0, x1, y1 = bbox(geom)
    pts = [(x0 + (x1 - x0) * (i + 0.5) / GRID_N, y0 + (y1 - y0) * (j + 0.5) / GRID_N)
           for i in range(GRID_N) for j in range(GRID_N)]
    return [p for p in pts if inside(p[0], p[1], geom)]


def pick_zone(day, overlaps):
    """overlaps: list of (zone, pts in zone AND county, NEW pts -- the part of
    the county this zone added that no infested zone covered the day before)."""
    def active(z, d):
        return z["from"] <= d and (z["to"] is None or z["to"] >= d)
    near = [o for o in overlaps if day - ZONE_MATCH_BEFORE <= o[0]["from"] <= day + ZONE_MATCH_AFTER]
    grew = [o for o in near if len(o[2]) >= 3]
    if grew:
        # the zone that added the most new ground in this county, discounted
        # a little per day away from the case date
        return max(grew, key=lambda o: len(o[2]) / (1 + 0.25 * abs(o[0]["from"] - day)))
    if near:
        return min(near, key=lambda o: (abs(o[0]["from"] - day), -len(o[1])))
    act = [o for o in overlaps if active(o[0], day)]
    if act:
        return max(act, key=lambda o: (o[0]["from"], len(o[1])))
    later = [o for o in overlaps if o[0]["from"] > day]
    if later:
        return min(later, key=lambda o: o[0]["from"])
    if overlaps:
        return max(overlaps, key=lambda o: (o[0]["to"] or 10**6))
    return None


def region_center(pts):
    mx = sum(p[0] for p in pts) / len(pts)
    my = sum(p[1] for p in pts) / len(pts)
    return min(pts, key=lambda p: (p[0] - mx) ** 2 + (p[1] - my) ** 2)


def place(rows, fallback=None):
    """Set lon/lat on each row (rows already in stable date order)."""
    fallback = fallback or {}
    counties = load_counties()
    zones = load_infested()
    cache = {}
    next_k = {}
    unmatched = set()
    for r in rows:
        ck = (r["state"], norm(r["county"]))
        geom = counties.get(ck)
        if geom is None:
            unmatched.add("%s, %s" % (r["county"], r["state"]))
            c = fallback.get(ck)
            if c is None:
                if r.get("lon") is None:
                    r["lon"] = r["lat"] = None
                continue
            k = next_k.get(ck, 0)
            p = spiral_point(c, k)
            next_k[ck] = k + 1
            r["lon"], r["lat"] = round(p[0], 4), round(p[1], 4)
            continue
        if ck not in cache:
            samples = county_samples(geom)
            cx0, cy0, cx1, cy1 = bbox(geom)
            ov = []
            for z in zones:
                zx0, zy0, zx1, zy1 = z["bb"]
                if zx1 < cx0 or zx0 > cx1 or zy1 < cy0 or zy0 > cy1:
                    continue
                pts = [p for p in samples if inside(p[0], p[1], z["geom"])]
                if len(pts) >= 3:
                    ov.append([z, pts])
            for o in ov:                     # new ground each zone added in this county
                prior = [q[0]["geom"] for q in ov if q[0] is not o[0]
                         and q[0]["from"] <= o[0]["from"] - 1
                         and (q[0]["to"] is None or q[0]["to"] >= o[0]["from"] - 1)]
                o.append([p for p in o[1] if not any(inside(p[0], p[1], g) for g in prior)])
            cache[ck] = (samples, ov)
        samples, ov = cache[ck]
        o = pick_zone(r["day"], ov)
        if o:
            zone, pts, newpts = o
            near_case = r["day"] - ZONE_MATCH_BEFORE <= zone["from"] <= r["day"] + ZONE_MATCH_AFTER
            if near_case and len(newpts) >= 3:
                pts = newpts                 # center of the ground the new zone added
            gk = (ck, zone["id"], len(pts))
            ok = lambda x, y, zg=zone["geom"]: inside(x, y, geom) and inside(x, y, zg)
        else:
            pts = samples or [center(geom)]
            gk = (ck, None)
            ok = lambda x, y: inside(x, y, geom)
        if gk not in next_k:
            next_k[gk] = 0
        c = cache.setdefault(("_c",) + gk, region_center(pts))
        # spiral step scales with the region so small zones still fit their dots
        step = max(0.01, min(SPIRAL_STEP_DEG, (len(pts) / max(len(samples), 1)) ** 0.5 * SPIRAL_STEP_DEG))
        k = next_k[gk]
        p = None
        for _ in range(400):
            q = spiral_point(c, k, step)
            k += 1
            if ok(q[0], q[1]):
                p = q
                break
        if p is None:                       # region too small: reuse sample points
            p = pts[k % len(pts)]
        next_k[gk] = k
        r["lon"], r["lat"] = round(p[0], 4), round(p[1], 4)
        r["zone"] = bool(o)
    return unmatched


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--commit", action="store_true", default=os.environ.get("COMMIT") == "1")
    ap.add_argument("--bootstrap-file", help="decode a saved bootstrap instead of fetching")
    ap.add_argument("--place-only", action="store_true",
                    help="re-place the dots in the existing cases.json (after a zone update); no USDA fetch")
    args = ap.parse_args()

    if args.place_only:
        doc = json.load(open(OUT, encoding="utf-8"))
        rows = doc["cases"]
        before = [(c.get("lon"), c.get("lat")) for c in rows]
        place(rows)
        moved = sum(1 for c, b in zip(rows, before) if (c["lon"], c["lat"]) != b)
        log("re-placed: %d of %d dots moved; %d inside an infested zone" % (
            moved, len(rows), sum(1 for c in rows if c.get("zone"))))
        if args.commit and moved:
            doc["note"] = NOTE
            with open(OUT, "w", encoding="utf-8") as f:
                json.dump(doc, f, separators=(",", ":"), ensure_ascii=False)
            log("wrote %s" % OUT)
        return 0

    if args.bootstrap_file:
        text = open(args.bootstrap_file, encoding="utf-8").read()
    else:
        view = dashboard_url()
        log("dashboard: " + view)
        texts = asyncio.run(fetch_bootstrap(view))
        text = None
        for u, t in texts:
            try:
                tables = tableau_decode.decode(t)
                if SHEET in tables:
                    text = t
                    break
            except Exception as e:
                log("  %s: %s" % (u.split("/")[-1].split("?")[0], e))
        if text is None:
            raise RuntimeError("no Tableau response held the %r worksheet" % SHEET)
    cases = build(tableau_decode.decode(text))
    kinds = {}
    for c in cases:
        kinds[c["type"]] = kinds.get(c["type"], 0) + 1
    log("cases: %d %s; dates %s .. %s" % (len(cases), kinds,
        min(c["date"] for c in cases) if cases else "-", max(c["date"] for c in cases) if cases else "-"))

    prev = 0
    if os.path.exists(OUT):
        prev = len(json.load(open(OUT)).get("cases", []))
    if not cases or (prev and len(cases) < 0.8 * prev):
        log("REFUSING to write: %d cases now vs %d stored (dashboard broken or filtered?)" % (len(cases), prev))
        return 2
    if not args.commit:
        log("DRY RUN — not writing %s" % OUT)
        return 0
    doc = {"source": "USDA APHIS confirmed cases dashboard (ExportToCSV worksheet)",
           "page": APHIS_PAGE,
           "note": NOTE,
           "updated": dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
           "cases": cases}
    with open(OUT, "w", encoding="utf-8") as f:
        json.dump(doc, f, separators=(",", ":"), ensure_ascii=False)
    log("wrote %s (%d cases, was %d)" % (OUT, len(cases), prev))
    return 0


if __name__ == "__main__":
    sys.exit(main())
