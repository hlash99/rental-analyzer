"""Long-term market rent for a US home, unit by unit.

    estimate_rent(subject, units, cache_dir) -> dict

Live asking rents near the subject (Realtor.com, through HomeHarvest's scraper, which takes a
coordinate and a radius, so the street address is never sent) go through a small hedonic model

    log(rent) = market level + b . (size, beds, baths, home type, updated) + local residual

b starts from coefficients pooled over several US markets (PRIOR_BETA) and moves toward the local
comps as they accumulate. The comp estimate is then averaged, by inverse variance, with a prior
from HUD Small Area FMR (by bedroom), Zillow ZORI and Census median rent, and moved from asking to
signed rent. Range widths come from a backtest (`python rent.py --backtest`), not from the
regression's own standard errors.

Nothing here prints an address or a coordinate: this runs in public CI logs. The returned dict and
the files in cache_dir DO hold comp addresses, so keep both out of public output.
"""
import csv
import datetime as dt
import hashlib
import io
import json
import math
import os
import re
import sys
import threading
import time

import numpy as np
import requests

UA = {"User-Agent": "rental-analyzer/1.0 (python-requests)"}
ZORI = "https://files.zillowstatic.com/research/public_csvs/zori/{}_zori_uc_sfrcondomfr_sm_month.csv"
HUD = "https://services.arcgis.com/VTyQ9soqVukalItT/arcgis/rest/services/"
ACS = "https://data.census.gov/api/access/data/table"

# ------------------------------------------------------------------ constants
# Pooled within-neighbourhood hedonic on ~6,300 priced units in 9 metros (Realtor.com asking rents, 2026-12-22):
# Menlo Park, San Jose, Sacramento, Austin, Cleveland, Tampa, Indianapolis, Raleigh, Phoenix. Each listing is
# compared with others within about a mile. PRIOR_SD is roughly how much a coefficient moved between metros.
#   sqft elasticity 0.50; +5.6% a bedroom at the same size; +12% a bath; updated +3.5%; 50 years older -5%;
#   ADU-type listing +8% over an apartment of the same size and beds (standard error 3.4%, about 38 listings).
FEATS = ["lsqft", "beds", "studio", "baths", "sfr", "townhouse", "condo", "multi", "remodel", "adu", "age50", "value_psf"]
PRIOR_BETA = np.array([0.504, 0.056, 0.086, 0.119, 0.009, -0.028, -0.026, -0.007, 0.035, 0.078, -0.053, 0.210])
PRIOR_SD = np.array([0.12, 0.04, 0.05, 0.08, 0.10, 0.12, 0.10, 0.10, 0.03, 0.08, 0.06, 0.08])
TUNE = dict(near=8.0, hmin=0.35, size=0.5, beds=1.5, other_type=0.5, no_sqft=0.6, recency=150.0, noise=0.12, local_k=1.0, local_h=0.4)
# How far to trust comps over the HUD/ZORI prior, from deleting comps at random in the backtest: the best weight was
# 0.85-0.90 with ~55 effective listings, 0.75 with 20, 0.60 with 9, 0.50 with 4, 0.40 with 2.
BLEND_MAX, BLEND_K = 0.92, 4.0
# Half-width of the ~80% range in log rent: RANGE[0] + RANGE[1] * comp scatter + RANGE[2] / sqrt(effective listings + 1)
RANGE = (0.09, 0.80, 0.14)
RANGE_PRIOR_ONLY = 0.32
# Asking -> signed. 31% of single-unit rentals on Zillow had cut the ask at least once, median cut 4.3% (EasyRental,
# December 2026) = 1.3% on average so far; the remaining ~0.7% (later cuts, negotiation) is an ASSUMPTION. ADUs and
# plex units compete with apartment buildings, where ~40% of Zillow listings carry a concession (Zillow, October
# 2026): another 1% is taken off, also an ASSUMPTION. No published ask-to-lease series for houses was found.
ASK_TO_SIGNED = {"sfr": 0.98, "townhouse": 0.98, "condo": 0.98, "multi": 0.97, "adu": 0.97, "apt": 0.97}
# Detached vs attached: no difference. Oregon DEQ's Portland owner survey (2014, Exhibit P) found the same $800 median
# for both, and arm's-length attached ADUs a little ABOVE same-size apartments ($872 vs $778). The two cuts below are
# ASSUMPTIONS; Wegmann & Chapple (2012) found often-unpermitted Bay Area ADUs 19% cheaper, partly from being smaller.
ADU_KIND = {"detached": 1.0, "attached": 1.0, "garage": 1.0, "jadu": 0.90, "junior": 0.90}      # any other kind = 1.0
ADU_UNPERMITTED = 0.90
SQFT_BY_BEDS = {0: 480, 1: 700, 2: 1000, 3: 1450, 4: 2000, 5: 2600, 6: 3200}
RADII = [1.0, 2.0, 4.0, 8.0, 15.0]
MAX_PAGES = 2          # 200 listings a page
CACHE_DAYS = 3

TYPE_MAP = {"apartment": "apt", "single_family": "sfr", "condos": "condo", "condo": "condo", "coop": "condo",
            "townhomes": "townhouse", "townhouse": "townhouse", "condo_townhome": "townhouse",
            "condo_townhome_rowhome_coop": "townhouse", "duplex_triplex": "multi", "multi_family": "multi"}
HOUSE_TYPES = ["single_family", "condos", "townhomes", "duplex_triplex", "multi_family", "condo_townhome",
               "condo_townhome_rowhome_coop"]

