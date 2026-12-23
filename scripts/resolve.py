#!/usr/bin/env python3
"""Turn a pasted US address or listing link into one normalized subject home, and detect ADUs.

    from resolve import resolve, detect_adu, ResolveError
    home = resolve("https://www.zillow.com/homedetails/...")      # or a typed address, a Redfin link, share text

Privacy: this runs in a PUBLIC repo's Actions log. Nothing here prints an address or coordinate. str(ResolveError)
is only an error code; the readable text, which can contain the address, is in .user_message and .to_dict().

Access: realtor.com through HomeHarvest (primary), US Census geocoder (fallback, to find coordinates). Zillow, Redfin
and other listing pages are never fetched: their address is read from the link itself. The first refusal from a host
stops that host for the run. There are no proxies, captcha handling or retries around a block.

CLI:  resolve.py --selftest | resolve.py --out home.json "<address or link>"   (prints a status line only)
      resolve.py --show "<address or link>"    (local only; refused when GITHUB_ACTIONS is set)
"""
import json
import math
import os
import re
import sys
import threading
import time
from datetime import datetime, timezone
from urllib.parse import unquote, urljoin, urlsplit

TIMEOUT = 45
PAUSE = 0.6                       # between two requests to the same host
MAX_PHOTOS = 40


class ResolveError(Exception):
    """str(e) is a bare code that is safe for public logs. The message for the user is e.user_message."""

    def __init__(self, code, user_message, **extra):
        super().__init__(code)
        self.code, self.user_message, self.extra = code, user_message, extra

    def to_dict(self):
        return {"error": self.code, "message": self.user_message, **self.extra}


# =====================================================================================================
# 1. addresses
# =====================================================================================================
STATES = {
    "alabama": "AL", "alaska": "AK", "arizona": "AZ", "arkansas": "AR", "california": "CA", "colorado": "CO",
    "connecticut": "CT", "delaware": "DE", "district of columbia": "DC", "florida": "FL", "georgia": "GA",
    "hawaii": "HI", "idaho": "ID", "illinois": "IL", "indiana": "IN", "iowa": "IA", "kansas": "KS", "kentucky": "KY",
    "louisiana": "LA", "maine": "ME", "maryland": "MD", "massachusetts": "MA", "michigan": "MI", "minnesota": "MN",
    "mississippi": "MS", "missouri": "MO", "montana": "MT", "nebraska": "NE", "nevada": "NV", "new hampshire": "NH",
    "new jersey": "NJ", "new mexico": "NM", "new york": "NY", "north carolina": "NC", "north dakota": "ND",
    "ohio": "OH", "oklahoma": "OK", "oregon": "OR", "pennsylvania": "PA", "rhode island": "RI",
    "south carolina": "SC", "south dakota": "SD", "tennessee": "TN", "texas": "TX", "utah": "UT", "vermont": "VT",
    "virginia": "VA", "washington": "WA", "west virginia": "WV", "wisconsin": "WI", "wyoming": "WY"}
CODES = set(STATES.values())
STATE_RX = "|".join(sorted(list(STATES) + [c.lower() for c in CODES], key=len, reverse=True))

DIRS = {"n": "n", "north": "n", "s": "s", "south": "s", "e": "e", "east": "e", "w": "w", "west": "w",
        "ne": "ne", "northeast": "ne", "nw": "nw", "northwest": "nw", "se": "se", "southeast": "se",
        "sw": "sw", "southwest": "sw"}
_SUF = {
    "st": "street str strt", "ave": "avenue av aven avn", "rd": "road", "dr": "drive drv", "ln": "lane",
    "blvd": "boulevard boul blv", "ct": "court crt", "pl": "place", "way": "wy", "ter": "terrace terr",
    "cir": "circle circ crcl", "hwy": "highway hiway", "pkwy": "parkway pky pkway", "trl": "trail", "loop": "lp",
    "sq": "square", "aly": "alley ally", "plz": "plaza", "cv": "cove", "pt": "point", "expy": "expressway",
    "path": "", "row": "", "walk": "", "pass": "", "run": "", "bnd": "bend", "xing": "crossing", "tpke": "turnpike",
    "cres": "crescent", "mews": "", "rte": "route"}
_WEAK = {"hl": "hill", "hls": "hills", "vw": "view", "park": "", "lk": "lake", "crk": "creek", "rdg": "ridge",
         "gln": "glen", "grv": "grove", "hts": "heights", "vis": "vista", "vly": "valley", "is": "island isle",
         "mdw": "meadow", "mdws": "meadows", "spg": "spring", "spgs": "springs", "gdns": "gardens", "bch": "beach",
         "lndg": "landing", "mnr": "manor", "vlg": "village", "est": "estate", "holw": "hollow", "commons": "common",
         "ctr": "center centre", "frst": "forest", "knl": "knoll", "sta": "station", "brg": "bridge", "ests": "estates"}
STRONG = {w: k for k, v in _SUF.items() for w in [k] + v.split()}
WEAK = {w: k for k, v in _WEAK.items() for w in [k] + v.split()}
SUFFIX = {**WEAK, **STRONG}
ORD = {"first": "1st", "second": "2nd", "third": "3rd", "fourth": "4th", "fifth": "5th", "sixth": "6th",
       "seventh": "7th", "eighth": "8th", "ninth": "9th", "tenth": "10th", "eleventh": "11th", "twelfth": "12th"}
NAME_EQ = {"saint": "st", "mount": "mt", "fort": "ft", "doctor": "dr", "junior": "jr", "avenida": "ave"}
UNIT_WORD = r"(?:apartment|apt|unit|suite|ste|number|no|space|spc|lot|penthouse|ph|floor|fl|rm|room|trlr)"
UNIT_RX = re.compile(r"(?:\b" + UNIT_WORD + r"\b\.?[\s\-]*#?\s*|#\s*)([a-z0-9][a-z0-9\-]*)\b", re.I)
BARE_UNIT = re.compile(r"^(?:\d+[a-z]?|[a-z]\d*|\d+-\d+)$", re.I)
NUM_RX = r"\d+[a-z]?(?:\s*[-–]\s*\d+[a-z]?)?(?:\s+1/2)?"


def _tok(s):
    s = re.sub(r"[’'`]", "", str(s or "").lower())
    return [t for t in re.split(r"[^a-z0-9/]+", s) if t]


def _street_canon(s):
    """'1200 East Twelfth Street' -> {num, pre, name[], suf, post}, all in one spelling."""
    m = re.match(r"\s*(" + NUM_RX + r")\s+(.*)$", re.sub(r"[’'`,.]", "", str(s).lower()))
    if not m:
        return None
    num, rest = re.sub(r"\s*[-–]\s*", "-", m.group(1)).strip(), _tok(m.group(2))
    if not rest:
        return None
    pre = post = suf = ""
    if len(rest) > 1 and rest[-1] in DIRS and (len(rest) > 2 or rest[0] not in DIRS):
        post, rest = DIRS[rest[-1]], rest[:-1]
    if len(rest) > 1 and rest[0] in DIRS and not (len(rest) == 2 and rest[1] in STRONG):   # in "North St" it is the name
        pre, rest = DIRS[rest[0]], rest[1:]
    if len(rest) > 1 and rest[-1] in SUFFIX:
        suf, rest = SUFFIX[rest[-1]], rest[:-1]
    name = [ORD.get(x, NAME_EQ.get(x, SUFFIX.get(x, x))) for x in rest]
    return {"num": num, "pre": pre, "name": name, "suf": suf, "post": post}


def _abbr(line):
    """'1200 Southeast Oak Street' -> '1200 SE Oak St', the spelling the search index knows."""
    w = line.replace(".", "").split()
    for i in (1, len(w) - 1):
        if 0 < i < len(w) and w[i].lower() in DIRS and len(w) > 3:
            w[i] = DIRS[w[i].lower()].upper()
    for i in range(len(w) - 1, 1, -1):
        if w[i].lower() in STRONG:
            w[i] = STRONG[w[i].lower()].capitalize()
            break
    return " ".join(w)


def unit_canon(u):
    if u is None or str(u).strip() == "" or str(u).lower() == "nan":
        return ""
    s = str(u).lower().strip()
    ph = bool(re.match(r"(?:penthouse|ph)(?![a-z])", s))
    s = re.sub(r"^" + UNIT_WORD + r"\b\.?", "", s)
    s = re.sub(r"[^a-z0-9\-]", "", s).strip("-")
    if ph and s.startswith("ph"):
        s = s[2:].strip("-")
    s = re.sub(r"^0+(?=\d)", "", s)
    return ("ph" if ph else "") + s


def _nums(n):
    """House number -> (low, high, letter or fraction)."""
    m = re.match(r"^(\d+)([a-z]?)(?:-(\d+)([a-z]?))?(1/2)?$", n.lower().replace(" ", ""))
    if not m:
        return None
    lo, hi = int(m.group(1)), int(m.group(3) or m.group(1))
    if m.group(3) and len(m.group(3)) < len(m.group(1)):              # 1234-36 means 1234-1236
        hi = int(m.group(1)[:-len(m.group(3))] + m.group(3))
    return lo, hi, (m.group(2) or "") + (m.group(5) or "")


def _split_unit(s):
    """Take the unit out of a street line -> (street, unit)."""
    ms = [m for m in UNIT_RX.finditer(s) if m.start() > 0 and m.group(1).lower() not in STRONG]
    if ms:
        m = ms[-1]
        u = m.group(1)
        if re.match(r"(?:penthouse|ph)\b", m.group(0), re.I):
            u = "PH" + u
        return s[:ms[0].start()].strip(" ,-"), u.upper()
    m = re.search(r"\s(?:penthouse|ph)-?(\d*[a-z]?)\s*$", s, re.I)
    if m:
        return s[:m.start()].strip(" ,-"), "PH" + m.group(1).upper()
    return s, None


def _street_end(t):
    """Index just past the street in unpunctuated text such as '2079 church st oakland'. None if unknown."""
    i = 1 + (len(t) > 1 and t[1] == "1/2")
    if i + 1 < len(t) and t[i] in DIRS and t[i + 1] not in STRONG:
        i += 1
    if i + 1 < len(t) and STRONG.get(t[i]) in ("hwy", "rte"):
        j = i + 2
        return j + (j < len(t) and t[j] in DIRS)
    for tab in (STRONG, SUFFIX):
        for j in range(i + 1, len(t)):
            if t[j] in tab:
                while tab is STRONG and j + 1 < len(t) and t[j + 1] in STRONG:
                    j += 1
                j += 1
                if j < len(t) and STRONG.get(t[j - 1]) in ("hwy", "rte") and t[j].isdigit():
                    j += 1                                            # "highway 71": the number is the name
                if j < len(t) and t[j] in DIRS and (len(t[j]) <= 2 or j + 1 == len(t)):
                    j += 1
                return j
    return None


def parse_address(text, slug=False):
    """Parse one US address. slug=True: words are joined by hyphens.
    Returns {line, unit, city, state, zip, loose}; loose means the street/city boundary is a guess."""
    s = unquote(str(text or ""))
    if slug:
        s = re.sub(r"[+_\-]", " ", s)
    s = re.sub(r"\s+", " ", s.replace("\n", ", ").replace("|", ",")).strip(" ,.")
    s = re.sub(r",?\s*(?:usa|u\.s\.a\.?|united states(?: of america)?)$", "", s, flags=re.I).strip(" ,")
    # the address starts at a number followed by something street-like, not "3 bed" or "1,200 sqft"
    for m in re.finditer(r"(?<![\w$,.#/])" + NUM_RX + r"\s+(?=[a-z0-9])", s, re.I):
        nxt = s[m.end():].split(" ")[0].lower().strip(",.")
        if not re.match(r"^(?:beds?|bd|br|baths?|ba|sq|sqft|sf|days?|acres?|bedrooms?|bathrooms?|units?|homes?|photos?|"
                        r"minutes?|mi|miles?|car)$", nxt):
            s = s[m.start():]
            break
    else:
        return None
    state = zc = None
    m = re.search(r"[\s,](" + STATE_RX + r")\.?[\s,]+(\d{5})(?:-\d{4}|\s\d{4})?(?!\d)", s, re.I)
    if m:
        state, zc = m.group(1), m.group(2)
    else:
        for x in re.finditer(r"[\s,](" + STATE_RX + r")\.?\s*(?=$|,)", s, re.I):
            # "..., Ct" / "La" are also street words: a bare code must be written in capitals or end the text
            if len(x.group(1)) > 2 or x.group(1).isupper() or x.end() >= len(s):
                m = x
        if m:
            state = m.group(1)
    if m:
        state = STATES.get(state.lower(), state.upper())
        s = s[:m.start()].strip(" ,")
    else:
        m = re.search(r"[\s,](\d{5})(?:-\d{4})?\s*(?=$|,)", s)
        if m:
            zc, s = m.group(1), s[:m.start()].strip(" ,")
    parts = [p.strip() for p in s.split(",") if p.strip()]
    if not parts:
        return None
    unit = city = None
    loose = False
    if len(parts) > 1:
        line, unit = _split_unit(parts[0])
        rest = parts[1:]
        if re.match(r"^\s*(?:#|" + UNIT_WORD + r"\b)", rest[0], re.I):
            u2 = _split_unit("x " + rest[0])[1]
            tail = UNIT_RX.sub("", rest[0], count=1).strip()
            unit, rest = u2 or unit, ([tail] if tail else []) + rest[1:]
        city = rest[-1] if rest else None
        w = line.split()
        t = [re.sub(r"[’'`.]", "", x).lower() for x in w]
        e = _street_end(t)
        if not unit and e and e == len(t) - 1 and BARE_UNIT.match(t[-1]) and t[-1] not in DIRS:
            unit, line = t[-1].upper(), " ".join(w[:-1])
    else:
        ms = [m for m in UNIT_RX.finditer(s) if m.start() > 0 and m.group(1).lower() not in STRONG]
        if ms:
            unit, line, city = ms[-1].group(1).upper(), s[:ms[0].start()].strip(), s[ms[-1].end():].strip(" ,-") or None
            if re.match(r"(?:penthouse|ph)\b", ms[-1].group(0), re.I):
                unit = "PH" + unit
        else:
            w = s.replace(".", "").split()
            t = [re.sub(r"[’'`]", "", x).lower() for x in w]
            e = _street_end(t)
            loose = True
            if e is None:
                line = s
            else:
                line, tail = " ".join(w[:e]), w[e:]
                if len(tail) > 1 and BARE_UNIT.match(tail[0]):
                    unit, tail = tail[0].upper(), tail[1:]
                city = " ".join(tail) or None
    line = re.sub(r"\s+", " ", line).strip(" ,-")
    if not _street_canon(line):
        return None
    return {"line": line, "unit": unit, "city": city, "state": state, "zip": zc, "loose": loose}