DROP = {
    "furnished": r"(?<!un)(?<!un-)\bfurnished\b(?! ?\+)",
    "short_term": r"short[- ]term (?:rental|lease|stay)s? (?:only|available|ok|welcome)|per night|nightly|/night|weekly rate|"
                  r"vacation rental|corporate housing|\bsub-?(?:let|lease)\b|airbnb|month[- ]to[- ]month only",
    "room": r"rooms? for rent|private (?:bed)?room (?:in|for|with|:)|private bedroom:|private (?:upstairs |downstairs )?bedroom,|"
            r"shared (?:bath|kitchen|living|hous|liv)|co-?living|by the (?:bed|room)|per (?:bed|person|room)\b|rent(?:ing)? (?:a|the|one) room|"
            r"room ?mates?\b|single room occupancy|\bSRO\b",
    "student": r"student (?:housing|living|apartment)",
    "senior": r"\b(?:55|62)\s?(?:\+|and (?:over|older|better|up)|or (?:older|over|better)|years)|senior (?:living|community|housing|apartment|citizen|center)|"
              r"age[- ]restricted|active adult|assisted living",
    "income_restricted": r"income[- ](?:restrict|limit|qualif|based)|LIHTC|tax[- ]credit|below[- ]market[- ]rate|\bBMR\b|\bAMI\b|"
                         r"area median income|affordable housing (?:community|program|unit|apartment)|rent[- ]restricted|section 8 only",
    "not_a_home": r"parking space for rent|storage (?:space|unit) for rent|office space|retail space|commercial (?:space|unit)",
}
DROP_RE = {k: re.compile(v, re.I) for k, v in DROP.items()}
SOFT_FURN = re.compile(r"furnished (?:option|upgrade|living upgrade|unit|1|2|apartments? available)|(?:option|upgrade|available|offer)\w*"
                       r"(?: \w+){0,3} furnished|basement is (?:partially )?furnished|unfurnished|not furnished|furnished or", re.I)
ADU_RE = re.compile(r"\bJ?ADU\b|accessory dwelling|in-?law (?:unit|suite|apartment|studio)|guest ?house|granny|back ?house|"
                    r"rear (?:house|cottage|unit)|carriage house|casita|cottage|garage apartment", re.I)
REMODEL_RE = re.compile(r"remodel|renovat|rebuilt|fully updated|newly (?:updated|built)|brand[- ]new|gut", re.I)
CONCESSION_RE = re.compile(r"(?:weeks?|months?)[^.]{0,20}\bfree\b|free rent|free month|move-?in special|\d+ ?% off", re.I)


class Blocked(Exception):
    pass


def _num(x):
    try:
        x = float(x)
        return x if math.isfinite(x) else None
    except (TypeError, ValueError):
        return None


def _median(xs):
    xs = [v for v in map(_num, xs) if v]
    return float(np.median(xs)) if xs else None


def _miles(la1, lo1, la2, lo2):
    p = math.radians
    h = math.sin(p(la2 - la1) / 2) ** 2 + math.cos(p(la1)) * math.cos(p(la2)) * math.sin(p(lo2 - lo1) / 2) ** 2
    return 3958.8 * 2 * math.asin(math.sqrt(min(1.0, h)))


# ------------------------------------------------------------------ cache + downloads
def _cached(cache_dir, key, max_days, make, ext="json"):
    os.makedirs(cache_dir, exist_ok=True)
    fn = os.path.join(cache_dir, f"rent_{hashlib.sha1(key.encode()).hexdigest()[:16]}.{ext}")
    if os.path.exists(fn) and time.time() - os.path.getmtime(fn) < max_days * 86400:
        with open(fn, encoding="utf-8") as f:
            return json.load(f)
    val = make()
    tmp = fn + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(val, f)
    os.replace(tmp, fn)
    return val


def _get(url, **kw):
    r = requests.get(url, headers=UA, timeout=60, **kw)
    if r.status_code != 200 or not r.content:       # huduser.gov answers a bot check with an empty 202
        raise Blocked(f"HTTP {r.status_code}, {len(r.content)} bytes")
    return r


# ------------------------------------------------------------------ rental listings
def _slim(p):
    d, a = p.get("description") or {}, ((p.get("location") or {}).get("address") or {})
    c = a.get("coordinate") or {}
    return {
        "id": p.get("property_id"), "url": p.get("href"), "type": d.get("type"), "name": d.get("name"),
        "price": p.get("list_price"), "pmin": p.get("list_price_min"), "pmax": p.get("list_price_max"),
        "beds": d.get("beds"), "bf": d.get("baths_full"), "bh": d.get("baths_half"), "sqft": d.get("sqft"),
        "yb": d.get("year_built"), "text": d.get("text"), "tags": p.get("tags"), "listed": p.get("list_date"),
        "updated": p.get("last_update_date"), "line": a.get("line"), "unit": a.get("unit"), "city": a.get("city"),
        "zip": a.get("postal_code"), "lat": c.get("lat"), "lon": c.get("lon"),
        "value": _median([e.get("estimate") for e in (p.get("current_estimates") or []) if e]),
        "units": [{"beds": (u.get("description") or {}).get("beds"),
                   "baths": (u.get("description") or {}).get("baths_consolidated") or (u.get("description") or {}).get("baths"),
                   "sqft": (u.get("description") or {}).get("sqft"), "price": u.get("list_price")}
                  for u in (p.get("units") or [])],
    }


def _timed(fn, seconds=60):
    """HomeHarvest sends its requests without a timeout; a hung one must not hang the job."""
    box = {}

    def run():
        try:
            box["v"] = fn()
        except Exception as e:
            box["e"] = e
    t = threading.Thread(target=run, daemon=True)
    t.start()
    t.join(seconds)
    if "e" in box:
        raise box["e"]
    if "v" not in box:
        raise TimeoutError("no answer")
    return box["v"]


def _search(lat, lon, radius, types):
    """One radius search. Coordinates are rounded to ~100 m; no address leaves the machine."""
    from homeharvest.core.scrapers import ScraperInput
    from homeharvest.core.scrapers.models import ListingType, ReturnType, SearchPropertyType
    from homeharvest.core.scrapers.realtor import RealtorScraper
    s = RealtorScraper(ScraperInput(location="-", listing_type=ListingType.FOR_RENT, radius=radius,
                                    property_type=[SearchPropertyType(t) for t in types],
                                    extra_property_data=False, return_type=ReturnType.raw))
    out, total = [], 0
    for page in range(MAX_PAGES):
        try:
            r = _timed(lambda: s.general_search({"coordinates": [round(lon, 3), round(lat, 3)], "radius": f"{radius}mi",
                                                 "offset": 200 * page}, "comps"))
        except Exception as e:
            if type(e).__name__ == "AuthenticationError":
                raise Blocked("Realtor.com 403")
            raise RuntimeError(f"{type(e).__name__}")          # message could hold a URL with coordinates
        total = r["total"] or 0
        out += [_slim(p) for p in r["properties"]]
        time.sleep(0.6)                                       # be gentle; cached searches skip this
        if len(out) >= total or not r["properties"]:
            break
    return {"total": total, "rows": out, "pulled": dt.date.today().isoformat()}


def _baths(full, half):
    f, h = _num(full), _num(half)
    return None if f is None and h is None else (f or 0) + 0.5 * (h or 0)


def _date(s):
    try:
        return dt.date.fromisoformat(str(s)[:10])
    except ValueError:
        return None


def clean(listings, today=None):
    """Raw listings -> one row per priced unit, plus a count of what was removed and why."""
    today = today or dt.date.today()
    rows, dropped, seen = [], {}, set()

    def drop(why, n=1):
        dropped[why] = dropped.get(why, 0) + n

    for L in listings:
        typ = TYPE_MAP.get(L["type"])
        if typ is None:
            drop("other_type")
            continue
        if L["lat"] is None or L["lon"] is None:
            drop("no_location")
            continue
        text = f"{L['name'] or ''}. {L['text'] or ''}"
        tags = set(L["tags"] or [])
        priced = [u for u in L["units"] if _num(u["price"])]
        community = len(L["units"]) >= 2 or (bool(L["units"]) and typ == "apt")
        why = next((k for k, rx in DROP_RE.items() if k != "furnished" and rx.search(text)), None)
        if why == "room" and community:           # buildings that mention roommates are still whole units
            why = None
        if why is None and (DROP_RE["furnished"].search(text) or ("furnished" in tags and not community)):
            if not SOFT_FURN.search(text):
                why = "furnished"
        if why is None and "senior_community" in tags:
            why = "senior"
        if why:
            drop(why)
            continue
        listed, upd = _date(L["listed"]), _date(L["updated"])
        # a community's list_date is when the building joined the site: use the last price update instead
        ref = (upd or listed) if community else (listed or upd)
        days = max(0, (today - ref).days) if ref else None
        if not community and days and days > 365:
            drop("stale")
            continue
        items = priced or ([{"beds": L["beds"], "baths": _baths(L["bf"], L["bh"]), "sqft": L["sqft"], "price": L["price"]}]
                           if _num(L["price"]) else [])
        if not items:
            drop("no_price")
            continue
        got = []
        for u in items:
            rent, beds, sqft = _num(u["price"]), _num(u["beds"]), _num(u["sqft"])
            if beds is None or beds > 8 or not 350 <= rent <= 40000:
                drop("bad_row")
                continue
            if sqft is not None and not 150 <= sqft <= 9000:
                sqft = None
            if sqft and not 0.35 <= rent / sqft <= 15:
                drop("bad_row")
                continue
            baths = _num(u["baths"]) or max(1.0, min(beds, 0.5 + beds / 2))
            k = (round(L["lat"], 3 if sqft else 4), round(L["lon"], 3 if sqft else 4), rent, beds, sqft)
            if k in seen:                                     # same home syndicated by two feeds
                drop("duplicate")
                continue
            seen.add(k)
            got.append(dict(id=str(L["id"]), url=L["url"], typ=typ, rent=rent, beds=beds, baths=min(baths, 6), sqft=sqft,
                            yb=_num(L["yb"]), zip=str(L["zip"] or "")[:5], value=_num(L.get("value")), lat=L["lat"], lon=L["lon"], days=days, community=community,
                            remodel=int(bool(REMODEL_RE.search(text))), adu=int(typ != "condo" and beds <= 2 and bool(ADU_RE.search(text))
                                                                                and not community),
                            conc=int(bool(CONCESSION_RE.search(text))),
                            address=", ".join(x for x in [L["line"], L["unit"], L["city"], L["zip"]] if x)))
        for r in got:
            r["share"] = 1 / len(got)
        rows += got
    return rows, dropped