def match_address(want, cand, geo=False):
    """Is the record address `cand` the one asked for? Returns (verdict, notes).
    verdict: 'yes' | 'unit' (right building, other or missing unit) | 'no'.
    geo=True: the candidate also lies at the geocoded point of the asked-for address."""
    notes = []
    a, b = _street_canon(want["line"]), _street_canon(cand["line_nounit"])
    if not a or not b:
        return "no", ["unparsable"]
    if a["num"] != b["num"]:
        na, nb = _nums(a["num"]), _nums(b["num"])
        if not na or not nb or na[2] != nb[2]:
            return "no", ["number"]
        if (na[0] == na[1] and nb[0] == nb[1]) or na[0] > nb[1] or nb[0] > na[1] \
                or max(na[1] - na[0], nb[1] - nb[0]) > 60 or (na[0] - nb[0]) % 2:
            return "no", ["number"]
        notes.append("The record lists this building under a range of house numbers.")
    if a["name"] == b["name"]:
        if a["suf"] and b["suf"] and a["suf"] != b["suf"]:
            return "no", ["suffix"]
        if a["suf"] != b["suf"]:
            notes.append("Matched without a street type (St, Ave, ...): check that this is the right street.")
        da, db = {a["pre"], a["post"]} - {""}, {b["pre"], b["post"]} - {""}
        if da and db and da != db and not (da < db or db < da):
            return "no", ["direction"]
        if da != db:
            notes.append("dir")                                       # settled by the caller: fine only if unique
    elif want.get("loose") and want.get("city"):
        # the street/city split was a guess: compare street + city as one string
        def flat(line, city):
            c = _street_canon(line)
            return [x for x in [c["pre"]] + c["name"] + [c["suf"], c["post"]] +
                    [SUFFIX.get(x, NAME_EQ.get(x, DIRS.get(x, x))) for x in _tok(city)] if x]
        if flat(want["line"], want["city"]) != flat(cand["line_nounit"], cand["city"]):
            return "no", ["street"]
        want = {**want, "city": cand["city"]}
    elif want.get("loose"):                                          # no street type at all: '1234 Broadway Oakland CA'
        x = [SUFFIX.get(q, NAME_EQ.get(q, DIRS.get(q, ORD.get(q, q)))) for q in _tok(want["line"])[1:]]
        y = [q for q in [b["pre"]] + b["name"] + [b["suf"], b["post"]] if q]
        z = [SUFFIX.get(q, NAME_EQ.get(q, DIRS.get(q, q))) for q in _tok(cand["city"])]
        if x != y + z:
            return "no", ["street"]
        want = {**want, "city": cand["city"]}
    else:
        return "no", ["street"]
    if want.get("state") and cand["state"] and want["state"] != cand["state"]:
        return "no", ["state"]

    def cty(c):
        return [NAME_EQ.get(x, SUFFIX.get(x, DIRS.get(x, x))) for x in _tok(c)]
    city_ok = not want.get("city") or cty(want["city"]) == cty(cand["city"])
    zip_ok = not want.get("zip") or not cand["zip"] or want["zip"] == cand["zip"]
    if not zip_ok:
        if not (city_ok and want.get("city") and want["zip"][:3] == cand["zip"][:3]):
            return "no", ["zip"]
        notes.append("The ZIP code you gave differs from the one on record for this address.")
    if not city_ok:
        if not ((want.get("zip") and zip_ok) or geo):
            return "no", ["city"]
        notes.append("The city name on record differs from the one you gave (same ZIP or same location).")
    ua, ub = unit_canon(want.get("unit")), unit_canon(cand["unit"])
    if ua != ub and not (ua and ub and (ub.endswith("-" + ua) or ua.endswith("-" + ub))):
        return "unit", notes
    return "yes", notes


# =====================================================================================================
# 2. links
# =====================================================================================================
SHORT_HOSTS = {"redf.in", "www.redf.in", "zillow.app", "www.zillow.app", "click.zillow.com", "rltor.cm", "www.rltor.cm"}
SITES = ("zillow", "redfin", "realtor", "trulia", "homes", "compass", "movoto")
URL_RX = re.compile(r"(?:https?://|www\.)[^\s<>\"']+|\b(?:[a-z0-9-]+\.)*(?:zillow|redfin|realtor|trulia|homes|compass|movoto|redf)"
                    r"\.(?:com|in|app)/[^\s<>\"']+", re.I)


def _host(u):
    return (urlsplit(u).hostname or "").lower()


def _expand_short(url):
    """Follow a share link by reading Location headers only; the listing page itself is never loaded."""
    import requests
    for _ in range(5):
        if _host(url) not in SHORT_HOSTS or urlsplit(url).scheme not in ("http", "https"):
            return url
        try:
            r = requests.get(url, allow_redirects=False, timeout=20, stream=True)
            loc = r.headers.get("Location")
            r.close()
        except requests.RequestException:
            loc = None
        if not loc:
            raise ResolveError("short_link_failed", "That share link did not lead to a listing. Paste the full listing "
                                                    "link or type the street address.")
        url = urljoin(url, loc)
    return url


def parse_url(url):
    """Read the address out of a listing link's own text -> (kind, want, realtor_property_id, clean_url)."""
    url = (url if re.match(r"https?://", url, re.I) else "https://" + url).rstrip(").,;!?]")
    if _host(url) in SHORT_HOSTS:
        url = _expand_short(url)
    host, path = _host(url), unquote(urlsplit(url).path)
    segs = [x for x in path.split("/") if x]
    site = next((s for s in SITES if re.search(r"(?:^|\.)" + s + r"\.com$", host)), "other")
    kind = site + "_url"
    want = pid = None
    if site == "redfin":                                             # /CA/Oakland/123-Main-St-94601[/unit-4]/home/123
        m = re.match(r"^/([A-Za-z]{2})/([^/]+)/([^/]+?)(?:/([^/]+))?/home/\d+", path)
        if m and m.group(1).upper() in CODES:
            z = re.search(r"-(\d{5})$", m.group(3))
            street = (m.group(3)[:z.start()] if z else m.group(3)).replace("-", " ")
            want = parse_address(f"{street}, {m.group(2).replace('-', ' ')}, {m.group(1).upper()} {z.group(1) if z else ''}".strip())
            if want and m.group(4):
                want["unit"] = re.sub(r"^(?:unit|apt|ste|suite|no|lot|spc)-", "", m.group(4), flags=re.I).upper()
    elif site == "realtor":                                          # 123-Main-St-Apt-4_Oakland_CA_94601_M12345-67890
        for x in segs:
            m = re.match(r"^(.+?)_([^_]+)_([A-Za-z]{2})_(\d{5})(?:_M(\d{5})-(\d{5}))?", x)
            if m:
                want = parse_address(f"{m.group(1).replace('-', ' ')}, {m.group(2).replace('-', ' ')}, {m.group(3).upper()} {m.group(4)}")
                pid = (m.group(5) + m.group(6)) if m.group(5) else None
                break
    if want is None:                                                 # any site with 123-main-st-oakland-ca-94601 in the path
        for x in sorted(segs, key=lambda q: -len(q)):
            if not re.match(r"^\d+[a-z]?(?:-\d+)?-(?=.*[a-z])", x, re.I) or re.search(r"_(?:zpid|rb)$", x):
                continue
            w = parse_address(re.sub(r"[-_][a-z]*\d{6,}$", "", x, flags=re.I), slug=True)
            if w and not (w["state"] or w["zip"]):                   # state and city sit in other path parts
                cs = next((m for m in (re.match(r"^([a-z\-]+)-([a-z]{2})$", q, re.I) for q in segs if q != x)
                           if m and m.group(2).upper() in CODES), None)
                st = cs.group(2).upper() if cs else next((q.upper() for q in segs if q.upper() in CODES), None)
                ct = cs.group(1) if cs else next(
                    (q for q in segs if q != x and q.upper() not in CODES and re.match(r"^[a-z .\-]{3,}$", q, re.I)
                     and not re.match(r"home|propert|listing|real-?estate|for-?sale|buy|detail|sold", q, re.I)), None)
                if st and ct:
                    w.update(state=st, city=ct.replace("-", " "))
                else:
                    w = None
            if w:
                want = w
                break
    if not want:
        raise ResolveError("url_no_address", "That link does not contain a street address (it may be a search, map or "
                                             "building page). Open the home and paste its own link, or type the address.")
    return kind, want, pid, f"https://{host}{urlsplit(url).path}"


def parse_input(text):
    """-> (input_kind, wanted address, realtor property id or None, clean link or None)."""
    t = re.sub(r"[ \t]+", " ", re.sub(r"\s*\n\s*", ", ", str(text or "").strip()))[:2000]
    if not t:
        raise ResolveError("no_input", "Enter a street address or a listing link.")
    m = URL_RX.search(t)
    if m:
        try:
            kind, want, pid, url = parse_url(m.group(0))
        except ResolveError as e:                                    # share text often has the address next to the link
            rest = parse_address(t[:m.start()].strip(" ,") or t[m.end():])
            if not rest or not (rest["zip"] or (rest["city"] and rest["state"])):
                raise e from None
            kind, want, pid, url = "share_text", rest, None, None
    else:
        want, kind, pid, url = parse_address(t), "address", None, None
        if not want:
            raise ResolveError("bad_address", "That does not look like a street address. Use a form such as "
                                              "'123 Main St, Oakland, CA 94601', or paste a listing link.")
    if not want.get("zip") and not want.get("city") and not (want["loose"] and want.get("state")):
        raise ResolveError("need_city", "Add the city and state, or the ZIP code, so the right home is found.")
    return kind, want, pid, url


# =====================================================================================================
# 3. sources
# =====================================================================================================
def _timed(fn, seconds=TIMEOUT):
    """HomeHarvest's requests have no timeout: a daemon thread keeps a hung socket from hanging the job."""
    box = {}

    def go():
        try:
            box["v"] = fn()
        except Exception as e:
            box["e"] = e
    th = threading.Thread(target=go, daemon=True)
    th.start()
    th.join(seconds)
    if th.is_alive():
        raise TimeoutError
    if "e" in box:
        raise box["e"]
    return box["v"]


NEARBY_Q = """query GetHomeSearch($coordinates: [Float]!, $radius: String!, $offset: Int!) {
  homeSearch: home_search(query: { status: [for_sale, sold, off_market, for_rent]
      nearby: { coordinates: $coordinates radius: $radius } } limit: 200 offset: $offset) {
    total results { property_id status
      description { type beds sqft year_built }
      location { address { street_direction street_number street_name street_suffix line unit city state_code postal_code } } } } }"""
BLOCK_MSG = "realtor.com is refusing requests right now. Try again later."


class Realtor:
    """realtor.com's own API through HomeHarvest's client. Any refusal ends its use for this run."""

    def __init__(self, status):
        self.status, self.calls, self.last, self.blocked = status, 0, 0.0, False

    def _post(self, query, variables, op):
        from homeharvest.core.scrapers import ScraperInput
        from homeharvest.core.scrapers.models import ReturnType
        from homeharvest.core.scrapers.realtor import RealtorScraper
        from homeharvest.exceptions import AuthenticationError
        if self.blocked:
            raise ResolveError("source_blocked", BLOCK_MSG)
        time.sleep(max(0.0, PAUSE - (time.time() - self.last)))
        s = RealtorScraper(ScraperInput(location="x", listing_type=None, return_type=ReturnType.raw))
        r = None
        for attempt in (0, 1):
            self.calls += 1
            try:
                r = _timed(lambda: s._graphql_post(query, variables, op))
                break
            except (AuthenticationError, ValueError):                 # 403, or an HTML page instead of JSON
                self.blocked = True
                self.status["realtor"] = "blocked"
                raise ResolveError("source_blocked", BLOCK_MSG) from None
            except Exception as e:                                    # network trouble only: one retry
                if attempt:
                    self.status["realtor"] = f"failed {type(e).__name__}"
                    raise ResolveError("source_error", "realtor.com could not be reached. Try again in a few minutes.") from None
                time.sleep(3)
        self.last = time.time()
        if not isinstance(r, dict) or not r.get("data"):
            self.status["realtor"] = "failed (API error)"
            raise ResolveError("source_error", "realtor.com returned an error for this address. Try again in a few minutes.")
        return r["data"]

    def suggest(self, term):
        from homeharvest.core.scrapers.realtor.queries import SEARCH_SUGGESTIONS_QUERY
        d = self._post(SEARCH_SUGGESTIONS_QUERY, {"searchInput": {"search_term": term}}, "Search_suggestions")
        out = []
        for g in ((d.get("search_suggestions") or {}).get("geo_results") or []):
            g = g.get("geo") or {}
            pid = g.get("mpr_id") or str(g.get("_id") or "").replace("addr:", "")
            if g.get("area_type") != "address" or not pid:
                continue
            line, unit = _split_unit(str(g.get("line") or ""))
            out.append({"pid": pid, "line_nounit": line, "unit": unit, "city": g.get("city"), "state": g.get("state_code"),
                        "zip": g.get("postal_code"), "centroid": g.get("centroid")})
        return out

    def nearby(self, lat, lon, miles, pages=3):
        out, off = [], 0
        for _ in range(pages):
            d = self._post(NEARBY_Q, {"coordinates": [lon, lat], "radius": f"{miles}mi", "offset": off}, "GetHomeSearch")
            h = d.get("homeSearch") or {}
            res = h.get("results") or []
            for x in res:
                c = _cand((x.get("location") or {}).get("address") or {})
                if c:
                    out.append({**c, "pid": x["property_id"], "active": x.get("status") == "for_sale",
                                "n": sum(v is not None for v in (x.get("description") or {}).values())})
            off += 200
            if not res or off >= (h.get("total") or 0):
                break
        return out

    def home(self, pid):
        from homeharvest.core.scrapers.realtor.queries import HOMES_DATA
        body = HOMES_DATA.rstrip()
        q = ("query GetHomeDetails($property_id: ID!) { home(property_id: $property_id) %s "
             "property_history { date event_name price } } }" % body[:body.rindex("}")])
        return self._post(q, {"property_id": pid}, "GetHomeDetails").get("home")