def _pull(lat, lon, cache_dir, status, warnings, want=80):
    """Widen the circle, separately for apartments and for houses/condos, until there are enough comps."""
    rows, drops, info = [], {}, {}
    for grp, types in (("houses", HOUSE_TYPES), ("apartments", ["apartment"])):
        best = None
        for rad in RADII:
            key = f"rent2|{round(lat, 3)}|{round(lon, 3)}|{rad}|{grp}"
            try:
                raw = _cached(cache_dir, key, CACHE_DAYS, lambda: _search(lat, lon, rad, types))
            except Blocked as e:
                status["realtor_rentals"] = f"blocked: {e}"
                warnings.append("Realtor.com refused the rental search; no further requests were made to it.")
                break
            except Exception as e:
                status["realtor_rentals"] = f"error: {e}"
                break
            r, d = clean(raw["rows"])
            best = (r, d, rad, raw["total"])
            if len({x["id"] for x in r}) >= want:
                break
        if best:
            rows += best[0]
            for k, v in best[1].items():
                drops[k] = drops.get(k, 0) + v
            info[grp] = {"radius_mi": best[2], "listings_found": best[3], "listings_used": len({x["id"] for x in best[0]})}
        if status.get("realtor_rentals"):          # blocked or failed (a 429 page shows up as a JSON error): ask no more
            break
    status.setdefault("realtor_rentals", "ok" if rows else "no usable listings")
    return rows, drops, info


# ------------------------------------------------------------------ market context (no keys needed)
def _zori_file(level, cache_dir, want):
    """Rows of one ZORI file for which want(row) is true. The 1-10 MB file is streamed, only hits are cached."""
    r = _get(ZORI.format(level))
    rd = csv.reader(io.StringIO(r.content.decode("utf-8")))
    head = next(rd)
    i0 = next(i for i, h in enumerate(head) if re.match(r"\d{4}-\d\d-\d\d$", h))
    out = []
    for row in rd:
        d = dict(zip(head[:i0], row[:i0]))
        if want(d):
            d["series"] = [[h[:7], round(float(v), 0)] for h, v in zip(head[i0:], row[i0:]) if v]
            out.append(d)
    return out


def zori(subject, cache_dir):
    z, city = str(subject.get("zip") or "")[:5].zfill(5), (subject.get("city") or "").strip().lower()
    st, county = (subject.get("state") or "").strip().upper(), (subject.get("county") or "").strip().lower()
    county = re.sub(r" (county|parish|borough)$", "", county)
    tries = [("Zip", lambda d: d["RegionName"].zfill(5) == z),
             ("City", lambda d: d["RegionName"].lower() == city and d["State"] == st),
             ("County", lambda d: re.sub(r" (county|parish|borough)$", "", d["RegionName"].lower()) == county and d["State"] == st)]
    metro = None
    for level, want in tries:
        key = f"zori|{level}|{z if level == 'Zip' else city if level == 'City' else county}|{st}"
        rows = [r for r in _cached(cache_dir, key, 7, lambda: _zori_file(level, cache_dir, want)) if r["series"]]
        if rows:
            metro = metro or rows[0].get("Metro")
            s = rows[0]["series"]
            last = dt.date.fromisoformat(s[-1][0] + "-01")
            if (dt.date.today() - last).days < 150:        # Zillow drops thin regions; a dead series is no use
                return level.lower(), rows[0]["RegionName"], s
    if metro:
        name = f"{metro.split(',')[0].split('-')[0]}, {metro.split(',')[-1].strip().split('-')[0]}"
        rows = _cached(cache_dir, f"zori|Metro|{name}", 7, lambda: _zori_file("Metro", cache_dir, lambda d: d["RegionName"] == name))
        if rows and rows[0]["series"]:
            return "metro", name, rows[0]["series"]
    return None


def _arcgis(layer, **params):
    j = _get(HUD + layer + "/query", params=dict(params, returnGeometry="false", f="json")).json()
    return [f["attributes"] for f in j.get("features", [])]


def hud_rents(subject, cache_dir):
    """HUD's own ArcGIS copy of the Small Area FMRs (huduser.gov itself answers scripts with a bot check)."""
    z = re.sub(r"\D", "", str(subject.get("zip") or ""))[:5]

    def make():
        a = _arcgis("HUD_PDR_Small_Area_Fair_Market_Rents/FeatureServer/1", where=f"ID='{z}'",
                    outFields="FMR_NAME," + ",".join(f"SAFMR_{b}BR" for b in range(5)))
        if a:
            vals, area, layer = [a[0][f"SAFMR_{b}BR"] for b in range(5)], a[0]["FMR_NAME"], "HUD_PDR_Small_Area_Fair_Market_Rents/FeatureServer/1"
            basis = "zip"
        else:                                   # outside metro areas HUD publishes county FMRs only
            layer = "Fair_Market_Rents/FeatureServer/0"
            a = _arcgis(layer, geometry=f"{round(subject['lon'], 2)},{round(subject['lat'], 2)}", geometryType="esriGeometryPoint",
                        inSR=4326, spatialRel="esriSpatialRelIntersects",
                        outFields="FMR_AREANAME," + ",".join(f"FMR_{b}BDR" for b in range(5)))
            if not a:
                return None
            vals, area, basis = [a[0][f"FMR_{b}BDR"] for b in range(5)], a[0]["FMR_AREANAME"], "county/metro"
        ed = (_get(HUD + layer, params={"f": "json"}).json().get("editingInfo") or {}).get("dataLastEditDate")
        fy = None
        if ed:
            e = dt.datetime.fromtimestamp(ed / 1000, dt.timezone.utc).date()
            fy = e.year + (e.month >= 8)        # HUD publishes a fiscal year's rents in Aug-Sep before it starts
        return {"basis": basis, "area": area, "fiscal_year": fy, "by_beds": {str(b): v for b, v in enumerate(vals)}}
    return _cached(cache_dir, f"hud|{z}|{round(subject['lat'], 2)}|{round(subject['lon'], 2)}", 30, make)


def acs_rents(subject, cache_dir):
    """Census median gross rent by bedrooms for the ZCTA. api.census.gov now needs a key; the table service
    behind data.census.gov does not (undocumented, so treat a failure as normal)."""
    z = re.sub(r"\D", "", str(subject.get("zip") or ""))[:5]

    def make():
        y = dt.date.today().year
        for yr in (y - 1, y - 2, y - 3):
            try:
                j = _get(ACS, params={"id": f"ACSDT5Y{yr}.B25031", "g": f"860XX00US{z}"}).json()
                head, row = j["response"]["data"][:2]
            except (Blocked, KeyError, ValueError, TypeError):
                continue
            d = dict(zip(head, row))
            v = {k: _num(d.get(f"B25031_{i:03d}E")) for k, i in (("all", 1), ("0", 2), ("1", 3), ("2", 4), ("3", 5), ("4", 6), ("5", 7))}
            return {"vintage": f"{yr - 4}-{yr} 5-year", "top_coded_at": 3501, "median_gross_rent": {k: x for k, x in v.items() if x and x > 0}}
        return None
    return _cached(cache_dir, f"acs|{z}", 60, make)


# ------------------------------------------------------------------ model
def _typ(t):
    t = str(t or "sfr").lower()
    return "adu" if t == "adu" else t if t in ("sfr", "condo", "townhouse", "multi", "apt") else TYPE_MAP.get(t, "sfr")


def _x(r):
    t = r["typ"]
    sqft = r["sqft"] or SQFT_BY_BEDS[min(6, int(r["beds"]))]
    age = min(100, max(0, dt.date.today().year - (r.get("yb") or 1985)))
    return [math.log(sqft), r["beds"], r["beds"] == 0, r["baths"], t == "sfr", t == "townhouse", t == "condo", t == "multi",
            r.get("remodel") or 0, r.get("adu") or 0, age / 50, r.get("pv", 0.0)]


def _psf(r):
    ok = r.get("value") and r["sqft"] and r["typ"] in ("sfr", "townhouse", "condo")
    v = math.log(r["value"] / r["sqft"]) if ok else None
    return v if v is not None and math.log(40) < v < math.log(4000) else None


def _table(rows):
    """Arrays for the fit. pv = the home's estimated value per sqft against the local median (0 when unknown)."""
    vals = [v for v in map(_psf, rows) if v is not None]
    mid = float(np.median(vals)) if len(vals) >= 8 else None
    for r in rows:
        v = _psf(r)
        r["pv"] = max(-1.0, min(1.0, v - mid)) if v is not None and mid is not None else 0.0
    ids = np.array([r["id"] for r in rows])
    return dict(X=np.array([_x(r) for r in rows], float), y=np.log([r["rent"] for r in rows]), mid=mid, ids=ids,
                idx=np.unique(ids, return_inverse=True)[1], share=np.array([r["share"] for r in rows]),
                la=np.array([r["lat"] for r in rows]), lo=np.array([r["lon"] for r in rows]),
                miss=np.array([r["sqft"] is None for r in rows]), apt=np.array([r["typ"] == "apt" for r in rows]),
                days=np.array([20.0 if r["days"] is None else r["days"] for r in rows]))


def _fit(A, x, lat, lon, typ, mask, p=TUNE):
    """Predicted log asking rent for features x at a point, with the comps' scatter and effective count."""
    d = 69.09 * np.hypot(A["la"] - lat, (A["lo"] - lon) * math.cos(math.radians(lat)))
    X = A["X"] - x                                            # so the intercept is the subject itself
    same = np.ones(len(d)) if typ == "adu" else np.where(A["apt"] == (typ == "apt"), 1.0, p["other_type"])
    base = (mask * A["share"] ** 0.6 * same * np.where(A["miss"], p["no_sqft"], 1.0) * np.exp(-A["days"] / p["recency"])
            * np.exp(-0.5 * (X[:, 0] / p["size"]) ** 2 - 0.5 * (X[:, 1] / p["beds"]) ** 2))
    o = np.argsort(d)
    cs = np.cumsum(base[o])
    if len(cs) < 2 or cs[-1] <= 1e-6:
        return None
    h = max(p["hmin"], float(d[o][min(len(o) - 1, np.searchsorted(cs, min(p["near"], 0.6 * cs[-1])))]))
    W0 = base * np.exp(-0.5 * (d / h) ** 2)
    Z, W = np.column_stack([np.ones(len(X)), X]), W0.copy()
    R = np.r_[1e-6, 1 / PRIOR_SD ** 2]
    for _ in range(5):                                        # Huber weights: mispriced listings lose their say
        H = (Z * W[:, None]).T @ Z / p["noise"] ** 2 + np.diag(R)
        th = np.linalg.solve(H, (Z * W[:, None]).T @ A["y"] / p["noise"] ** 2 + R * np.r_[0, PRIOR_BETA])
        r = A["y"] - Z @ th
        ow = np.argsort(abs(r))
        cw = np.cumsum(W0[ow])
        s = max(0.06, 1.4826 * float(abs(r)[ow][np.searchsorted(cw, cw[-1] / 2)]))
        W = W0 * np.minimum(1, 1.5 * s / np.maximum(abs(r), 1e-9))
    v = W * np.exp(-0.5 * (d / (p["local_h"] * h)) ** 2)      # what the closest homes say beyond the model
    per = np.bincount(A["idx"], W)
    return dict(log=float(th[0] + (v * r).sum() / (v.sum() + p["local_k"])), scatter=s, n_eff=float(per.sum() ** 2 / (per ** 2).sum()),
                h=h, w=W, d=d, beta=th[1:], adj=A["y"] - X @ th[1:])