def _cand(a):
    line = a.get("line") or " ".join(str(a[k]) for k in ("street_number", "street_direction", "street_name", "street_suffix")
                                     if a.get(k))
    if not line or not re.match(r"^\d", line):
        return None
    l2, u = _split_unit(line)
    return {"line_nounit": l2, "unit": (unit_canon(a.get("unit")).upper() or u or None), "city": a.get("city"),
            "state": a.get("state_code"), "zip": a.get("postal_code")}


def census_geocode(want, status):
    """US Census geocoder: free, official, no key. It interpolates along the street, so it does not prove a house exists."""
    import requests
    q = ", ".join(x for x in (want["line"], want.get("city"),
                              " ".join(y for y in (want.get("state"), want.get("zip")) if y)) if x)
    try:
        r = requests.get("https://geocoding.geo.census.gov/geocoder/geographies/onelineaddress", timeout=30, params={
            "address": q, "benchmark": "Public_AR_Current", "vintage": "Current_Current", "format": "json"})
        r.raise_for_status()
        ms = r.json()["result"]["addressMatches"]
    except Exception as e:
        status["census"] = f"failed {type(e).__name__}"
        return None
    num = _tok(want["line"])[0]
    ms = [m for m in ms if _tok(m["matchedAddress"])[:1] == [num]]
    if not ms or len({(m["addressComponents"]["state"], m["addressComponents"]["zip"]) for m in ms}) > 1:
        status["census"] = "no single match"
        return None
    status["census"] = "ok"
    m, c = ms[0], (ms[0]["geographies"].get("Counties") or [{}])[0]
    return {"lat": m["coordinates"]["y"], "lon": m["coordinates"]["x"], "county": c.get("BASENAME"), "fips": c.get("GEOID")}


# =====================================================================================================
# 4. resolve
# =====================================================================================================
TYPES = {"single_family": "sfr", "farm": "sfr", "mobile": "sfr", "condos": "condo", "condo": "condo", "coop": "condo",
         "apartment": "condo", "condop": "condo", "townhomes": "townhouse", "townhouse": "townhouse",
         "condo_townhome": "townhouse", "condo_townhome_rowhome_coop": "townhouse", "multi_family": "multi",
         "duplex_triplex": "multi"}


def _num(v):
    try:
        v = float(v)
    except (TypeError, ValueError):
        return None
    if math.isnan(v) or math.isinf(v):
        return None
    return int(v) if v == int(v) else v


def _pos(v):
    v = _num(v)
    return v if v and v > 0 else None


def _date(v):
    return str(v)[:10] if v else None


def _days(a, b=None):
    try:
        end = datetime.fromisoformat(b).date() if b else datetime.now(timezone.utc).date()
        return max(0, (end - datetime.fromisoformat(a).date()).days)
    except (TypeError, ValueError):
        return None


def _pick(cands, want, geo=False):
    """-> (property id or None, notes, candidates in the right building but with another unit)."""
    yes, bld = [], []
    for c in cands:
        v, notes = match_address(want, c, geo)
        if v == "yes":
            yes.append((c, notes))
        elif v == "unit":
            bld.append(c)
    yes = [x for x in yes if "dir" not in x[1]] or yes
    if not yes:
        return None, [], bld
    if len({(str(_street_canon(c["line_nounit"])), str(c["city"]).lower(), c["state"], c["zip"]) for c, _ in yes}) > 1:
        opts = sorted({f"{c['line_nounit']}, {c['city']}, {c['state']} {c['zip']}" for c, _ in yes})[:6]
        raise ResolveError("ambiguous", "More than one home fits that address: " + "; ".join(opts) +
                           ". Add the street direction, street type or ZIP code.", options=opts)
    # one address can have several records (say, filed as both house and duplex): live listing first, then the fuller one
    yes.sort(key=lambda x: (not x[0].get("active"), -(x[0].get("n") or 0)))
    c, notes = yes[0]
    return c["pid"], ["The street direction (N/S/E/W) on record differs from what you typed: check the address."
                      if n == "dir" else n for n in notes], bld


def _units(bld):
    return sorted({str(c["unit"]) for c in bld if c["unit"]}, key=lambda u: (len(u), u))


def _need_unit(units):
    return ResolveError("unit_required", "That address has separately recorded units. Add the unit" +
                        (f": {', '.join(units[:30])}." if units else " number."), units=units[:200])


def _find(rt, want, status):
    tail = ", ".join(x for x in (want.get("city"), " ".join(y for y in (want.get("state"), want.get("zip")) if y)) if x)
    cands = rt.suggest(f"{_abbr(want['line'])}{' Unit ' + want['unit'] if want.get('unit') else ''}, {tail}")
    pid, notes, bld = _pick(cands, want)
    if pid:
        return pid, notes, None, _units(bld)
    # The suggestion index lacks many units and off-market homes: look at every record around the point instead.
    pt, geo = next((c["centroid"] for c in bld if c.get("centroid")), None), None
    if not pt:
        geo = census_geocode(want, status)
        pt = geo and {"lat": geo["lat"], "lon": geo["lon"]}
    if pt:
        for miles in (0.05, 0.2):
            pid, notes, b2 = _pick(rt.nearby(pt["lat"], pt["lon"], miles), want, geo=bool(geo))
            if pid:
                return pid, notes, geo, _units(b2)
            bld = b2 or bld
            if b2:
                break
    if bld:
        units = _units(bld)
        if want.get("unit"):
            raise ResolveError("unit_not_found", f"Found the building, but no unit {want['unit']}. " +
                               (f"Units on record: {', '.join(units[:30])}." if units else
                                "It is on record as one home: try the address without the unit."), units=units[:200])
        raise _need_unit(units)
    raise ResolveError(
        "not_found", "No home with exactly that address was found on realtor.com (for sale, sold or off market). "
        "Check the house number, street and ZIP code.",
        partial={"address": want["line"], "unit": want.get("unit"), "city": want.get("city"), "state": want.get("state"),
                 "zip": want.get("zip"), **geo} if geo else None)


def resolve(text):
    """Pasted address or listing link -> normalized subject home (dict). Raises ResolveError."""
    kind, want, pid, in_url = parse_input(text)
    status = {"realtor": "ok", "census": "not needed", "redfin": "not used (refuses plain requests)",
              "zillow": "not fetched"}
    rt, warnings, geo, h = Realtor(status), [], None, None
    if pid:                                                          # realtor.com links carry the property id
        h = rt.home(pid)
        c = _cand(((h or {}).get("location") or {}).get("address") or {})
        v, notes = match_address(want, c) if c else ("no", [])
        if v == "yes":
            warnings += [n for n in notes if n != "dir"]
        else:
            h = None
    if h is None:
        pid, notes, geo, others = _find(rt, want, status)
        warnings += notes
        h = rt.home(pid)
        if not h:
            raise ResolveError("source_error", "The home was found but its record could not be loaded. Try again later.")
        c = _cand((h.get("location") or {}).get("address") or {})
        if not c or match_address(want, c, geo=True)[0] != "yes":    # last gate: never hand back a different home
            raise ResolveError("mismatch", "The record that came back is for a different address, so it was not used. "
                                           "Paste the listing link or check the address.")
        if not want.get("unit") and h.get("status") != "for_sale" and len(others) >= 3 \
                and (h.get("description") or {}).get("type") != "multi_family":
            raise _need_unit(others)                                 # a stray whole-building record, not a home
    _twin_listing(rt, h, warnings)
    status["realtor_requests"] = rt.calls
    return normalize(h, kind, in_url, warnings, status, geo)


def _whole_rent(remarks):
    """Rent the listing states for the whole home ('currently rented at $3,900/month')."""
    m = re.search(r"\b(?:current(?:ly)?|existing|in[- ]place|tenants?|leased?)\b[^.$\d]{0,60}\$?\s?(\d{1,2},\d{3}|\d{4,5})\s*(?:/|per |a |each )\s*mo", _norm_text(remarks), re.I)
    return _pos(m.group(1).replace(",", "")) if m else None


TWIN_Q = """query GetHomeSearch($coordinates: [Float]!, $radius: String!, $offset: Int!) {
  homeSearch: home_search(query: { status: [for_sale] nearby: { coordinates: $coordinates radius: $radius } } limit: 50 offset: $offset) {
    total results { property_id listing_id description { type text } details { category text } } } }"""


def _twin_listing(rt, h, warnings):
    """A house with a second unit is often listed twice (as a house and as a duplex). The other listing's per-unit
    table (beds, size, rent) is added to this one. One extra request, only for live listings that mention a unit."""
    xy = ((h.get("location") or {}).get("address") or {}).get("coordinate") or {}
    d = h.get("description") or {}
    det = [str(t) for g in (h.get("details") or []) for t in (g.get("text") or [])]
    if h.get("status") != "for_sale" or not xy.get("lat") or TYPES.get(d.get("type")) not in ("sfr", "multi") \
            or len(_detail_units(det)) > 1 or detect_adu(d.get("text"), {"type": TYPES.get(d.get("type")), "details": det})["status"] != "existing":
        return
    try:
        q = rt._post(TWIN_Q, {"coordinates": [xy["lon"], xy["lat"]], "radius": "0.02mi", "offset": 0}, "GetHomeSearch")
    except ResolveError:
        rt.status["realtor"] = "ok (second-listing check failed)"     # the home itself is already in hand
        return
    for x in ((q.get("homeSearch") or {}).get("results") or []):
        if x.get("property_id") == h.get("property_id") and x.get("listing_id") != h.get("listing_id"):
            rows = [g for g in (x.get("details") or []) if g.get("category") in ("Multi-Unit Info", "Rental Info")]
            if rows:
                h["details"] = (h.get("details") or []) + rows
                warnings.append("Also listed separately as a multi-unit property: the per-unit facts come from that listing.")
                return


def _detail_num(details, rx):
    for t in details:
        m = re.match(rx + r"\s*:\s*\$?([\d,]+(?:\.\d+)?)", t, re.I)
        if m and _pos(m.group(1).replace(",", "")):
            return _pos(m.group(1).replace(",", ""))
    return None


def normalize(h, kind="record", in_url=None, warnings=None, status=None, geo=None):
    """One raw realtor.com record -> the subject dict. Also usable on raw HomeHarvest search rows."""
    warnings, status, geo = warnings if warnings is not None else [], status or {}, geo or {}
    loc, d, fl = h.get("location") or {}, h.get("description") or {}, h.get("flags") or {}
    a, cty = loc.get("address") or {}, loc.get("county") or {}
    xy, c = a.get("coordinate") or {}, _cand(a) or {"line_nounit": a.get("line"), "unit": None, "city": a.get("city"),
                                                    "state": a.get("state_code"), "zip": a.get("postal_code")}
    det = [str(t) for g in (h.get("details") or []) for t in (g.get("text") or [])]
    raw, rtype = (h.get("status") or "").lower(), (d.get("type") or "").lower()
    if rtype == "land":
        raise ResolveError("unsupported_type", "This is vacant land, so there is no home to rent out.")
    lp, ld, sd = _pos(h.get("list_price")), _date(h.get("list_date")), _date(h.get("last_sold_date"))
    if raw in ("for_sale", "ready_to_build", "new_community"):
        st = "pending" if fl.get("is_pending") or fl.get("is_contingent") else "for_sale"
    elif raw == "sold" and sd and (_days(sd) or 0) <= 365:
        st = "sold"
    else:
        st = "off_market"
    active = st in ("for_sale", "pending")
    typ = TYPES.get(rtype)
    if typ is None:
        sub = " ".join(t for t in det if re.match(r"Property Subtype|Source Property Type", t, re.I)).lower()
        typ = ("multi" if re.search(r"duplex|triplex|fourplex|quadruplex|multi|income", sub) else "condo" if "condo" in sub
               else "townhouse" if "town" in sub else "sfr")
        warnings.append(f"The property type on record is '{rtype or 'missing'}': treated as {typ}.")
    if rtype == "mobile":
        warnings.append("Manufactured/mobile home: check whether the land is owned or leased (space rent), and the financing.")
    remarks = d.get("text")
    full, half = _num(d.get("baths_full")), _num(d.get("baths_half"))
    baths = _pos((full or 0) + 0.5 * (half or 0))
    adu = detect_adu(remarks, {"type": typ, "sqft": d.get("sqft"), "beds": d.get("beds"), "baths": baths, "details": det})
    units = 1
    if typ == "multi":
        units = adu["total_units"]
        if not units:
            warnings.append("The number of units is not stated. Enter it by hand.")
        elif units > 4:
            warnings.append("Five or more units: this is commercial-type property, with different loans and pricing.")
    elif typ == "sfr" and adu["kind"] == "duplex_unit":
        units = adu["total_units"] or 1
        warnings.append("Filed as a single home, but the listing describes separate units.")

    taxes = sorted([t for t in (h.get("taxHistory") or []) if t], key=lambda t: t.get("year") or 0, reverse=True)
    tax = next(((_pos(t.get("tax")), t.get("year")) for t in taxes if _pos(t.get("tax"))), (None, None))
    ass = next(((_pos((t.get("assessment") or {}).get("total")), t.get("year")) for t in taxes
                if _pos((t.get("assessment") or {}).get("total"))), (None, None))
    est = [{"name": (e.get("source") or {}).get("name") or "unknown", "value": _pos(e["estimate"]),
            "low": _pos(e.get("estimateLow")), "high": _pos(e.get("estimateHigh")), "date": _date(e.get("date"))}
           for e in ((h.get("estimates") or {}).get("currentValues") or h.get("current_estimates") or [])
           if e and _pos(e.get("estimate"))]
    lsp = _pos(h.get("last_sold_price"))
    top = max([e["value"] for e in est] + [lp if active else 0, lsp or 0])
    hist, rents = [], []
    for e in h.get("property_history") or []:
        p = _pos(e.get("price"))
        is_rent = bool(p and p < 25000 and (not top or p < 0.03 * top) and not re.search(r"sold", e.get("event_name") or "", re.I))
        hist.append({"date": _date(e.get("date")), "event": e.get("event_name"), "price": p, "kind": "rent" if is_rent else "sale"})
        if is_rent:
            rents.append({"date": _date(e.get("date")), "event": e.get("event_name"), "rent": p})
    photos = list(dict.fromkeys(p["href"] for p in [h.get("primary_photo") or {}] + list(h.get("photos") or [])
                                if p and p.get("href")))[:MAX_PHOTOS]
    out = {
        "input_kind": kind, "address": c["line_nounit"], "unit": c["unit"], "city": c["city"], "state": c["state"], "zip": c["zip"],
        "county": cty.get("name") or geo.get("county"), "fips": cty.get("fips_code") or geo.get("fips"),
        "lat": _num(xy.get("lat")) or geo.get("lat"), "lon": _num(xy.get("lon")) or geo.get("lon"),
        "status": st, "list_price": lp if active else None, "list_date": ld if active else None,
        "dom": _days(ld, _date(h.get("pending_date")) if st == "pending" else None) if active else None,
        "type": typ, "raw_type": rtype or None, "units": units, "beds": _pos(d.get("beds")), "baths": baths,
        "sqft": _pos(d.get("sqft")), "lot": _pos(d.get("lot_sqft")), "year_built": _pos(d.get("year_built")),
        "garage": _pos(d.get("garage")), "stories": _pos(d.get("stories")),
        "hoa_month": _num((h.get("hoa") or {}).get("fee")), "tax_annual": tax[0], "tax_year": tax[1],
        "assessed_value": ass[0], "assessed_year": ass[1], "last_sold_date": sd, "last_sold_price": lsp,
        "price_history": hist, "rent_history": rents, "listed_rent": lp if raw == "for_rent" else None,
        "prior_list_price": lp if not active and raw != "for_rent" else None,
        "stated_income": {"gross_annual": _detail_num(det, r"Gross (?:Scheduled )?Income"),
                          "noi_annual": _detail_num(det, r"Net Operating Income"),
                          "rent_month": _whole_rent(remarks) if adu["status"] in ("none", "potential") and units == 1 else None},
        "neighborhoods": [n["name"] for n in (loc.get("neighborhoods") or []) if n and n.get("name")],
        "remarks": remarks, "photos": photos,
        "source_urls": [u for u in dict.fromkeys([in_url, h.get("href")]) if u],
        "estimates": {e["name"]: e["value"] for e in est}, "estimates_detail": est,
        "realtor_id": h.get("property_id"), "mls_id": (h.get("source") or {}).get("listing_id"), "mls_status": h.get("mls_status"),
        "adu": adu, "warnings": warnings, "sources": status}
    miss = [n for k, n in (("beds", "bedrooms"), ("baths", "bathrooms"), ("sqft", "living area"), ("year_built", "year built"))
            if out[k] is None]
    if miss:
        warnings.append("Not on record: " + ", ".join(miss) + ". Enter by hand for a better estimate.")
    if not active and remarks:
        warnings.append("The description is from an earlier listing and may be out of date.")
    if typ == "condo" and not out["hoa_month"]:
        warnings.append("No HOA fee on record, though nearly every condo has one. Enter it by hand.")
    if lsp and top and lsp < 0.1 * top:
        warnings.append("The last sale price is far below value: probably a family or partial transfer, not a market sale.")
    if active and lp and est and lp < 0.6 * min(e["value"] for e in est):
        warnings.append("The list price is far below outside estimates: it may be an auction, a teaser price or an "
                        "income-restricted (below-market-rate) home.")
    if len(est) > 1 and max(e["value"] for e in est) > 1.6 * min(e["value"] for e in est):
        warnings.append("Outside estimates disagree widely, so treat all of them with caution.")
    if remarks and re.search(r"\bBMR\b|below[- ]market[- ]rate|income[- ]restricted|deed[- ]restricted|affordable housing program", remarks, re.I):
        warnings.append("The listing mentions income or resale restrictions: renting it out may not be allowed.")
    return out