def _prior(beds, sqft, hud, z, acs):
    """Log rent implied by HUD (by bedroom), ZORI (scaled by HUD's bedroom ratios) and, failing both, Census."""
    b = int(min(beds, 4))
    extra = 1.15 ** max(0, beds - 4)                          # HUD's own rule above 4 bedrooms
    size = PRIOR_BETA[0] * math.log((sqft or SQFT_BY_BEDS[min(6, int(beds))]) / SQFT_BY_BEDS[min(6, int(beds))])
    L = {}
    if hud:
        by = hud["by_beds"]
        L["hud"] = math.log(by[str(b)] * extra) + size - 0.06         # measured: asks ran ~6% under SAFMR + size
    if z:
        ratio = hud["by_beds"][str(b)] / hud["by_beds"]["2"] if hud else {0: .75, 1: .83, 2: 1, 3: 1.3, 4: 1.55}[b]
        L["zori"] = math.log(z[2][-1][1] * ratio * extra) + size
    if not L and acs and acs["median_gross_rent"].get("all"):
        L["census"] = math.log(acs["median_gross_rent"].get(str(b), acs["median_gross_rent"]["all"]) * extra) + size
    return (sum(L.values()) / len(L) if L else None), L


def _estimate(x, lat, lon, typ, A, mask, prior):
    """Asking-rent estimate: (log rent, half width, fit, weight on comps)."""
    f = _fit(A, x, lat, lon, typ, mask) if A is not None else None
    if f is None:
        return (prior, RANGE_PRIOR_ONLY, None, 0.0) if prior is not None else (None, None, None, 0.0)
    lam = BLEND_MAX * f["n_eff"] / (f["n_eff"] + BLEND_K) if prior is not None else 1.0
    hw = RANGE[0] + RANGE[1] * f["scatter"] + RANGE[2] / math.sqrt(f["n_eff"] + 1)
    return lam * f["log"] + (1 - lam) * (prior if prior is not None else 0), hw, f, lam


def _round(v):
    return int(round(v / 25.0) * 25) if v >= 1000 else int(round(v / 10.0) * 10)