# =====================================================================================================
# 5. ADU detection (rules only)
# =====================================================================================================
WORDN = {"studio": 0, "one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7, "eight": 8, "both": 2, "pair of": 2}
_N = r"(\d{1,2}|studio|one|two|three|four|five|six)"
_BD, _BA = r"(?:bed(?:room)?s?|bds?|brs?|bdrms?)\b", r"(?:bath(?:room)?s?|ba)\b"
BED_RX = re.compile(r"(?<![\d.])\b" + _N + r"[\s\-]*(?:\(\d\)\s*)?(?:(?:spacious|large|private|additional|extra|separate|big|generous)[\s,]+)?" + _BD + r"|\b(studio)\b", re.I)
BATH_RX = re.compile(r"(?<![\d.])\b(\d(?:\.\d{1,2})?|one|two|three|four)[\s\-]+(?:(?:full|private|updated|large|remodeled|modern|and a half)[\s\-]+)*" + _BA + r"|(?<![\d.])\b(\d(?:\.\d{1,2})?)(?:bath|ba)\b", re.I)
SLASH_RX = re.compile(r"(?<![\d/$,.])\b(\d)\s*/\s*(\d(?:\.\d)?)\b(?!\s*/)(?! ?(?:acre|mile))")
SQFT_RX = re.compile(r"\b(\d{1,2},\d{3}|\d{3,4})\s*(?:\+\s*)?sqft\b(?! (?:of )?(?:[\w\-]+ ){0,2}(?:lot|parcel|land|site|yard|corner|deck|patio|garage|balcony|workshop|shop|storage|terrace)\b)", re.I)
RENT_RX = re.compile(r"\$\s?(\d{1,3}(?:,\d{3})+|\d{3,6}|\d{1,2}(?:\.\d)?(?=k))(?:\.\d{2})?(k)?\s*(?:/|-?\s*per[\s\-]+|a\s+|each\s+)?\s*"
                     r"(mo(?:nth(?:ly)?)?\b|yr\b|year(?:ly)?\b|annual(?:ly)?\b|night(?:ly)?\b|week(?:ly)?\b|day\b|daily\b)?", re.I)
KITCHEN = re.compile(r"(?<!outdoor )(?<!summer )(?<!exterior )\bkitchen(?:ette)?s?\b", re.I)
ENTRANCE = re.compile(r"\b(?:separate|private|own|independent|exterior|outside|dedicated|street)\b[\s\-,]+(?:(?:private|separate|exterior|outside|level-in|street[- ]facing|street|side)[\s,]+){0,2}"
                      r"(?:entr(?:y|ance|ances|yway)|access)\b|\bseparate[- ]entry\b", re.I)
RENTED = re.compile(r"\b(?:rent(?:ed|s|ing) (?:for|at|out)|currently (?:being )?(?:rent|leas|tenant)|rented\b|tenant[- ]occupied|tenant in|leased|month[- ]to[- ]month|"
                    r"(?:operated|run|used|rented) as an? (?:successful )?(?:airbnb|vrbo|short[- ]term)|successful airbnb)", re.I)
LIVE = re.compile(r"(?<![a-z])(?:bed(?:room)?s?|bd|br|bath(?:room)?s?|ba|kitchen(?:ette)?|sleeping (?:area|space|loft))\b", re.I)
AREA = re.compile(r"\b(?:lower[- ]level|basement|downstairs|ground[- ](?:floor|level)|garden[- ]level|above the garage|over the garage|attic|wing|"
                  r"separate (?:living )?(?:area|space|quarters|structure|building)|detached|garage|studio|suite|bonus (?:room|space)|level|living (?:space|setup))\b", re.I)

# name, pattern, needs evidence that somebody can live there
TERMS = [(n, re.compile(rx, re.I), needs) for n, rx, needs in (
    ("junior", r"\bj[\s\-]?adus?\b|\bjunior (?:adu|accessory dwelling)s?(?: units?)?(?: \(j?adu\))?", False),
    ("adu", r"\b[ad]?adus?\b|\ba\.d\.u\b|\baccessory (?:dwelling|apartment|living)(?: units?)?(?: \([ad]?adus?\))?|\badditional dwelling units?\b|"
            r"\b(?:secondary|auxiliary) (?:dwelling |living )?(?:unit|residence|home|dwelling)s?\b", False),
    ("guest_house", r"\bguest[\s\-]?(?:houses?|homes?|cottages?|cabins?|casitas?|units?|apartments?)\b|\bcasitas?\b|"
                    r"\bgranny (?:flat|unit|suite|house|quarters?)s?\b|\b(?:back|tiny)[\s\-]houses?\b|\b(?:second|2nd) (?:house|home|residence)\b(?= (?:on|in|at) )", False),
    ("in_law", r"\b(?:mother[- ]in[- ]law|in[- ]?laws?)(?:'s?|s')?[\s\-]+(?:unit|apartment|flat|studio)s?\b|\bmil (?:unit|apartment|suite|quarters)s?\b|\bau pair (?:unit|apartment)s?\b", False),
    ("garage_conversion", r"\bgarage (?:apartment|studio|unit)s?\b", False),
    ("attached", r"\block[- ]?off\b|\b(?:two|2|three|3) (?:[\w\-]+ )?apartments\b|\b(?:manager|caretaker|nanny|staff|chauffeur)(?:'s|s)? (?:apartment|quarters|unit)s?\b|\b(?:basement|downstairs|lower[- ]level|ground[- ]floor|garden|upstairs|attached|detached|separate|private|studio|walk-?out|rental|income) (?:[\w/\-]+ ){0,2}(?:apartment|dwelling)s?\b", False),
    ("second_unit", r"\b(?:second|2nd|rear|back|front|separate|downstairs|lower|additional|rental|detached|attached|income|illegal|unwarranted|unpermitted|non-?conforming|legal|permitted|bonus|studio) (?:[\w\-]+ ){0,2}units?\b", False),
    ("cottage", r"\b(?:detached|rear|back(?:yard)?|separate|second|additional|bonus) (?:[\w\-/]+[ ,]+){0,4}?cottages?\b|\b(?:two|2|three|3) (?:[\w\-]+ ){0,3}cottages\b|\bcottage in the (?:rear|back)\b|\bgarden cottage\b", True),
    ("carriage", r"\bcarriage (?:house|home)s?\b|\bpool ?house\b|\bdetached (?:[\w\-]+ ){0,2}(?:studio|bungalow|living space|suite)\b", True),
    ("in_law_suite", r"\b(?:mother[- ]in[- ]law|in[- ]?laws?)(?:'s?|s')?(?:[\s\-]+(?:suite|quarters?|wing|set[- ]?up|space|area|living))s?\b|\bau pair (?:suite|quarters)\b|(?-i:\bMIL\b)|\b(?:multi-?generational|next[- ]?gen) (?:suite|wing)\b|\bguest/in-law (?:suite|wing)\b", True),
    ("guest_suite", r"\bguest[\s\-]?(?:suites?|quarters?|studios?|wings?)\b", True),
    ("garage_conv", r"\b(?:converted|finished) (?:[\w\-]+ ){0,2}garage\b|\bgarage (?:has been |was |is )?(?:fully |legally |permitted )?convert(?:ed)?\b|\bgarage[- ]conversion\b", True),
)]
_INC = r"(?! (?:for |of |to |in )?(?:[\w\-]+ ){0,3}(?:income|rents?|rental|revenue|cash ?flow|appreciation|equity|returns?)\b)"
_W = r"(?: (?!with\b|from\b|plus\b|includes?\b|has\b|features?\b)[\w\-/(),'&]+)"
PRE_POT = re.compile(
    r"(?:\bpotential(?:ly)?" + _INC + _W + r"{0,8}|\bpossib(?:le|ly|ility|ilities)" + _INC + _W + r"{0,8}"
    r"|\b(?:room|space|land|yard|lot|area) (?:for|to)\b[^;:]*"
    r"|\b(?:add|adding|addition of|build|building|construct|constructing|erect|install|develop|developing|create|creating)\b" + _W + r"{0,6}"
    r"|\bplans?\b" + _W + r"{0,4} (?:for|to|of)\b[^;:]*|\b(?:approved|ready[- ]to[- ]issue|rti|architectural|stamped|submitted|existing|drawn) plans?\b[^;:]*"
    r"|\bfuture" + _W + r"{0,4}"
    r"|\b(?:could|can|may|might|would)" + _W + r"{0,2} (?:be |become |serve |accommodate |support |allow |function |work )[^;:]*"
    r"|\b(?:to be|easily|be) (?:converted|expanded|transformed|turned|made|developed|adapted)\b[^;:]*"
    r"|\b(?:convert|converting|conversion|transform|turn)" + _W + r"{0,7} (?:in)?to" + _W + r"{0,4}"
    r"|\ballowable\b[^;:]*|\bzon(?:ed|ing)\b[^;:,]*|\b(?:allows?|permits|allowing)(?: for)?" + _W + r"{0,8}"
    r"|\b(?:perfect|ideal|great|suitable|suited|excellent|prime|primed|ready|candidate|set ?up|plumbed|roughed[- ]in|stubbed)(?: \w+)? (?:for|as)" + _W + r"{0,3}"
    r"|\bopportunit(?:y|ies) (?:for|to)" + _INC + r"[^;:,]*"
    r"|\b(?:explore|exploring|envision|imagine|consider|considering|dream of|proposed|proposals?|eligible|entitled|investigate|contemplat\w+)\b[^;:]*"
    r"|\boption(?:s|al)?(?: \w+){0,2} (?:for|to|as)\b[^;:]*|\bdo (?:an? )?addition\b[^;:]*|\bunder construction\b[^;:]*"
    r"|\b(?:serve|function|work|used|use|double|flex)(?:es|s)?(?: \w+)? as" + _W + r"{0,3})\W*(?:an?|the|one|or|and)?\W*$", re.I)
_POSS = (r"(?:potential\b(?! (?:rental|income|rent))|possib\w+|plans?\b|blueprints?|-?ready\b(?! (?:to (?:rent|move|be|go)|for (?:move|rent|tenant|occup|immediate)))|"
         r"development|opportunit\w+\b(?! (?:for|to) (?:rent|income))|feasib\w+|addition\b|eligib\w+|friendly|options?\b|"
         r"(?:could|can|may|might) (?:\w+ )?be (?:added|built|constructed|possible|developed|created|converted|installed|explored)|to be (?:built|constructed|completed)|would\b|approval|requirements|regulations|rules\b|zoning|ordinance|"
         r"under construction|in progress|conversion (?:potential|possib\w+|opportun\w+|project)|conversion\W{0,3}(?:buyer|subject)|setup|"
         r"(?:buyers? (?:to |should |must )?(?:verify|investigate|check|confirm)|subject to|check with|verify with)\b(?!(?: \w+){0,3} permits?\b))")
POST_POT = re.compile(r"^[\s\W]*(?:units?\b\W*)?(?:\(?j?adus?\)?(?=\W)\W*)?(?:or (?:[\w\-]+ ){1,4})?(?:is |are )?" + _POSS, re.I)
_NEGW = r"(?: (?:existing|separate|detached|attached|current|legal|permitted|approved|additional|any|an?|other|on-?site))*"
NEG_PRE = re.compile(r"\b(?:no|not an?|not (?:currently |presently |yet )?(?:an? )?(?:approved|legal|permitted)|without(?: an?| any)?|isn't an?|lacks?(?: an?)?|"
                     r"(?:does|do|did|has|have|is|was)(?: not|n't) (?:have|include|contain|feature|allow|permit|a|an|any)(?: for)?|prohibits?|disallows?|cannot (?:have|add|build)|never)" + _NEGW + r"\s*$", re.I)
NEG_POST = re.compile(r"^\W*(?:units?\W*)?(?:is |are |was |were )?(?:not (?:included in the sale|part of the sale|allowed|possible|available|present)|(?:has been |was )removed|prohibited|never)\b", re.I)
PERMIT_NEG_PRE = re.compile(r"\bnot (?:\w+ )?(?:an? )?(?:approved|legal|permitted)\W*$|\bnot (?:\w+ )?a legal\W*$", re.I)
OTHERS = re.compile(r"\bneighbors\b|\bneighboring (?:home|propert|lot|house)|\b(?:nearby|other|surrounding|many|several) (?:nearby )?(?:homes|properties|houses|lots|owners)\b|\bdown the street\b|\bnext door\b", re.I)
SHARED = re.compile(r"\b(?:hoa|amenit(?:y|ies)|clubhouse|community|complex|association|residents|common (?:area|space)s?|concierge|the building|building(?:'s| offers| features| has| includes| itself))\b", re.I)
PERMIT_NO = re.compile(r"\bun-?permitted\b|\bnon-?permitted\b|\bnot permitted\b|\bwithout (?:\w+ ){0,3}permits?\b|\bno (?:known )?permits?\b|\bunwarranted\b|\billegal\b|"
                       r"\bnot (?:currently |yet |presently )?(?:an? )?(?:approved|legal|legally|recognized)\b|\bnot (?:done |built |completed )?with permits?\b", re.I)
PERMIT_UNK = re.compile(r"\bpermits? (?:status )?(?:is |are )?unknown\b|\bverify (?:[\w']+ ){0,3}permits?\b|\bunknown permits?\b|\bpermits? (?:not|un)[ -]?verified\b", re.I)
PERMIT_YES = re.compile(r"\b(?:permitted|legal(?:ized)?|city[- ]approved|warranted)\b|\bwith (?:all |full |city )*permits\b|\bpermits? (?:were |was |are |is )?(?:finaled|finalized|closed|signed off|on file|approv\w+)|\bfinal(?:ed)? permit|\bcertificate of occupancy\b", re.I)
MAIN = re.compile(r"\b(?:main|primary|front|original|larger|principal) (?:[\w\-]+ )?(?:house|home|residence|dwelling)\b", re.I)
THIS_HOME = re.compile(r"\bthis (?:[\w\-.,/]+ ){0,6}?(?:home|house|residence|property|estate|gem)\b", re.I)
UNIT_ANCHOR = re.compile(
    r"\bunits? ?#?(?P<id>[A-H]|\d{1,4})\b(?! (?:units?|bed|bath|car|story|sqft))|"
    r"\b(?P<pos>front|rear|back|upper|lower|upstairs|downstairs|top|bottom|main|first|1st|second|2nd|third|3rd|fourth|4th|left|right|middle)"
    r"(?:[- ](?:floor|level|story))? (?:(?!(?:floor|level|the|a|an|and|with|of|in|is|to)\b)[\w\-/,]+ ){0,3}?(?P<w>unit|flat|apartment|cottage|house|home|residence)\b", re.I)


def _norm_text(t):
    t = str(t or "")
    for a, b in (("\u2019", "'"), ("\u2018", "'"), ("\u201c", '"'), ("\u201d", '"'), ("\u2013", "-"), ("\u2014", " - "), ("\u00a0", " "),
                 ("&amp;", "&"), ("\u00bd", ".5"), ("\u00b1", " "), ("+/-", " "), ("~", " ")):
        t = t.replace(a, b)
    t = re.sub(r"\bsq(?:uare)?\.?[\s\-]*(?:feet|foot|ft)\b(?:\.(?=\s+[a-z(]|[,;)/]))?|(?<=[\d+])[\s\-]*s\.?f\b(?:\.(?=\s+[a-z(]))?|(?<=\d)\s*sqft\b", " sqft", t, flags=re.I)
    t = re.sub(r"(\d)[\s\-]+(?=sqft)", r"\1 ", t)
    t = re.sub(r"\bw/\s*o\b", "without", t, flags=re.I)
    t = re.sub(r"\bw/\s*", "with ", t, flags=re.I)
    t = re.sub(r"\b(approx|incl|appx|est|apt|mo|no)\.(?=[\s\d])", r"\1", t, flags=re.I)
    return re.sub(r"[ \t]+", " ", t).strip()


def _sentences(t):
    return [s.strip() for s in re.split(r"(?<=[.!?])\s+|(?<=[a-z)][.!?])(?=[A-Z][a-z])|[\n\r]+|\s[•*▪]+\s|;\s", t) if s.strip()]


def _n(x):
    x = str(x).lower()
    return WORDN[x] if x in WORDN else _num(x)


EMPTY = {"beds": None, "baths": None, "sqft": None, "rent": None, "rent_estimated": None}


STUDIO_RX = re.compile(r"\bstudio (?:apartment|unit|layout|floor ?plan|guest|adu|with)\b|\b(?:is|as) an? (?:[\w\-]+ )?studio\b", re.I)
BARE_BED = re.compile(r"(?:\ba|\banother|\bown|\bseparate|\bprivate|\bfull|,|\band|\bwith|\bplus|&)\s+(?:(?:large|spacious|private|separate|full|cozy|comfortable)\s+)?bedroom\b", re.I)
BARE_BATH = re.compile(r"(?:\ba|\bown|\bseparate|\bprivate|\bfull|,|\band|\bwith|\bplus|&)\s+(?:(?:private|separate|full|updated|modern|remodeled)\s+)*bath(?:room)?\b", re.I)


def _specs(seg, bare=False):
    """First bed count, bath count, size and monthly rent stated in a stretch of text.
    bare=True also reads 'its own kitchen, bedroom and bath' as one of each."""
    o = dict(EMPTY)
    if bare:                                                         # text after the unit's name: stop where it turns to other things
        seg = re.split(r",? \b(?:but|while|whereas|although|for a total|totaling|total of|combined|across)\b", seg, maxsplit=1)[0]
    for m in BED_RX.finditer(seg):
        if m.group(2) and bare and not STUDIO_RX.search(seg):         # "guest house and artist studio" is not a studio unit
            continue
        o["beds"] = 0 if m.group(2) else _n(m.group(1))
        break
    m = BATH_RX.search(seg)
    if m:
        o["baths"] = _n(m.group(1) or m.group(2))
    if o["beds"] is None:
        m = SLASH_RX.search(seg)
        if m:
            o["beds"], o["baths"] = _n(m.group(1)), _n(m.group(2))
    if bare:
        o["beds"] = 1 if o["beds"] is None and BARE_BED.search(seg) else o["beds"]
        o["baths"] = 1 if o["baths"] is None and BARE_BATH.search(seg) else o["baths"]
    m = SQFT_RX.search(seg)
    if m:
        o["sqft"] = int(m.group(1).replace(",", ""))
    for m in RENT_RX.finditer(seg):
        per = (m.group(3) or "").lower()
        if re.match(r"night|week|day|daily", per):
            continue
        v = float(m.group(1).replace(",", "")) * (1000 if m.group(2) else 1)
        before = seg[max(0, m.start() - 45):m.start()]
        if not per and not re.search(r"\brent(?:s|ed|al|ing)?\b|\bleas(?:e|ed|es)\b|\btenant", before, re.I):
            continue
        if re.match(r"yr|year|annual", per):
            v /= 12
        if 300 <= v <= 20000:
            o["rent"] = round(v)
            o["rent_estimated"] = bool(re.search(r"\best(?:imated)?\b|\bpotential|\bprojected|\bcould\b|\bmarket\b|\bup to\b|\bpro ?forma|\bcan\b|\bwould\b", before, re.I))
            break
    return o


def _merge(a, b):
    if a.get("rent") is None and b.get("rent") is not None:
        a["rent"], a["rent_estimated"] = b["rent"], b.get("rent_estimated")
    for k in ("beds", "baths", "sqft"):
        if a.get(k) is None and b.get(k) is not None:
            a[k] = b[k]
    return a


def _snip(s, i, j, width=95):
    a, b = max(0, i - 35), min(len(s), max(j + 40, i + width - 35))
    while a > 0 and s[a - 1] != " ":
        a -= 1
    while b < len(s) and s[b] != " ":
        b += 1
    return s[a:b].strip(" ,;-")[:130]


LEAD_RX = re.compile(
    r"((?:(?:\b(?:an?|the|approx(?:imately)?|separate|detached|attached|legal|permitted|fully|newly|new|newer|built|spacious|private|charming|modern|custom|studio|full|bed(?:room)?s?|bath(?:room)?s?|"
    r"bd|ba|br|sqft|one|two|three|four|second|rear|back|backyard|remodeled|updated|renovated|vacant|tenant-occupied|income|rental|additional|lovely|beautiful|stylish|cozy|large|bright|and|or|x|in-law|"
    r"square|bonus|finished|furnished|existing|stand-?alone|freestanding|independent|self-contained)\b|[\d,./+\-&]+)[\s,\-/&+()]*)+(?:[A-Z][a-z][\w\-]* )?)$")


def _lead(pre):
    """Spec words right before a unit's name. '4 beds, 4 baths, a separate [casita]' keeps only 'separate'."""
    m = LEAD_RX.search(pre)
    lead = m.group(1) if m else ""
    parts = re.split(r",\s*(?:and |plus )?(?=(?:an?|the)\s)|\bplus\b|&(?=\s*an?\s)|\band\s+(?=(?:an?|the)\s)", lead, flags=re.I)
    lead = parts[-1]
    m = re.search(r"\band\b(?!.*\band\b)", lead, re.I)               # "3 bed and 1 bed ADU" but not "1 bed and 1 bath ADU"
    if m and (BED_RX.search(lead[m.end():]) or not re.search(r"\d|\b(?:one|two|three)\b", lead[m.end():])):
        lead = lead[m.end():]
    return lead


def _segments(s, anchors):
    """Cut a sentence at each anchor -> [(describing words just before it, text up to the next anchor)].
    Only spec words count as describing ('500 sqft 1-bed ADU'), so the main house's numbers stay with the main house."""
    out = []
    for k, (i, j) in enumerate(anchors):
        lead = _lead(s[anchors[k - 1][1] if k else 0:i])
        tail = s[j:anchors[k + 1][0]] if k + 1 < len(anchors) else s[j:]
        if k + 1 < len(anchors) and not re.match(r"unit ?#?\w+$", s[slice(*anchors[k + 1])], re.I):
            nxt = _lead(tail)                                         # the next anchor's own describing words are not ours
            if nxt and len(nxt) < len(tail):
                tail = tail[:-len(nxt)]
        out.append((lead, tail))
    return out


def _detail_units(details):
    """The MLS per-unit table -> [{label, beds, baths, sqft, rent, rent_estimated}]."""
    u = {}
    for t in details:
        for rx, k in ((r"Bedrooms in Unit-(\d+): ([\d.]+)", "beds"), (r"Total Bathrooms in Unit-(\d+): ([\d.]+)", "baths"),
                      (r"Unit-(\d+) Square Feet: ([\d,.]+)", "sqft"), (r"Unit (\d+) Total Actual Rent: \$?([\d,.]+)", "rent")):
            m = re.match(rx, t)
            if m:
                v = _num(m.group(2).replace(",", "").rstrip("."))
                u.setdefault(int(m.group(1)), {})[k] = v if v or k == "beds" else None
        m = re.match(r"Unit-(\d+) Description: (.+)", t)
        if m and LIVE.search(m.group(2)):
            _merge(u.setdefault(int(m.group(1)), {}), _specs(_norm_text(m.group(2))))
    return [{"label": f"Unit {i}", "beds": x.get("beds"), "baths": x.get("baths"), "sqft": x.get("sqft"), "rent": x.get("rent"),
             "rent_estimated": bool(x.get("rent_estimated")) if x.get("rent") else None} for i, x in sorted(u.items())]


GROUP_RX = re.compile(r"\b(two|three|four|five|six|2|3|4|5|6|one|1|both|each)\s+(?:of the )?(?:(?!and\b)[\w\-]+ ){0,2}?" + _N + r"[\s\-]*" + _BD +
                      r"[\s,/&\-]*(?:and )?(?:(\d(?:\.\d)?|one|two|three)[\s\-]*" + _BA + r"[\s,]*)?(?:(?!and\b|with\b)[\w\-]+ ){0,2}(?:units?|flats?|apartments?|homes|cottages)\b", re.I)


def _text_units(sents):
    """Units described one by one in the remarks -> (units, [(how many, beds, baths)])."""
    got, order, groups = {}, [], []
    for s in sents:
        for m in GROUP_RX.finditer(s):
            groups.append((2 if m.group(1).lower() in ("each", "both") else _n(m.group(1)), _n(m.group(2)), _n(m.group(3)) if m.group(3) else None))
        an = []
        for m in UNIT_ANCHOR.finditer(s):
            if m.group("w") and m.group("w").lower() in ("house", "home", "residence", "cottage") and m.group("pos").lower() not in ("front", "rear", "back", "main"):
                continue
            an.append(m)
        if not an:
            continue
        for m, (lead, tail) in zip(an, _segments(s, [m.span() for m in an])):
            if m.group("id"):
                lab = "Unit " + m.group("id").upper()
            else:
                p = m.group("pos").lower()
                p = {"back": "rear", "upstairs": "upper", "top": "upper", "downstairs": "lower", "bottom": "lower", "2nd": "second",
                     "1st": "first", "3rd": "third", "4th": "fourth"}.get(p, p)
                lab = p.capitalize() + " unit"
            sp = _merge(_specs(m.group(0) + " " + tail), _specs("" if m.group("id") else lead))
            if lab in got:
                _merge(got[lab], sp)
            else:
                got[lab] = {"label": lab, **sp}
                order.append(lab)
    # one naming scheme only, so that "upper unit" and "Unit A" are not counted twice
    for scheme in ([x for x in order if re.match(r"Unit ", x)], [x for x in order if x in ("Front unit", "Rear unit", "Middle unit")],
                   [x for x in order if x in ("Upper unit", "Middle unit", "Lower unit", "Main unit")], [x for x in order if x in ("Main unit", "Rear unit")],
                   [x for x in order if x in ("First unit", "Second unit", "Third unit", "Fourth unit")], [x for x in order if x in ("Left unit", "Right unit")]):
        if len(scheme) >= 2:
            return [got[x] for x in scheme], groups
    return [], groups


def _word_units(text):
    m = re.search(r"\b(duplex|triplex|fourplex|four-plex|quadplex|quadruplex|[234]-?plex)\b(?! (?:potential|possib|or\b|conversion))", text, re.I)
    if m:
        return {"d": 2, "2": 2, "t": 3, "3": 3}.get(m.group(1)[0].lower(), 4)
    m = re.search(r"\b(two|three|four|five|six|eight|\d{1,2})[\s\-]+(?:(?:legal|separate|rental|residential|spacious|updated|well-maintained|total|individual)\s+)*(?:units?|flats?)\b", text, re.I)
    v = _n(m.group(1)) if m else None
    return v if v and v >= 2 else None


def _scan_terms(sents, typ):
    """Every ADU-like mention, judged as existing / merely possible / denied."""
    seen, pot, neg, permit, plans = [], [], [], [], None
    for si, s in enumerate(sents):
        spans = []
        for name, rx, needs in TERMS:
            for m in rx.finditer(s):
                if not any(m.start() < b and a < m.end() for a, b, *_ in spans):
                    spans.append((m.start(), m.end(), name, needs))
        if not spans:
            continue
        spans.sort()
        mains = []
        for m in list(MAIN.finditer(s)) + list(THIS_HOME.finditer(s)):
            if not any(a < m.end() and m.start() < b for a, b, *_ in spans + mains):
                mains.append(m.span())
        anchors = sorted([x[:2] for x in spans] + mains)
        segs = dict(zip(anchors, _segments(s, anchors)))
        for a, b, name, needs in spans:
            pre, post, term, snip = s[:a], s[b:], s[a:b], _snip(s, a, b)
            if name == "second_unit" and (typ in ("multi", "condo") or re.search(r"\b(?:laundry|storage|ac|hvac|heating|cooling|wall|window|shelving)\b", term, re.I)):
                continue
            if name == "attached" and typ == "condo" and not re.search(r"lock", term, re.I):
                continue
            if re.search(r"\b(?:Mi|La|El|Las|Los) $", pre) and term[0].isupper():   # "Mi Casita" is a restaurant or a street
                continue
            if OTHERS.search(s) and not RENTED.search(s):
                continue
            if typ in ("condo", "townhouse") and SHARED.search(s) and name in ("guest_suite", "guest_house", "attached", "carriage", "in_law_suite", "garage_conv"):
                continue
            if PERMIT_NEG_PRE.search(pre):                            # "(not currently an approved ADU)": exists, not legal
                permit.append(False)
                neg.append(snip)
                continue
            if NEG_PRE.search(pre) or NEG_POST.search(post):
                neg.append(snip)
                continue
            could = re.search(r"\b(?:could|can|may|might|to|would|easily)(?: \w+)? (?:be )?(?:\w+ )?convert(?:ed)?\s+(?:in)?to\b", pre, re.I)
            done = not could and re.search(r"\bconverted\s+(?:in)?to\s+(?:[\w\-,]+ ){0,6}$", pre, re.I)
            hard = re.search(r"\b(?:existing|permitted|legal|unpermitted|non-permitted|unwarranted|tenant-occupied|vacant|completed|brand[- ]new|newly (?:built|constructed|remodeled|completed)|remodeled|furnished)[\s,]+(?:[\w\-/,]+ ){0,5}$", pre + ("" if pre.endswith(" ") else " "), re.I) \
                and not re.search(r"\b(?:plans?|build|add|adding|room (?:for|to)|zon\w+|potential|possible|future|could|opportunity (?:for|to))\b", pre[-90:], re.I)
            p_pre, p_post = PRE_POT.search(pre), POST_POT.search(post)
            if p_pre and re.match(r"(?:serve|function|work|used|use|double|flex|perfect|ideal|great|could|can|may|might|would)", p_pre.group(0), re.I) \
                    and name in ("in_law_suite", "guest_suite") and KITCHEN.search(s) and ENTRANCE.search(s):
                p_pre = None                                          # "separate entrance and kitchenette, ideal as a guest suite"
            if (p_pre or p_post) and not done and not (hard and not p_post):
                if not needs or name == "cottage":
                    pot.append(snip)
                    if re.search(r"\b(?:approved|ready to issue|rti|stamped|permitted) (?:\w+ )?plans?\b|\bplans? (?:are |have been |already )*(?:approved|permitted)", s, re.I):
                        plans = "approved"
                    elif re.search(r"\bplans?\b|\bblueprints?\b", s, re.I):
                        plans = plans or "mentioned"
                continue
            lead, tail = segs[(a, b)]
            nxt = sents[si + 1] if si + 1 < len(sents) else ""
            follow = nxt if re.match(r"(?:it\b|its\b|this (?:space|unit|suite|apartment|home|studio|cottage|\w+ (?:unit|space|studio|suite))|the (?:unit|suite|space|apartment|studio|cottage|kitchen(?:ette)?)\b|"
                                     r"complete with|with\b|featuring|includes?|offers?\b|currently)", nxt, re.I) and not MAIN.search(nxt) else ""
            sp, lead_sp = _specs(tail, bare=True), _specs(lead + " " + term)
            for k in ("beds", "baths", "sqft"):                       # words before the noun ("a 2-bed ADU") win
                if lead_sp[k] is not None:
                    sp[k] = lead_sp[k]
            _merge(sp, _specs(follow, bare=True))
            if sp["rent"] is None and not mains and a == spans[0][0]:   # "Currently rented for $1,800/month, the ADU ..."
                early = _specs(pre)
                sp["rent"], sp["rent_estimated"] = early["rent"], early["rent_estimated"]
            full = f"{lead} {term} {tail} {follow}"
            kit, entr = bool(KITCHEN.search(full)), bool(ENTRANCE.search(s + " " + follow))
            rented = bool(RENTED.search(full)) or sp["rent"] is not None
            livable = kit or rented or bool(LIVE.search(full))
            grade = 2                                                 # 2 = exists, 1 = maybe, 0 = not a unit
            if name in ("cottage", "carriage"):
                grade = 2 if kit or rented or (sp["beds"] and sp["baths"]) else 1 if livable else 0
            elif name == "garage_conv":
                grade = 2 if kit or rented or (sp["beds"] is not None and sp["baths"]) or re.search(r"\bapartment\b", tail[:20], re.I) else 0
            elif name == "in_law_suite":
                grade = 2 if kit else 1
            elif name == "guest_suite":
                apart = entr or re.search(r"\bdetached\b|\bseparate\b|\babove (?:the |a )?(?:[\w\-]+ )*garage\b", s, re.I)
                close = KITCHEN.search(lead + tail.split(",")[0][:60])
                grade = 2 if kit and apart else 1 if close or (apart and LIVE.search(full)) else 0
            elif name == "adu" and re.match(r"[- ]style\b", post, re.I):
                grade = 2 if kit or rented else 1
            elif name == "adu":
                known = any(sp[k] is not None for k in ("beds", "baths", "sqft")) or kit or rented or entr or hard or done
                said = re.search(r"\b(?:the|this|its|with|includes?|including|features?|featuring|has|have|plus|boasts?|offers?|and|is|detached|attached)\s+(?:an?\s+|the\s+)?(?:[\w\-/,]+\s+){0,5}$|[&+\d(]\W*$", pre, re.I) \
                    or re.match(r"\W*(?:unit )?(?:has|is|was|features?|offers?|includes?|sits|comes|boasts?|with|built|above|in the|located|provides?)\b", post, re.I)
                grade = 2 if known or said else 1
            elif name == "second_unit":
                grade = 2 if sp["beds"] is not None or rented or kit or hard or re.search(r"\b(?:two|three|four|2|3|4)\W+(?:[\w\-]+\W+){0,2}$", pre, re.I) else 1
            elif name == "attached":
                grade = 2 if re.match(r"(?:two|2|three|3)\b", term, re.I) or kit or rented or sp["beds"] is not None or sp["baths"] else 1
            if grade == 0:
                continue
            if typ == "condo" and name not in ("adu", "junior", "attached"):
                grade = 1
            near = pre[-45:] + term + post[:70]
            det = re.search(r"\b(?:detached|stand-?alone|free-?standing|backyard|rear|separate structure|in the back|behind the)\b", near, re.I) \
                and not re.search(r"detached (?:[\w\-]+ ){0,3}garage", near, re.I)
            att = re.search(r"\battached\b(?! (?:[\w\-]+ ){0,3}garage)|\bbasement\b|\blower[- ]level\b|\bdownstairs\b|\b(?:above|over) the (?:[\w\-]+ )*garage\b|\bground[- ](?:floor|level)\b|\bconnected\b", near, re.I)
            conv = re.search(r"\bgarage\b[^.]{0,30}\bconver|\bconver\w+ (?:[\w\-]+ ){0,3}garage", s, re.I)
            det, att = det or term.lower().startswith("dadu"), att or term.lower().startswith("aadu")
            where = "junior" if name == "junior" else "detached" if det or name in ("cottage", "carriage") else "attached" if att or name == "attached" else "?"
            kind = ("junior" if name == "junior" else "garage_conversion" if name in ("garage_conversion", "garage_conv") or conv else
                    "guest_house" if name in ("guest_house", "cottage", "carriage", "guest_suite") else "in_law" if name in ("in_law", "in_law_suite") else
                    where if where != "?" else None)
            mult = re.search(r"\b(two|three|four|2|3|4|both|pair of)\s+(?:[\w\-/,]+ ){0,4}$", pre, re.I)
            n = (_n(mult.group(1)) if mult and term.lower().endswith("s") else 1) or 1
            if name == "attached" and re.match(r"(?:two|2|three|3)\b", term, re.I):
                n = _n(term.split()[0]) or 2
            if name == "cottage" and re.match(r"(?:two|2|three|3)\b", term, re.I):
                n = max(1, (_n(term.split()[0]) or 2) - 1)            # two cottages = the home plus one
            seen.append({"grade": grade, "kind": kind, "loc": where, "n": n, "sp": sp, "kit": kit, "snip": snip, "name": name})
            pt = pre[-60:] + term + " " + tail[:110] + " " + follow
            if PERMIT_NO.search(pt):
                permit.append(False)
            elif not PERMIT_UNK.search(pt) and PERMIT_YES.search(re.sub(r"\b(?:if|when|as|where|zoning) permitted\b|\bpermitted (?:by|in|under)\b", "", pt)):
                permit.append(True)
    return seen, pot, neg, permit, plans


def _combo(sents, typ, facts):
    """No named unit, but a self-contained area: own entrance plus (second) kitchen in a lower level, wing or studio.
    Without a kitchen, or with no own entrance, it is only a 'maybe'."""
    maybe = None

    def hit(grade, w, m, sp, kit):
        if (sp["beds"] or 0) > 2 or (sp["baths"] or 0) > 2:           # that is the main house's count
            sp["beds"] = sp["baths"] = None
        return {"grade": grade, "kind": "in_law", "loc": "attached", "n": 1, "sp": sp, "kit": kit, "snip": _snip(w, *m.span()), "name": "combo"}
    for i, s in enumerate(sents):
        nxt = sents[i + 1] if i + 1 < len(sents) else ""
        w = s + " " + nxt
        body = w if re.match(r"(?:it|this (?:area|space|level|floor))\b", nxt, re.I) else s
        if re.search(r"\b(?:could|potential to|room to)\b(?: \w+){0,2} (?:add|convert|creat)", s, re.I):
            continue
        two = re.search(r"\b(?:(?:second|2nd|additional) (?:full |complete |updated )*kitchen(?:ette)?|(?:two|2) (?:[\w\-]+ ){0,2}kitchens)\b", w, re.I)
        m, area, entr = KITCHEN.search(body), AREA.search(s), ENTRANCE.search(w)
        low = re.search(r"\blower|basement|downstairs|detached", s, re.I)
        if m and area and entr and (two or re.search(r"kitchenette|\bcomplete\b|\bits own\b|self-contained|\bapartment\b", w, re.I) or (low and LIVE.search(s))):
            return hit(1 if typ in ("condo", "townhouse") else 2, body, m, _specs(body, bare=True), True)
        if typ == "condo" or maybe:
            continue
        sep = re.search(r"\bseparate living (?:quarters|spaces?|areas?)\b", w, re.I)
        if two:
            maybe = hit(1, w, two, dict(EMPTY), True)
        elif sep and KITCHEN.search(w) and re.search(r"kitchenette|\btwo separate|\beach\b", w, re.I):
            maybe = hit(1, w, sep, dict(EMPTY), True)
        elif low and entr and re.search(r"\bbed(?:room)?\b", s, re.I) and re.search(r"\bbath", s, re.I):
            maybe = hit(1, w, entr, _specs(s, bare=True), False)
        elif area and entr and (RENTED.search(s) or re.search(r"\bairbnb\b", s, re.I)):
            maybe = hit(1, w, entr, _specs(s), False)
    return maybe


def detect_adu(remarks, facts=None):
    """Existing vs merely possible ADU / second unit, from listing remarks and MLS fact lines. Regex and rules only.

    facts (all optional): type, units, sqft, beds, baths, details (list of 'Field: value' strings).
    Beyond the agreed keys it returns: kitchen, rent_is_estimate, included_in_beds, potential_more (exists AND more is
    possible), plans ('approved'|'mentioned'|None), units (each rentable unit), main (stated main-house facts), total_units.
    For a 2-4 unit property kind is 'duplex_unit', units lists every unit and count = units besides the first."""
    facts = facts or {}
    det, typ = [str(x) for x in (facts.get("details") or [])], facts.get("type")
    text = _norm_text(remarks)
    sents, dtxt = _sentences(text), " | ".join(det)
    out = {"status": "none", "kind": None, "count": 0, "sqft": None, "beds": None, "baths": None, "permitted": None,
           "rented_for": None, "rent_is_estimate": None, "kitchen": None, "included_in_sqft": None, "included_in_beds": None,
           "potential_more": False, "plans": None, "units": [], "main": None, "total_units": 1, "evidence": [], "confidence": 0.85}
    seen, pot, neg, permit, out["plans"] = _scan_terms(sents, typ)
    tot, tb = _pos(facts.get("sqft")), _pos(facts.get("beds"))
    seen = [x for x in seen if not (x["name"] in ("cottage", "carriage") and x["n"] == 1 and x["sp"]["beds"] and x["sp"]["beds"] == tb)]
    for x in seen:                                                   # numbers that cannot belong to a second unit
        v = x["sp"]
        if v["sqft"] and (v["sqft"] < 120 or v["sqft"] > 3000 or (tot and v["sqft"] >= 0.9 * tot and v["sqft"] > 1200)):
            v["sqft"] = None
        if v["beds"] and (v["beds"] > 5 or (tb and v["beds"] >= tb and tb > 2)):
            v["beds"] = v["baths"] = None
        if v["baths"] and v["baths"] > max(v["beds"] or 1, 1) + 1.5:
            v["baths"] = None
    pot, ev = list(dict.fromkeys(pot)), list(dict.fromkeys(x["snip"] for x in seen))
    out["potential_more"] = bool(pot)

    # -------- 2-4 unit property --------
    table = _detail_units(det)
    n_fact = _pos(facts.get("units")) or _detail_num(det, r"Number of Units")
    sub = re.search(r"Property Subtype: (Duplex|Triplex|Fourplex|Quadruplex)", dtxt, re.I)
    n_sub = {"duplex": 2, "triplex": 3}.get(sub.group(1).lower(), 4) if sub else None
    t_units, groups = _text_units(sents)
    described = sum(any(u[k] is not None for k in ("beds", "rent", "sqft")) for u in t_units)
    named = any(x["grade"] == 2 and x["name"] != "second_unit" for x in seen)
    if typ == "multi" or len(table) >= 2 or n_sub or (typ in (None, "sfr") and described >= 2 and not named):
        return _multi(out, text, facts, seen, pot, permit, ev, table, n_fact, sub, n_sub, t_units, groups)

    # -------- one home, maybe with an ADU --------
    if not any(x["grade"] == 2 for x in seen):
        c = _combo(sents, typ, facts)
        if c:
            seen.append(c)
            ev.append(c["snip"])
    f_adu = re.search(r"AccessoryDwellingUnit|Accessory Dwelling|\bADU\b(?! (?:potential|possib))|Second Residence", dtxt)
    f_guest = re.search(r"Other Structures: [^|]*Guest House|Guest ?House", dtxt)
    f_aux = re.search(r"SeparateLivingQuarters|Separate Living Quarters", dtxt)
    f_gq = re.search(r"GuestQuarters Sqft: (\d+)", dtxt)
    flags = [f"MLS fact: {x.group(0)[:60]}" for x in (f_adu, f_guest, f_aux) if x]
    strong, weak = [x for x in seen if x["grade"] == 2], [x for x in seen if x["grade"] == 1]
    maybe = [f"possible: {p}" for p in pot[:3]]
    if not strong and (f_adu or f_guest) and pot and not weak:      # some agents tick the ADU box for mere potential
        out.update(status="unclear", confidence=0.4, evidence=flags + maybe)
        return out
    if strong or f_adu or f_guest or (f_aux and any(x["kit"] for x in weak)):
        by = {}
        for x in strong or weak:
            by.setdefault(x["loc"], []).append(x)
        if "?" in by and len(by) > 1:                                 # an unplaced "ADU" is the one described elsewhere
            by[next(k for k in ("detached", "attached", "junior") if k in by)] += by.pop("?")
        units = []
        for xs in by.values():
            sp = dict(EMPTY)
            for x in sorted(xs, key=lambda x: (x["name"] in ("in_law_suite", "guest_suite"), -sum(v is not None for v in x["sp"].values()))):
                _merge(sp, x["sp"])
            kinds = [x["kind"] for x in xs if x["kind"]]
            order = ["junior", "garage_conversion", "detached", "guest_house", "in_law", "attached"]
            units.append({"label": "ADU", "kind": min(kinds, key=order.index) if kinds else None,
                          "kitchen": True if any(x["kit"] for x in xs) else None, "n": max(x["n"] for x in xs), **sp})
        if len(units) > 1:                                            # two units only if each has its own description
            full = [u for u in units if u["beds"] is not None or u["sqft"] or u["rent"] or u["kind"] == "junior"]
            if len(full) < 2:
                base = full[0] if full else units[0]
                for u in units:
                    if u is not base:
                        base["n"] = max(base["n"], u["n"])
                        base["kitchen"] = base["kitchen"] or u["kitchen"]
                        _merge(base, u)
                full = [base]
            units = full
        if not units:
            units = [{"label": "ADU", "kind": "guest_house" if f_guest and not f_adu else None, "kitchen": None, "n": 1, **EMPTY}]
        if f_gq and units[0]["sqft"] is None:
            units[0]["sqft"] = int(f_gq.group(1))
        units.sort(key=lambda u: (u["kind"] == "junior", -(u["sqft"] or 0), -(u["beds"] or 0)))
        u0, spec = units[0], units[0]["beds"] is not None or units[0]["sqft"] is not None
        clear = any(x["name"] in ("adu", "junior", "guest_house", "in_law", "garage_conversion") for x in strong)
        conf = (0.75 if strong else 0.55) + 0.1 * bool(flags and strong) + 0.05 * spec + 0.05 * bool(u0["rent"] or u0["kitchen"]) \
            - 0.1 * bool(strong and not clear) - 0.1 * bool(pot and not (spec or u0["kitchen"]))
        out.update(status="existing", kind=u0["kind"], sqft=u0["sqft"], beds=u0["beds"], baths=u0["baths"], rented_for=u0["rent"],
                   rent_is_estimate=u0["rent_estimated"], kitchen=u0["kitchen"], count=sum(u.pop("n") for u in units), units=units,
                   confidence=round(min(conf, 0.97), 2), evidence=flags[:2] + ev[:4] + maybe[:2])
        out["total_units"] = 1 + out["count"]
        out["permitted"] = False if False in permit else True if True in permit else None
        _main_house(out, sents, facts, text)
        return out
    if pot and not any(x["kit"] for x in weak):
        out.update(status="potential", evidence=pot[:4] + [x["snip"] for x in weak[:2]])
        return out
    if weak or f_aux:
        w = weak[0] if weak else {"kind": "attached", "sp": EMPTY, "kit": False}
        out.update(status="unclear", kind=w["kind"], beds=w["sp"]["beds"], baths=w["sp"]["baths"], sqft=w["sp"]["sqft"],
                   rented_for=w["sp"]["rent"], rent_is_estimate=w["sp"]["rent_estimated"], kitchen=True if w["kit"] else None,
                   confidence=0.6 if weak and f_aux else 0.5, permitted=False if False in permit else None, evidence=flags + ev[:3] + maybe[:2])
        return out
    out.update(evidence=[f"denied: {x}" for x in neg[:2]], confidence=0.95 if neg else 0.85)
    if not text:
        out.update(status="unclear", confidence=0.2, evidence=["no listing description to read"])
    return out


def _multi(out, text, facts, seen, pot, permit, ev, table, n_fact, sub, n_sub, t_units, groups):
    table = [u for u in table if u["beds"] or u["baths"] or u["sqft"] or u["rent"]]
    top, tot = n_fact or n_sub, _pos(facts.get("sqft"))
    if top and tot and len(table) > top and all(u["sqft"] for u in table[:int(top)]) \
            and abs(sum(u["sqft"] for u in table[:int(top)]) - tot) < 0.08 * tot:
        table = table[:int(top)]                                      # the MLS table repeats its rows
    n_table = len(table) if len(table) > 1 else None
    n = max([v for v in (n_fact, n_sub, n_table) if v and v > 1] or [0]) or _word_units(text) or \
        (len(t_units) if len(t_units) > 1 else None) or (sum(g[0] or 0 for g in groups) or None)
    n = int(n) if n and n > 1 else None
    units = table if n_table else []
    if not units:
        units = t_units
    elif len(units) == len(t_units) and all(a["beds"] is None or b["beds"] is None or a["beds"] == b["beds"] for a, b in zip(units, t_units)):
        for a, b in zip(units, t_units):                              # same order and beds: fill gaps from the remarks
            _merge(a, b)
    if not units and groups:
        for g in groups:
            units += [{"label": f"Unit {len(units) + 1}", "beds": g[1], "baths": g[2], "sqft": None, "rent": None, "rent_estimated": None}
                      for _ in range(min(int(g[0] or 0), 12))]
        for i, u in enumerate(units):
            u["label"] = f"Unit {i + 1}"
    if len(groups) == 1 and groups[0][0] == len(units):               # "two 4-bedroom units", rents given one by one
        for u in units:
            _merge(u, {"beds": groups[0][1], "baths": groups[0][2]})
    if n and len(units) > n:
        units = units if n_table else []
    adus = [x for x in seen if x["grade"] == 2 and x["name"] in ("adu", "junior", "guest_house", "cottage", "in_law")]
    if adus and n and not (n_fact or n_sub) and re.search(r"\b(?:duplex|triplex|fourplex|two flats|two units|both units)\b[^.]{0,60}\b(?:plus|and|with) (?:an? )?(?:[\w\-]+ ){0,4}(?:adu|cottage|guest house|in-law)", text, re.I):
        n += 1
    best = max(units[1:], key=lambda u: (u["beds"] or 0, u["sqft"] or 0)) if len(units) > 1 else None
    out.update(status="existing" if n else "unclear", kind="duplex_unit", total_units=n, count=n - 1 if n else 0, units=units,
               confidence=0.4 if not n else 0.95 if (n_fact or n_sub or n_table) else 0.8)
    small = units[1] if len(units) == 2 else None
    if n == 2 and adus:                                               # a house plus an ADU, filed as two units
        out["kind"], out["kitchen"] = adus[0]["kind"] or "attached", True if any(x["kit"] for x in adus) else None
        sp = dict(EMPTY)
        for x in adus:
            _merge(sp, x["sp"])
        if units:
            small = min(units, key=lambda u: (u["beds"] if u["beds"] is not None else 99, u["sqft"] or 1e9))
            _merge(sp, small)
        best = sp
    if best:
        out.update(beds=best["beds"], baths=best["baths"], sqft=best["sqft"], rented_for=best["rent"], rent_is_estimate=best.get("rent_estimated"))
    if n == 2 and len(units) == 2:                                    # the other unit, for callers that think "house + ADU"
        o = next(u for u in units if u is not small)
        out["main"] = {k: o[k] for k in ("beds", "baths", "sqft", "rent")}
    legal = re.search(r"\blegal (?:duplex|triplex|fourplex|two|2|three|3)", text, re.I)
    out["permitted"] = False if False in permit else True if True in permit or legal else None
    if n:                                                             # building size on a 2-4 unit record covers every unit
        out["included_in_sqft"] = out["included_in_beds"] = True
        tot = sum(u["sqft"] or 0 for u in units)
        if units and all(u["sqft"] for u in units) and _pos(facts.get("sqft")) and abs(tot - float(facts["sqft"])) > 0.08 * tot:
            out["included_in_sqft"] = None
    m = re.search(r"\b(?:duplex|triplex|fourplex|two units|both units|legal \w+)\b", text, re.I)
    out["evidence"] = ([f"MLS: {sub.group(0)}"] if sub else [f"MLS: {n_fact} units"] if n_fact else []) + \
        ([_snip(text, *m.span())] if m else []) + ev[:3] + [f"possible: {p}" for p in pot[:2]]
    return out


_UW = r"(?:adus?|cottage|casita|guest house|guest quarters|granny \w+|in-law unit|unit|studio|apartment)"


def _main_house(out, sents, facts, text):
    """Main-house facts, and whether the listed size and bedrooms already count the ADU."""
    main = dict(EMPTY)
    for s in sents:
        ms = [m.span() for m in MAIN.finditer(s)]
        ad = [m.span() for _, rx, _x in TERMS for m in rx.finditer(s)]
        an = []
        for x in sorted(set(ms + [y for y in ad if not any(y[0] < b and a < y[1] for a, b in ms)])):
            if not an or x[0] >= an[-1][1]:
                an.append(x)
        for x, (lead, tail) in zip(an, _segments(s, an)):
            if x in ms:
                _merge(main, _merge(_specs(tail), _specs(lead)))
    if any(v is not None for v in main.values()):
        out["main"] = {k: main[k] for k in ("beds", "baths", "sqft", "rent")}
    tot, adu = _pos(facts.get("sqft")), out["sqft"]
    if re.search(r"\b(?:sqft|square footage|living (?:area|space)|size)\b[^.]{0,40}\b(?:(?:does not|doesn't|not) (?:includ|reflect|count)\w*|exclud\w+)\b[^.]{0,30}\b" + _UW + r"\b"
                 r"|\b" + _UW + r"\b[^.]{0,60}\bnot (?:included|reflected|counted|part of)\b[^.]{0,40}\b(?:sqft|square footage|living (?:area|space)|size)\b", text, re.I):
        out["included_in_sqft"] = False
    elif re.search(r"\bsqft\b[^.]{0,25}\b(?:includes|including|combined)\b[^.]{0,30}\b" + _UW + r"\b|\b(?:total|combined)\b[^.]{0,30}\bsqft\b[^.]{0,30}\b(?:includ\w+|between|across)\b[^.]{0,30}\b(?:both|" + _UW + r")", text, re.I):
        out["included_in_sqft"] = True
    elif tot and main["sqft"]:
        if abs(tot - main["sqft"]) <= 0.02 * tot:
            out["included_in_sqft"] = False
        elif adu and abs(tot - main["sqft"] - adu) <= 0.04 * tot:
            out["included_in_sqft"] = True
    b = _num(facts.get("beds"))
    if b and main["beds"] and out["beds"]:
        out["included_in_beds"] = True if b == main["beds"] + out["beds"] else False if b == main["beds"] else None


# =====================================================================================================
# 6. self test + command line
# =====================================================================================================
# (remarks, facts, expected subset). All wording is made up for these tests.
ADU_CASES = [
    ("Bungalow with a permitted detached 1-bedroom, 1-bath ADU of 480 sq. ft., currently rented for $2,150 per month.", {},
     dict(status="existing", kind="detached", beds=1, baths=1, sqft=480, permitted=True, rented_for=2150, count=1)),
    ("Large flat backyard with room for an ADU (buyer to verify with the city).", {}, dict(status="potential", count=0, rented_for=None)),
    ("Sunny corner lot. ADU potential! Bring your contractor.", {}, dict(status="potential")),
    ("Approved plans for a 750 sq ft ADU convey with the sale.", {}, dict(status="potential", plans="approved", sqft=None)),
    ("The detached two-car garage could be converted into an ADU or workshop.", {}, dict(status="potential")),
    ("There is no ADU on the property.", {}, dict(status="none")),
    ("The HOA does not allow ADUs. Great schools nearby.", {}, dict(status="none")),
    ("Several nearby homes have added ADUs in recent years.", {}, dict(status="none")),
    ("The garage was converted to a studio with kitchenette and full bath in 2019 without permits. Garage conversion rents for $1,400/mo.", {},
     dict(status="existing", kind="garage_conversion", permitted=False, rented_for=1400)),
    ("Downstairs in-law unit has a separate entrance, full kitchen, 2 bedrooms and 1 bath. Unwarranted.", {},
     dict(status="existing", kind="in_law", beds=2, baths=1, kitchen=True)),
    ("Main house is 3 bed/2 bath, 1,400 sqft, plus a 1/1 casita of 520 sqft with its own kitchen.", {"sqft": 1920, "beds": 4},
     dict(status="existing", kind="guest_house", beds=1, baths=1, sqft=520, included_in_sqft=True, included_in_beds=True)),
    ("Main house is 3 bed/2 bath, 1,400 sqft, plus a 1/1 casita of 520 sqft with its own kitchen.", {"sqft": 1400, "beds": 3},
     dict(status="existing", included_in_sqft=False, included_in_beds=False)),
    ("Includes a JADU with efficiency kitchen and a newly built detached 2-bed, 1-bath ADU of 749 sqft.", {},
     dict(status="existing", count=2, beds=2, sqft=749)),
    ("Charming 1928 cottage with coved ceilings and a rose garden.", {}, dict(status="none")),
    ("Behind the home sits a detached cottage with one bedroom, one bath and kitchen, leased at $1,900 a month.", {},
     dict(status="existing", kind="guest_house", beds=1, rented_for=1900)),
    ("Granny flat in the back yard, 400 square feet, not included in the listed square footage.", {"sqft": 1300},
     dict(status="existing", sqft=400, included_in_sqft=False)),
    ("The carriage house offers parking for two cars and attic storage.", {}, dict(status="none")),
    ("Carriage house apartment above the garage with 1 bedroom, bath and full kitchen.", {}, dict(status="existing", beds=1)),
    ("Guest suite on the main floor with walk-in closet.", {}, dict(status="none")),
    ("Private in-law suite with its own exterior entrance and full bath.", {}, dict(status="unclear", kind="in_law")),
    ("The lower level has a separate entrance, kitchenette, bedroom and full bath, perfect for extended family.", {},
     dict(status="existing", kind="in_law", beds=1)),
    ("Lower level with separate entrance and full bath may be ideal for a future ADU.", {}, dict(status="potential")),
    ("Building amenities include a gym, a roof deck and a guest suite for visitors.", {"type": "condo"}, dict(status="none")),
    ("Classic duplex. Unit A is 2 bed/1 bath rented at $2,400/month; Unit B is 1 bed/1 bath rented at $1,850/month.", {"type": "multi"},
     dict(status="existing", kind="duplex_unit", count=1, total_units=2, rented_for=1850)),
    ("Legal triplex: the front unit offers 3 bedrooms and 2 baths, the rear building has more.", {"type": "multi", "details": [
        "Property Subtype: Triplex", "Bedrooms in Unit-1: 3", "Bedrooms in Unit-2: 1", "Bedrooms in Unit-3: 1", "Unit 2 Total Actual Rent: 1600"]},
     dict(status="existing", total_units=3, count=2, permitted=True, beds=1)),
    ("Four 1-bedroom, 1-bathroom units with on-site laundry. Fully occupied fourplex.", {"type": "multi"}, dict(total_units=4, count=3, beds=1)),
    ("Duplex with a large garage; possible ADU conversion adds upside.", {"type": "multi", "details": ["Number of Units: 2"]},
     dict(status="existing", total_units=2, potential_more=True)),
    ("Back house is a studio with bath, currently rented month-to-month at $1,250. Main house has 2 bedrooms.", {},
     dict(status="existing", kind="guest_house", beds=0, rented_for=1250)),
    ("The ADU offers potential for additional rental income and has a private yard.", {}, dict(status="existing")),
    ("The guest house rents nightly for $175 per night on Airbnb.", {}, dict(status="existing", rented_for=None)),
    ("ADU (permits unknown) has 1 bedroom, bath and kitchen.", {}, dict(status="existing", permitted=None, beds=1)),
    ("Detached studio with bath, not currently an approved ADU, used as an art space.", {}, dict(status="unclear", permitted=False)),
    ("Two separate guest houses give everyone privacy.", {}, dict(status="existing", count=2)),
    ("Updated kitchen, private entrance and a balcony.", {"type": "condo"}, dict(status="none")),
    ("Zoned RM-2, which allows for an ADU and a second unit.", {}, dict(status="potential")),
    ("The front unit is rented for $3,100 per month and the back unit brings in $1,700 per month.", {"type": "sfr"},
     dict(status="existing", kind="duplex_unit", count=1, rented_for=1700)),
    ("Quiet street near parks. New roof in 2021.", {}, dict(status="none")),
    ("Quiet street near parks.", {"details": ["AccessoryDwellingUnit"]}, dict(status="existing", kind=None)),
    ("Unfinished attic could serve as a guest suite or in-law unit down the road.", {}, dict(status="potential")),
    ("2,100 SF main home plus a 450+ SF DADU behind it.", {"sqft": 2550}, dict(status="existing", kind="detached", sqft=450, included_in_sqft=True)),
    ("Corner lot allowing up to 3 units and an ADU.", {}, dict(status="potential")),
    ("Walk to Mi Casita for tacos and to the library.", {}, dict(status="none")),
    ("The lower level offers its own entrance, a bedroom and a full bath.", {}, dict(status="unclear", beds=1, baths=1)),
    ("Finished bonus space downstairs has a private entrance. It includes a bathroom and kitchenette.", {}, dict(status="existing", kind="in_law", kitchen=True)),
    ("Sellers added a 640 sqft Hillside ADU in 2022 on the 7,200 sqft lot; currently rented for $24,000 per year.", {}, dict(status="existing", sqft=640, rented_for=2000)),
    (None, {}, dict(status="unclear")),
]
# text -> (line, unit, city, state, zip)
ADDRESS_CASES = [
    ("123 Main St, Oakland, CA 94601", ("123 Main St", None, "Oakland", "CA", "94601")),
    ("123 Main Street Apt 4B, Oakland, California 94601-1234, USA", ("123 Main Street", "4B", "Oakland", "CA", "94601")),
    ("123 e main st #12 san jose ca", ("123 e main st", "12", "san jose", "CA", None)),
    ("123 E Main St San Jose CA 95112", ("123 E Main St", None, "San Jose", "CA", "95112")),
    ("4500 NE 12th Ave, Unit 3, Portland, OR", ("4500 NE 12th Ave", "3", "Portland", "OR", None)),
    ("88 King St PH 2, San Francisco, CA 94107", ("88 King St", "PH2", "San Francisco", "CA", "94107")),
    ("77 Lake Park Ave Oakland CA 94610", ("77 Lake Park Ave", None, "Oakland", "CA", "94610")),
    ("9000 W Highway 71, Austin, TX 78735", ("9000 W Highway 71", None, "Austin", "TX", "78735")),
    ("Check this out: 3 bed 2 bath at 415 Elm Ct, Austin, TX 78704", ("415 Elm Ct", None, "Austin", "TX", "78704")),
    ("37-12 75th St, Jackson Heights, NY 11372", ("37-12 75th St", None, "Jackson Heights", "NY", "11372")),
    ("123 Main St 94601", ("123 Main St", None, None, None, "94601")),
    ("12 Oak Ln 3, Reno, NV", ("12 Oak Ln", "3", "Reno", "NV", None)),
]
# link -> (kind, line, unit, city, state, zip, property id)
URL_CASES = [
    ("https://www.zillow.com/homedetails/123-Main-St-Oakland-CA-94601/24777001_zpid/?utm=x", ("zillow_url", "123 Main St", None, "Oakland", "CA", "94601", None)),
    ("https://www.zillow.com/homedetails/300-E-Oak-St-APT-829-San-Jose-CA-95112/24777001_zpid/", ("zillow_url", "300 E Oak St", "829", "San Jose", "CA", "95112", None)),
    ("https://www.zillow.com/homedetails/300-Oak-St-7-San-Jose-CA-95112/24777001_zpid/", ("zillow_url", "300 Oak St", "7", "San Jose", "CA", "95112", None)),
    ("https://www.redfin.com/CA/San-Jose/300-E-Oak-St-95112/unit-829/home/1234567", ("redfin_url", "300 E Oak St", "829", "San Jose", "CA", "95112", None)),
    ("redfin.com/OR/Portland/4500-NE-12th-Ave-97211/home/1234567", ("redfin_url", "4500 NE 12th Ave", None, "Portland", "OR", "97211", None)),
    ("https://www.realtor.com/realestateandhomes-detail/300-Oak-St-Apt-829_Oakland_CA_94607_M11111-22222?from=srp", ("realtor_url", "300 Oak St", "829", "Oakland", "CA", "94607", "1111122222")),
    ("https://www.trulia.com/home/123-main-st-oakland-ca-94601-24777001", ("trulia_url", "123 main st", None, "oakland", "CA", "94601", None)),
    ("https://www.compass.com/listing/123-main-street-oakland-ca-94601/1234567890123456/", ("compass_url", "123 main street", None, "oakland", "CA", "94601", None)),
    ("https://www.example-broker.com/homes/ca/oakland/123-main-st/lid-P00800000", ("other_url", "123 main st", None, "oakland", "CA", None, None)),
    ("Look at this home I found! 123 Main St, Oakland, CA 94601 https://www.zillow.com/homedetails/24777001_zpid/", ("share_text", "123 Main St", None, "Oakland", "CA", "94601", None)),
]
ERROR_CASES = [("", "no_input"), ("hello there", "bad_address"), ("123 Main St", "need_city"),
               ("https://www.zillow.com/oakland-ca/", "url_no_address"), ("https://www.zillow.com/homedetails/24777001_zpid/", "url_no_address")]


def _w(line, unit=None, city="Oakland", state="CA", zip="94601", loose=False):
    return {"line": line, "unit": unit, "city": city, "state": state, "zip": zip, "loose": loose}


def _c(line, unit=None, city="Oakland", state="CA", zip="94601"):
    return {"line_nounit": line, "unit": unit, "city": city, "state": state, "zip": zip}


MATCH_CASES = [
    (_w("123 Main Street"), _c("123 Main St"), "yes"), (_w("123 Main St"), _c("125 Main St"), "no"),
    (_w("123 Main St"), _c("123 Main Ave"), "no"), (_w("123 E Main St"), _c("123 W Main St"), "no"),
    (_w("123 E Main St"), _c("123 East Main Street"), "yes"), (_w("123 Main St E"), _c("123 E Main St"), "yes"),
    (_w("123 Main St", "4"), _c("123 Main St", "Apt 4"), "yes"), (_w("123 Main St", "4"), _c("123 Main St", "5"), "unit"),
    (_w("123 Main St"), _c("123 Main St", "5"), "unit"), (_w("123 Main St"), _c("123 Main St", zip="90210"), "no"),
    (_w("123 Main St", zip=None), _c("123 Main St", city="Alameda"), "no"), (_w("123 Main St"), _c("123 Main St", city="Alameda"), "yes"),
    (_w("1236 Main St"), _c("1234-1238 Main St"), "yes"), (_w("1235 Main St"), _c("1234-1238 Main St"), "no"),
    (_w("123 First St"), _c("123 1st St"), "yes"), (_w("123 Main St", "04"), _c("123 Main St", "Unit 4"), "yes"),
    (_w("123 Broadway Oakland", city=None, loose=True), _c("123 Broadway"), "yes"),
    (_w("123A Main St"), _c("123 Main St"), "no"), (_w("123 Saint Marys Ave"), _c("123 St. Mary's Ave"), "yes"),
]


def selftest():
    bad = tot = 0

    def check(group, i, got, want):
        nonlocal bad, tot
        tot += 1
        if got != want:
            bad += 1
            print(f"FAIL {group} #{i}: got {got!r}, wanted {want!r}")
    for i, (txt, facts, want) in enumerate(ADU_CASES, 1):
        r = detect_adu(txt, facts)
        check("adu", i, {k: r[k] for k in want}, want)
        assert set(r) >= {"status", "kind", "count", "sqft", "beds", "baths", "permitted", "rented_for", "included_in_sqft", "evidence", "confidence"}
    for i, (txt, want) in enumerate(ADDRESS_CASES, 1):
        r = parse_address(txt) or {}
        check("address", i, tuple(r.get(k) for k in ("line", "unit", "city", "state", "zip")), want)
    for i, (txt, want) in enumerate(URL_CASES, 1):
        k, r, pid, _ = parse_input(txt)
        check("link", i, (k, *(r[x] for x in ("line", "unit", "city", "state", "zip")), pid), want)
    for i, (txt, want) in enumerate(ERROR_CASES, 1):
        try:
            parse_input(txt)
            got = "no error"
        except ResolveError as e:
            got = str(e)
        check("error", i, got, want)
    for i, (a, b, want) in enumerate(MATCH_CASES, 1):
        check("match", i, match_address(a, b)[0], want)
    print(f"selftest: {tot - bad}/{tot} passed ({len(ADU_CASES)} ADU phrases)")
    return 1 if bad else 0


def main(argv):
    if "--selftest" in argv:
        return selftest()
    show, out_path = "--show" in argv, None
    if show and os.environ.get("GITHUB_ACTIONS"):
        print("--show is disabled on GitHub Actions (public log)")
        return 2
    args = [a for a in argv if a != "--show"]
    if "--out" in args:
        i = args.index("--out")
        if i + 1 >= len(args):
            print("--out needs a file name")
            return 2
        out_path = args[i + 1]
        del args[i:i + 2]
    text = " ".join(args) or os.environ.get("ADDRESS_INPUT", "")
    try:
        r, code = resolve(text), 0
        line = f"ok kind={r['input_kind']} type={r['type']} status={r['status']} adu={r['adu']['status']} sources={json.dumps(r['sources'])}"
    except ResolveError as e:
        r, code, line = e.to_dict(), 1, f"error {e}"
    except Exception as e:                                           # a traceback could carry the address
        r, code, line = {"error": "internal", "message": "Something went wrong while reading that home."}, 1, f"error internal {type(e).__name__}"
    if out_path:
        with open(out_path, "w") as f:
            json.dump(r, f, indent=1)
    print(json.dumps(r, indent=1) if show else line)
    return code


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