def estimate_rent(subject, units, cache_dir):
    """See the module docstring. Optional extras: subject["value_estimate"] (whole-property market value; sharpens
    houses and condos), unit["kind"] or ["adu_kind"] (only "junior"/"jadu" changes the rent), unit["permitted"] (False lowers it),
    unit["size_guessed"] (widens the range)."""
    status, warnings = {}, []
    lat, lon = _num(subject.get("lat")), _num(subject.get("lon"))

    def source(name, fn):
        try:
            v = fn()
            status[name] = "ok" if v else "no data for this area"
            return v
        except Blocked as e:
            status[name] = f"blocked: {e}"
        except Exception as e:
            status[name] = f"error: {type(e).__name__}"       # never the message: it can hold the query URL
        return None

    z = source("zillow_zori", lambda: zori(subject, cache_dir))
    if lat is None or lon is None:
        warnings.append("No coordinates, so no comps: this is a ZIP-level estimate.")
        rows, drops, info = [], {}, {}
        status["realtor_rentals"] = "skipped: no coordinates"
        hud = None
    else:
        hud = source("hud_safmr", lambda: hud_rents(subject, cache_dir))
        rows, drops, info = _pull(lat, lon, cache_dir, status, warnings)
    acs = source("census_acs", lambda: acs_rents(subject, cache_dir))
    status["redfin_rentals"] = "not used: answers scripts with a robot check (HTTP 429, tested 2026-12-22)"

    if lat is not None:                                       # the subject's own rental listing is not a comp
        # (in a condo building other units share the point and are the best comps there are, so they stay)
        attached = any(_typ(u.get("type")) == "condo" for u in units)
        own = [] if attached else [r for r in rows if _miles(lat, lon, r["lat"], r["lon"]) < 0.012]
        if own:
            warnings.append(f"{len({r['id'] for r in own})} live rental listing(s) at the property itself were left out of the comps.")
        self_ids = {r["id"] for r in own}
        rows = [r for r in rows if r["id"] not in self_ids]
    A = _table(rows) if len(rows) >= 3 else None
    total_sqft = sum(_num(u.get("sqft")) or 0 for u in units)
    out = []
    for u in units:
        typ, beds = _typ(u.get("type")), _num(u.get("beds"))
        sqft = _num(u.get("sqft"))
        res = {"name": u.get("name"), "type": u.get("type"), "stated_rent": _num(u.get("stated_rent"))}
        notes = []
        if beds is None:
            beds = 1 if (sqft or 600) < 750 else 2 if (sqft or 0) < 1150 else 3 if (sqft or 0) < 1900 else 4
            notes.append(f"Bedrooms unknown; assumed {int(beds)}.")
        if not sqft:
            like = [r["sqft"] for r in rows if r["sqft"] and r["beds"] == beds and (r["typ"] == "apt") == (typ in ("adu", "apt"))]
            sqft = float(np.median(like)) if len(like) >= 5 else SQFT_BY_BEDS[min(6, int(beds))]
            if typ == "adu":
                sqft = min(sqft, 1000.0)
            notes.append(f"Size unknown; assumed {int(sqft)} sq ft.")
        guessed = bool(notes) or bool(u.get("size_guessed"))
        me = {"typ": "apt" if typ == "adu" else typ, "sqft": sqft, "beds": beds, "adu": int(typ == "adu"),
              "baths": _num(u.get("baths")) or max(1.0, min(beds, 0.5 + beds / 2)), "yb": _num(u.get("year_built")),
              "remodel": int(bool(u.get("remodel")))}
        val = _num(subject.get("value_estimate"))
        if val and A is not None and A["mid"] is not None and typ in ("sfr", "townhouse", "condo") and total_sqft:
            me["pv"] = max(-1.0, min(1.0, math.log(val / total_sqft) - A["mid"]))
        prior, parts = _prior(beds, sqft, hud, z, acs)
        lg, hw, f, lam = _estimate(np.array(_x(me), float), lat, lon, typ, A, np.ones(len(rows)), prior)
        if lg is None:
            res.update(rent=None, low=None, high=None, method="none", n_comps=0, comps=[], weights={}, confidence="none", notes=notes)
            out.append(res)
            continue
        ask, mult = math.exp(lg), ASK_TO_SIGNED[typ]
        adj = {"asking_to_signed": mult}
        if typ == "adu":
            k = ADU_KIND.get(str(u.get("adu_kind") or u.get("kind") or "").lower(), 1.0) * (ADU_UNPERMITTED if u.get("permitted") is False else 1.0)
            adj["adu_kind"] = round(k, 3)
            mult *= k
            hw += 0.03
            notes.append("ADU priced as its own small home against nearby studios to 2-bedrooms.")
        hw += 0.04 if guessed else 0
        rent, stated, w_st = ask * mult, res["stated_rent"], 0.0
        if stated and stated > 200:
            gap = stated / rent - 1
            res["stated_vs_market"] = round(gap, 3)
            if abs(gap) <= 0.5:                               # a lease in place is weak evidence: often old, or a friend's
                w_st = 0.05 + 0.10 * (1 - lam)
                rent = math.exp((1 - w_st) * math.log(rent) + w_st * math.log(stated))
            if abs(gap) > 0.15:
                notes.append(f"Stated rent is {abs(gap):.0%} {'above' if gap > 0 else 'below'} the market estimate.")
        comps, n_used = [], 0
        if f:
            best = {}
            for i in np.argsort(-f["w"]):
                if f["w"][i] <= 0:
                    break
                best.setdefault(rows[i]["id"], i)
            top = f["w"].max()
            n_used = int(sum(f["w"][i] > 0.05 * top for i in best.values()))
            for i in list(best.values())[:12]:
                r = rows[i]
                comps.append({"dist_mi": round(float(f["d"][i]), 2), "rent": int(r["rent"]), "sqft": int(r["sqft"]) if r["sqft"] else None,
                              "beds": r["beds"], "baths": r["baths"], "type": "adu" if r["adu"] else r["typ"], "days_old": r["days"],
                              "adjusted_rent": _round(math.exp(f["adj"][i])), "weight": round(float(f["w"][i] / top), 2),
                              "concession": bool(r["conc"]), "address": r["address"], "url": r["url"]})
            near = [r["sqft"] for r, w in zip(rows, f["w"]) if r["sqft"] and w > 0.05 * top]
            if near and not 0.75 * min(near) <= sqft <= 1.25 * max(near):
                hw += 0.06
                notes.append("Size is outside the range of the comps, so this is an extrapolation.")
        conf = ("high" if f and f["n_eff"] >= 20 and f["scatter"] <= 0.16 and f["h"] <= 2 and not guessed else
                "medium" if f and f["n_eff"] >= 8 and f["scatter"] <= 0.24 and f["h"] <= 6 else "low")
        res.update(rent=_round(rent), low=_round(rent * math.exp(-hw)), high=_round(rent * math.exp(hw)),
                   asking_rent=_round(ask), method="comps+prior" if f and lam < 1 else "comps" if f else "zip_prior_only",
                   n_comps=n_used, comps=comps, confidence=conf, notes=notes,
                   weights={"comps": round(lam * (1 - w_st), 3), "prior": round((1 - lam) * (1 - w_st), 3), "stated_rent": round(w_st, 3),
                            "comps_say": _round(math.exp(f["log"])) if f else None,
                            "prior_says": {k: _round(math.exp(v)) for k, v in parts.items()}, "adjustments": adj,
                            "effective_listings": round(f["n_eff"], 1) if f else 0, "comp_scatter": round(f["scatter"], 3) if f else None,
                            "comp_radius_mi": round(f["h"], 2) if f else None,
                            "explain": "Comps and the HUD/ZORI prior are averaged in log rent; the comps' weight grows with the "
                                       "number of effective listings, on a curve set by the backtest."})
        out.append(res)

    market = {"zori_latest": None, "zori_yoy": None, "zori_series": [], "zori_region": None,
              "hud_safmr": {k: v for k, v in (hud or {}).get("by_beds", {}).items()},
              "hud_basis": f"{hud['basis']}, FY{hud['fiscal_year']}" if hud else None, "hud_area": hud["area"] if hud else None,
              "acs_median_rent": acs["median_gross_rent"] if acs else None, "acs_vintage": acs["vintage"] if acs else None,
              "search": info, "removed_listings": drops}
    if z:
        s = z[2]
        market.update(zori_latest=s[-1][1], zori_month=s[-1][0], zori_series=s[-60:], zori_region=f"{z[0]}: {z[1]}",
                      zori_yoy=round(s[-1][1] / s[-13][1] - 1, 4) if len(s) >= 13 else None)
    if rows:
        by = {r["id"]: r["conc"] for r in rows}
        market["concession_share_in_text"] = round(sum(by.values()) / len(by), 3)
    if dt.date.today().month in (11, 12, 1, 2):
        warnings.append("Priced on winter listings; asking rents usually run a little higher from May to August.")
    if rows and status.get("realtor_rentals") != "ok":
        warnings.append("The rental search stopped early, so some kinds of comps may be missing.")
    if not rows:
        warnings.append("No live rental comps were available: rents are ZIP-level estimates with wide ranges.")
    return {"units": out, "total_rent": sum(r["rent"] or 0 for r in out), "market": market, "sources": status, "warnings": warnings}


# ------------------------------------------------------------------ backtest
PLACES = {"Menlo Park CA": (37.453, -122.18), "San Jose CA": (37.32, -121.89), "Sacramento CA": (38.565, -121.46),
          "Austin TX": (30.31, -97.735), "Cleveland OH": (41.48, -81.77)}
HOLDOUT = {"Denver CO": (39.735, -104.965), "Philadelphia PA": (39.945, -75.17), "San Antonio TX": (29.47, -98.52),
           "Oakland CA": (37.815, -122.25)}          # never used for the coefficients, the tuning or the range


def backtest(cache_dir, places, per_group=60, seed=1):
    """Leave one listing out (with everything else at its address) and predict its asking rent. City names only."""
    import random
    tot = {}
    for city, (la, lo) in places.items():
        st = {}
        rows, _, _ = _pull(la, lo, cache_dir, st, [], want=150)
        if len(rows) < 30:
            print(f"{city:18s} {st}")
            continue
        A, rng, by = _table(rows), random.Random(seed), {}
        for i, r in enumerate(rows):
            by.setdefault(r["id"], []).append(i)
        groups = {"house": [], "small": []}
        for ix in by.values():
            i = rng.choice(ix)
            r = rows[i]
            if r["sqft"] is None:
                continue
            if r["typ"] != "apt":
                groups["house"].append(i)
            if r["beds"] <= 2 and r["sqft"] <= 1000:
                groups["small"].append(i)
        zc = {}
        for g, ix in groups.items():
            rng.shuffle(ix)
            for i in ix[:per_group]:
                r = rows[i]
                if r["zip"] not in zc:
                    try:
                        hud = hud_rents({"zip": r["zip"], "lat": la, "lon": lo}, cache_dir)
                    except Exception:
                        hud = None
                    zc[r["zip"]] = hud
                hud = zc[r["zip"]]
                z = _ZIPS.get(r["zip"])
                prior, _ = _prior(r["beds"], r["sqft"], hud, ("zip", r["zip"], z) if z else None, None)
                other = (A["ids"] != r["id"]) & ((abs(A["la"] - r["lat"]) > 3e-4) | (abs(A["lo"] - r["lon"]) > 3e-4))
                lg, hw, f, lam = _estimate(A["X"][i], r["lat"], r["lon"], r["typ"], A, other.astype(float), prior)
                if lg is None:
                    continue
                near = [q["rent"] for q in sorted((q for q, k in zip(rows, other) if k and abs(q["beds"] - r["beds"]) < 0.5),
                                                  key=lambda q: _miles(q["lat"], q["lon"], r["lat"], r["lon"]))[:10]]
                e = lg - math.log(r["rent"])
                naive = math.log(np.median(near)) - math.log(r["rent"]) if near else np.nan
                tot.setdefault((city, g), []).append((e, abs(e) <= hw, hw, naive))
    for key in list(tot):
        tot.setdefault(("ALL", key[1]), []).extend(tot[key])
    print(f"{'place':18s}{'group':7s}{'n':>4s}{'MdAPE':>8s}{'bias':>7s}{'<=20%':>7s}{'cover80':>9s}{'half-width':>11s}{'10-nearest same-bed median MdAPE':>34s}")
    for (city, g), v in tot.items():
        a = np.array(v, float)
        ape = abs(np.exp(a[:, 0]) - 1)
        print(f"{city:18s}{g:7s}{len(a):4d}{np.median(ape):8.1%}{np.median(a[:, 0]):+7.1%}{np.mean(ape <= .2):7.0%}{np.mean(a[:, 1]):9.0%}"
              f"{np.median(a[:, 2]):11.1%}{np.nanmedian(abs(np.exp(a[:, 3]) - 1)):34.1%}")
    return tot


_ZIPS = {}
if __name__ == "__main__" and "--backtest" in sys.argv:
    cdir = sys.argv[sys.argv.index("--backtest") + 1]
    for row in _cached(cdir, "zori|allzips", 7, lambda: [{"z": r["RegionName"].zfill(5), "s": r["series"][-1:]}
                                                         for r in _zori_file("Zip", cdir, lambda d: True) if r["series"]]):
        _ZIPS[row["z"]] = row["s"]
    print("In-sample places")
    backtest(cdir, PLACES)
    print("Held-out places")
    backtest(cdir, HOLDOUT)
