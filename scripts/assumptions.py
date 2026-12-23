"""Local cost, financing, growth and rent-rule assumptions for one US home.

    local_assumptions(subject, value, cache_dir) -> {name: {value, low, high, source, asof, note, ...}}

subject: state, county, zip, city, type, year_built, sqft, hoa_month, tax_annual, assessed_value, units
         (units = number of dwellings, or a list of dicts such as {"kind": "adu", "year_built": 2019}).
         Optional: fire_zone (bool), separately_metered (bool), and
         adu = {"status": "existing", "count": 1, "sqft": .., "included_in_sqft": bool, "year_built": ..},
         which adds dwellings after the main home when `units` counts only the main building.
value:   expected purchase price in dollars.

Rates are fractions. Names ending _month are dollars a month, _annual dollars a year.
Live inputs (FRED mortgage, rent CPI, house prices, vacancy; BOE tax rates) are cached in cache_dir and
fall back to the last cached copy, then to the snapshots below, so a blocked fetch never breaks a run.
Notes begin with "Assumption:" when the number is a judgement rather than a sourced figure.
Standard library only. Looked up 2026-12-22.
"""
import csv
import datetime as dt
import io
import json
import re
import time
import urllib.parse
import urllib.request
from pathlib import Path

LOOKED_UP = "2026-12-22"
FRED = "https://fred.stlouisfed.org/graph/fredgraph.csv?id="
BOE = "https://www.boe.ca.gov/dataportal/api/odata/Property_Tax_Allocations"
BOE_PAGE = "https://www.boe.ca.gov/dataportal/dataset.htm?url=PropTaxGenPropTaxLevies"
TF = "https://taxfoundation.org/wp-content/uploads/2026/05/TaxFoundation_FactsFigures26-5-28.pdf"
HVS = "https://www.census.gov/housing/hvs/data/rates.html"
NERD = "https://www.nerdwallet.com/insurance/homeowners/learn/average-homeowners-insurance-cost"
INSCOM = "https://www.wsbtv.com/news/states-where-home/SBMRGI3APEZ3DKUMEUYNFIQIDQ/"
III = "https://www.iii.org/article/coverage-for-renting-out-your-home"
NAHB = "https://eyeonhousing.org/2026/11/older-homes-face-higher-maintenance-and-repair-burdens/"
MAINT = "https://belonghome.com/blog/rental-property-maintenance-costs"
FNF = "https://page.fnf.com/rs/393-REY-847/images/Who%20Pays%20What%20-%20California%20Transfer%20Tax%20and%20Fees%20%28rev%2001062026%29.pdf"
AG = "https://oag.ca.gov/rentcaps"
SF1482 = "https://www.sf.gov/information/california-tenant-protection-act-2019"
SFSFH = "https://www.sf.gov/information--partial-exemption-certain-single-family-homes-and-condominiums-under-costa-hawkins"
KQED = "https://www.kqed.org/news/12108346/rent-control-makes-moderate-gains-across-the-bay-area-in-early-voting-returns"
FHFA = "https://www.fhfa.gov/document/d/cll/fullcountyloanlimitlist2027_hera-based_final_flat.pdf"

SF_AREA = {"Alameda", "Contra Costa", "Marin", "San Francisco", "San Mateo"}   # BLS / AB 1482 area
BAY = SF_AREA | {"Santa Clara", "Santa Cruz", "Napa", "Solano", "Sonoma"}

# BOE Table 14, fiscal 2025-26: average ad valorem rate, % (1% + voter-approved debt). No flat parcel taxes.
CA_TAX = {
    'Alameda': 1.23, 'Alpine': 1.03, 'Amador': 1.012, 'Butte': 1.141, 'Calaveras': 1.061, 'Colusa': 1.122, 'Contra Costa': 1.153,
    'Del Norte': 1.053, 'El Dorado': 1.071, 'Fresno': 1.221, 'Glenn': 1.102, 'Humboldt': 1.119, 'Imperial': 1.169, 'Inyo': 1.108,
    'Kern': 1.254, 'Kings': 1.078, 'Lake': 1.107, 'Lassen': 1.022, 'Los Angeles': 1.183, 'Madera': 1.115, 'Marin': 1.145,
    'Mariposa': 1.037, 'Mendocino': 1.16, 'Merced': 1.097, 'Modoc': 1.0, 'Mono': 1.125, 'Monterey': 1.132, 'Napa': 1.116,
    'Nevada': 1.052, 'Orange': 1.069, 'Placer': 1.06, 'Plumas': 1.063, 'Riverside': 1.172, 'Sacramento': 1.151, 'San Benito': 1.205,
    'San Bernardino': 1.147, 'San Diego': 1.187, 'San Francisco': 1.182, 'San Joaquin': 1.135, 'San Luis Obispo': 1.097,
    'San Mateo': 1.123, 'Santa Barbara': 1.072, 'Santa Clara': 1.205, 'Santa Cruz': 1.138, 'Shasta': 1.106, 'Sierra': 1.0,
    'Siskiyou': 1.041, 'Solano': 1.165, 'Sonoma': 1.146, 'Stanislaus': 1.129, 'Sutter': 1.087, 'Tehama': 1.055, 'Trinity': 1.028,
    'Tulare': 1.103, 'Tuolumne': 1.069, 'Ventura': 1.119, 'Yolo': 1.113, 'Yuba': 1.089}
CA_FIPS = {c: f"06{2 * i + 1:03d}" for i, c in enumerate(sorted(CA_TAX))}   # odd numbers in alphabetical order

# state: (effective tax % on owner-occupied value 2024, homeowners premium at $400k dwelling, rental vacancy % latest 4q, 5-yr mean)
STATES = {
    'AL': (.37, 4285, 9.6, 9.3), 'AK': (.94, 1385, 6.0, 5.2), 'AZ': (.48, 3415, 8.8, 8.0), 'AR': (.56, 4955, 9.8, 10.3),
    'CA': (.70, 1820, 4.8, 4.5), 'CO': (.50, 3910, 7.6, 5.4), 'CT': (1.54, 2135, 4.1, 3.8), 'DE': (.54, 1365, 5.6, 4.3),
    'DC': (.60, 1645, 10.4, 8.0), 'FL': (.78, 2845, 9.4, 9.0), 'GA': (.79, 3225, 6.7, 7.4), 'HI': (.29, 900, 8.7, 8.1),
    'ID': (.50, 2195, 5.3, 5.1), 'IL': (1.88, 3240, 5.8, 6.6), 'IN': (.76, 2985, 8.2, 9.3), 'IA': (1.33, 3765, 8.2, 8.0),
    'KS': (1.21, 5455, 6.8, 7.1), 'KY': (.74, 3795, 6.0, 5.5), 'LA': (.55, 2020, 11.9, 9.4), 'ME': (.98, 1525, 3.5, 3.1),
    'MD': (.92, 2375, 5.0, 5.9), 'MA': (1.00, 1645, 4.6, 3.3), 'MI': (1.19, 2415, 7.4, 6.9), 'MN': (1.00, 3615, 5.3, 6.0),
    'MS': (.58, 4445, 9.6, 8.4), 'MO': (.89, 3805, 9.1, 8.2), 'MT': (.61, 3765, 6.4, 4.8), 'NE': (1.44, 6015, 6.8, 5.6),
    'NV': (.50, 1635, 6.9, 6.9), 'NH': (1.50, 1500, 4.9, 4.4), 'NJ': (1.88, 1480, 5.5, 4.1), 'NM': (.63, 2800, 7.5, 6.5),
    'NY': (1.30, 1710, 6.1, 5.2), 'NC': (.66, 3025, 8.1, 7.0), 'ND': (.92, 3510, 6.7, 8.6), 'OH': (1.36, 2080, 6.8, 5.8),
    'OK': (.79, 7255, 7.6, 8.1), 'OR': (.81, 1705, 6.3, 6.1), 'PA': (1.26, 1720, 6.9, 6.4), 'RI': (1.12, 2230, 4.8, 3.9),
    'SC': (.49, 3205, 11.5, 9.9), 'SD': (1.00, 3965, 6.5, 6.7), 'TN': (.52, 4220, 8.5, 8.0), 'TX': (1.40, 4915, 11.9, 9.8),
    'UT': (.48, 1810, 6.5, 5.7), 'VT': (1.51, 1170, 3.8, 3.6), 'VA': (.78, 2265, 6.5, 5.6), 'WA': (.75, 1880, 5.8, 5.4),
    'WV': (.51, 2465, 8.8, 8.4), 'WI': (1.32, 2175, 6.4, 5.4), 'WY': (.53, 1805, 6.5, 6.1)}
# Insurance.com 2026 premiums at $300k dwelling, where published. They disagree sharply with NerdWallet in FL and LA.
INS_ALT = {'FL': 8471, 'NE': 5513, 'CO': 5511, 'OK': 5378, 'KS': 5289, 'LA': 5185, 'TX': 4582, 'KY': 4471, 'NC': 3799,
           'MO': 3783, 'NM': 3497, 'MN': 3333, 'MD': 2242, 'MA': 2112, 'HI': 738}
# Landlords lose homestead caps/classes, so owner-occupied averages understate their bill. Multipliers are judgement.
NON_HOMESTEAD = {'SC': 2.2, 'AL': 2.0, 'WV': 2.0, 'IN': 1.6, 'MS': 1.5, 'MI': 1.35, 'FL': 1.3, 'LA': 1.2, 'TX': 1.15, 'GA': 1.1}
RESET = {'FL', 'MI', 'SC', 'TX'}          # assessment limits that end when the home is sold
NO_RESET = {'OR', 'NY'}                   # limits stay with the property (Oregon; New York City)
VACANCY_MSA = {**{c: (4.8, "San Francisco-Oakland metro, first three quarters of 2026: 5.5, 4.2, 4.6") for c in SF_AREA},
               **{c: (1.3, "San Jose metro, first three quarters of 2026: 1.7, 0.5, 1.8 (each ±1-2 points)") for c in ("Santa Clara", "San Benito")},
               'Sacramento': (4.9, "Sacramento metro, first three quarters of 2026"),
               'Los Angeles': (4.8, "Los Angeles metro, first three quarters of 2026"),
               'San Diego': (4.7, "San Diego metro, first three quarters of 2026")}

# 2027 one-unit conforming limits (FHFA). Counties not listed: baseline is used and the note says so.
LOAN_BASE = 855_400
LOAN_LIMIT = {**{c: 1_283_100 for c in SF_AREA | {"Santa Clara", "San Benito", "Santa Cruz", "Los Angeles", "Orange"}},
              'San Diego': 1_143_100, 'Napa': 1_017_750, 'Monterey': 1_006_250, 'Sonoma': 897_000,
              'Solano': 855_400, 'Sacramento': 855_400, 'San Joaquin': 855_400}

# Used only when FRED cannot be reached and nothing is cached.
SNAPSHOT = {'MORTGAGE30US': ("2026-12-17", 7.15),
            'rent_sf': ("2026-11-01", {10: .0288, 20: .0354, 30: .0378}), 'rent_us': ("2026-11-01", {10: .0414, 20: .0347, 30: .0345}),
            'hpi': {'06081': ("2025-01-01", {10: .0408, 20: .0287, 30: .0539}), '06085': ("2025-01-01", {10: .0507, 20: .0326, 30: .0571}),
                    '06001': ("2025-01-01", {10: .0495, 20: .0271, 30: .0544}), '06075': ("2025-01-01", {10: .0295, 20: .0265, 30: .0554}),
                    '06013': ("2025-01-01", {10: .0551, 20: .0177, 30: .0487}), '06041': ("2025-01-01", {10: .0378, 20: .0216, 30: .0459}),
                    '06087': ("2025-01-01", {10: .0486, 20: .0212, 30: .0498}), '06055': ("2025-01-01", {10: .0501, 20: .0178, 30: .0491}),
                    '06095': ("2025-01-01", {10: .0582, 20: .0131, 30: .0443}), '06097': ("2025-01-01", {10: .0483, 20: .0176, 30: .0467}),
                    'CA': ("2026-07-01", {10: .0555, 20: .0206, 30: .0540})}}

CPI_LONG_RUN = 0.0275   # assumption, used to turn "60% of CPI" formulas into a long-run cap
AB1482_CPI = {"Los Angeles": .087, "Orange": .087, "Riverside": .081, "San Bernardino": .081, "San Diego": .082, **{c: .088 for c in SF_AREA}}

# City: (built on/before, min units, cap now, long-run cap, rule, period). Source: CA Attorney General chart unless noted.
C = CPI_LONG_RUN
LOCAL_CAPS = {
    "San Francisco": ("1979-06-13", 1, .016, .60 * C, "60% of Bay Area CPI; 1.6% now, 2.3% from 2027-03-01", "2026-03-01 to 2027-02-28"),
    "Oakland": ("1982-12-31", 1, .023, .60 * C, "60% of CPI, at most 3%", "2026-08-01 to 2027-07-31"),
    "Berkeley": ("1980-06-30", 1, .010, .65 * C, "65% of CPI; 1.0% in 2026, 2.5% in 2027; no increase in the first two years of a tenancy", "2026"),
    "San Jose": ("1979-09-07", 3, .05, .05, "flat 5%, buildings of 3 or more units", "every 12 months"),
    "East Palo Alto": ("1988-01-01", 1, .02, .80 * C, "80% of CPI, at most 10%", "2026-07-01 to 2027-06-30"),
    "Mountain View": ("1995-02-01", 3, .025, C, "100% of CPI, between 2% and 5%", "2026-09-01 to 2027-08-31"),
    "Hayward": ("1979-07-01", 1, .05, .05, "up to 5%", "every 12 months"),
    "Alameda": ("1995-02-01", 1, .027, .70 * C, "70% of CPI, between 1% and 5%", "2026-09-01 to 2027-08-31"),
    "San Leandro": ("1995-02-01", 1, .03, .65 * C, "65% of CPI, at most 3%; the AG chart shows 3.3% of the 2025-07-01 rent for the start-up period", "2027-01-01 to 2027-06-30"),
    "Richmond": ("1995-02-01", 1, .015, .60 * C, "60% of CPI, at most 3%", "2026-09-01 to 2027-08-31"),
    "Antioch": ("1995-02-01", 1, None, .60 * C, "60% of CPI, at most 3%; recalculated every 1-2 months", "check city"),
    "Concord": ("1995-02-01", 1, .05, .05, "up to 5%", "every 12 months"),
    "San Pablo": ("1995-02-01", 1, None, .60 * C, "Measure S (Nov 2026): lower of 3% or 60% of CPI. Led with 59% in early returns; certified result not found", "check city"),
    "Larkspur": ("1995-02-01", 1, .07, .07, "5% + CPI, at most 7%", "recalculated monthly"),
    "Sacramento": ("1995-02-01", 1, .086, .05 + C, "5% + CPI, at most 10%", "2026-07-01 to 2027-06-30"),
    "Salinas": ("1995-02-01", 1, None, .75 * C, "75% of CPI, at most 2.75%; repeal was on the Nov 2026 ballot, result not checked", "check city"),
    "Los Angeles": ("1978-10-01", 1, .03, .03, "CPI, between 3% and 8% per the AG chart; amended Feb 2026", "2026-07-01 to 2027-06-30"),
    "Santa Monica": ("1979-04-10", 1, .026, .75 * C, "75% of CPI, at most 3%", "2026-09-01 to 2027-08-31"),
    "West Hollywood": ("1979-07-01", 1, .0225, .75 * C, "75% of CPI, at most 3%", "2025-09-01 to 2026-08-31 (newer rate not found)"),
    "Culver City": ("1995-02-01", 1, None, C, "CPI, between 2% and 5%", "check city"),
    "Pasadena": ("1995-02-01", 1, .0225, .75 * C, "75% of CPI", "2025-10-01 to 2026-09-30 (newer rate not found)"),
    "Beverly Hills": ("1995-02-01", 1, .036, .03, "greater of 3% or CPI", "2026-07-01 to 2027-06-30"),
    "Santa Ana": ("1995-02-01", 1, .0287, .80 * C, "80% of CPI, at most 3%", "2026-09-01 to 2027-08-31"),
}
CITY_NOTES = {
    "Redwood City": ("No local cap: Measure E was being rejected (56% no) in early returns on 2026-11-04. A certified result was not found.", KQED),
    "Menlo Park": ("No local cap; the state cap applies. The city requires 3-4 months of relocation pay for qualifying tenants on no-fault evictions, "
                   "and its May 2026 Anti-Displacement Plan proposes more protections.",
                   "https://www.menlopark.gov/Government/Departments/Community-Development/Housing/Rentertenant-resources/Rent-limits-and-just-cause-eviction-protections"),
    "Berkeley": ("Measure X (Nov 2026) was leading with 67% yes; it would limit a year's total increase to 10%. Certified result not found.", KQED),
    "San Francisco": ("The Rent Board posted notice on 2026-11-09 of pending legislation on rent increase limits.", "https://www.sf.gov/rentboard")}


# ---------- fetch + cache ----------
def _get(url, name, cache_dir, max_age_h=20):
    """Text from cache if fresh, else the network, else a stale cache, else None."""
    f = Path(cache_dir) / f"assump_{name}" if cache_dir else None
    if f and f.exists() and time.time() - f.stat().st_mtime < max_age_h * 3600:
        return f.read_text()
    for attempt in range(2):
        try:
            with urllib.request.urlopen(url, timeout=25) as r:      # FRED accepts python's default User-Agent
                t = r.read().decode("utf-8", "replace")
            if t.lstrip().startswith("<"):
                raise ValueError("HTML instead of data")
            if f:
                f.parent.mkdir(parents=True, exist_ok=True)
                f.write_text(t)
            return t
        except Exception:
            time.sleep(1 + attempt)
    return f.read_text() if f and f.exists() else None


def _fred(series, cache_dir):
    t = _get(FRED + series, series + ".csv", cache_dir)
    out = []
    for row in list(csv.reader(io.StringIO(t or "")))[1:]:
        try:
            out.append((dt.date.fromisoformat(row[0]), float(row[1])))
        except (ValueError, IndexError):
            pass                                                   # blank months
    return out


def _cagr(obs, years):
    end, v1 = obs[-1]
    try:
        start = end.replace(year=end.year - years)
    except ValueError:
        start = end.replace(year=end.year - years, day=28)
    past = [o for o in obs if o[0] <= start]
    if not past:
        return None
    d0, v0 = past[-1]
    return (v1 / v0) ** (365.25 / (end - d0).days) - 1


def _growth(series, snap, cache_dir):
    """(asof, {10:..,20:..,30:..}, live?)"""
    obs = _fred(series, cache_dir)
    if obs:
        g = {y: _cagr(obs, y) for y in (10, 20, 30)}
        if all(v is not None for v in g.values()):
            return obs[-1][0].isoformat(), g, True
    return (snap[0], snap[1], False) if snap else None


def _ca_rates(cache_dir):
    q = urllib.parse.urlencode({"$orderby": "AssessmentYearFrom desc", "$top": "58"}, quote_via=urllib.parse.quote)
    try:
        rows = json.loads(_get(BOE + "?" + q, "boe14.json", cache_dir, max_age_h=24 * 30))["value"]
        y = max(r["AssessmentYearFrom"] for r in rows)
        d = {r["County"]: float(r["AverageTaxRate"]) for r in rows if r["AssessmentYearFrom"] == y}
        if len(d) == 58 and all(.9 < v < 1.6 for v in d.values()):
            return d, f"FY {y}-{(y + 1) % 100:02d}"
    except Exception:
        pass
    return CA_TAX, "FY 2025-26"


# ---------- helpers ----------
def _e(value, low, high, source, asof, note, **extra):
    r = lambda x: round(x, 6) if isinstance(x, float) else x
    return {"value": r(value), "low": r(low), "high": r(high), "source": source, "asof": asof, "note": note, **extra}


def _f(x):
    try:
        x = float(x)
        return x if x == x else None
    except (TypeError, ValueError):
        return None


def _pct(x):
    return f"{100 * x:.1f}%"


def _shape(subject):
    """(dwellings, number of ADUs, property class, per-dwelling details with the ADUs last)."""
    u, t = subject.get("units"), str(subject.get("type") or "").lower()
    lst = [x for x in u if isinstance(x, dict)] if isinstance(u, (list, tuple)) else []
    n = len(lst) or int(_f(u) or 0)
    words = " ".join(str(v) for x in lst for v in x.values() if isinstance(v, str)).lower()
    adu = bool(re.search(r"\badu\b|accessory|in-law|cottage|granny|guest house", words + " " + t))
    if not n:
        n = next((k for w, k in (("duplex", 2), ("triplex", 3), ("fourplex", 4), ("quadplex", 4)) if w in t), 0) or (4 if "multi" in t else 1)
    a = subject.get("adu") if isinstance(subject.get("adu"), dict) else {}
    if a.get("status") == "existing" and not lst and not (n > 1 and "adu" not in t):
        k = max(1, int(_f(a.get("count")) or 1))
        lst = [{"name": "Main home", "year_built": subject.get("year_built")}] + \
              [{"name": "ADU" if k == 1 else f"ADU {i + 1}", "kind": "adu", "year_built": a.get("year_built")} for i in range(k)]
        n, adu = 1 + k, k
    n = max(n, 2 if adu else 1)
    condo = bool(re.search(r"condo|apartment|co-?op|\btic\b|loft", t)) and n == 1
    town = "town" in t and n == 1
    return n, int(adu), ("condo" if condo else "townhouse" if town else "sfh" if n == 1 or adu else "multi"), lst


def _transfer(city, county, v):
    """(city transfer tax as a fraction of price, custom) from Fidelity's Jan 2026 table. The rate applies to the whole price."""
    def tier(steps):
        return next(r for top, r in steps if v <= top)
    inf = float("inf")
    if city == "San Francisco":   # combined city and county, seller pays; the $1.10 county tax is not added on top
        return tier([(250_000, .005), (999_999, .0068), (4_999_999, .0075), (9_999_999, .0225), (24_999_999, .055), (inf, .06)]), "seller"
    split = {"Oakland": lambda: tier([(300_000, .010), (2e6, .015), (5e6, .0175), (inf, .025)]),
             "Berkeley": lambda: tier([(1.7e6, .015), (inf, .025)]), "Alameda": lambda: .012, "Albany": lambda: .015,
             "Emeryville": lambda: tier([(999_999, .012), (2e6, .015), (inf, .025)]), "Hayward": lambda: .0085, "Piedmont": lambda: .013,
             "San Leandro": lambda: .011, "El Cerrito": lambda: .012,
             "Richmond": lambda: tier([(999_999, .007), (2_999_999, .0125), (9_999_999, .025), (inf, .03)]),
             "San Mateo": lambda: tier([(1e7, .005), (inf, .015)]), "Hillsborough": lambda: .0003, "Mountain View": lambda: .0033,
             "Palo Alto": lambda: .0033, "Sacramento": lambda: .00275,
             "San Jose": lambda: .0033 + tier([(2_299_999, 0), (5e6, .0075), (1e7, .01), (inf, .015)])}
    if city in split:
        return split[city](), "split"
    seller = {"San Rafael": .002, "Petaluma": .002, "Santa Rosa": .002, "Vallejo": .0033, "Woodland": .0011, "Riverside": .0011,
              "Pomona": .0022, "Redondo Beach": .0022,
              "Los Angeles": .0045 + tier([(5_300_000, 0), (10_599_999, .04), (inf, .055)])}
    return seller.get(city, 0.0), "seller"


def _rent_rules(state, county, city, year, n, adu, kind, lst):
    """Per-dwelling rent caps. `year` = year the main building was built."""
    today = dt.date.today()
    rules, units = [], []
    for k in range(n):
        d = lst[k] if k < len(lst) else {}
        is_adu = bool(re.search(r"adu|accessory|in-law|cottage|granny|guest", " ".join(str(x) for x in d.values() if isinstance(x, str)).lower())) \
            if d else bool(adu and k == n - 1)
        units.append({"unit": d.get("name") or ("ADU" if is_adu else "Home" if n == 1 else f"Unit {k + 1}"), "adu": is_adu,
                      "built": _f(d.get("year_built")) or (None if is_adu else year)})
    if state in ("OR", "WA"):
        src = {"OR": "https://www.oregon.gov/das/oea/Pages/Rent-Stabilization.aspx", "WA": "https://content.govdelivery.com/accounts/WADOC/bulletins/420afb7"}[state]
        for u in units:
            u.update(cap=.0975, cap_now=.10, why="Statewide 7% + CPI, at most 10%; newer buildings can be exempt")
        rules.append({"name": f"{state} statewide rent cap", "applies": "likely", "cap_now": .10, "formula": "7% + CPI, at most 10% (2027: 10%)", "source": src})
        return units, rules
    if state != "CA":
        for u in units:
            u.update(cap=None, cap_now=None, why="No statewide cap modelled; check for a local ordinance (e.g. parts of NJ, NY, MD, MN, DC)")
        return units, rules

    separate = n == 1                    # can be sold on its own: Costa-Hawkins and the AB 1482 single-family exemption
    state_now = AB1482_CPI.get(county, .086)
    local = LOCAL_CAPS.get(city)
    for u in units:
        b = u["built"]
        why, cap, now = [], None, None
        # Statewide. 15-year rolling exemption uses the certificate of occupancy; the build year stands in for it.
        if b and today.year - b < 15:
            why.append(f"state cap: exempt until about {int(b) + 15} (under 15 years old)")
        elif separate:
            why.append("state cap: exempt only if the owner is not a corporation/REIT and the lease carries the statutory notice")
        elif u["adu"] and not b:
            cap, now = .05 + C, state_now
            why.append("state cap assumed; exempt if the ADU is under 15 years old (build year unknown)")
        else:
            cap, now = .05 + C, state_now
            why.append("state cap applies" + (": a second dwelling on the lot removes the single-family exemption" if adu else ""))
        if local:
            cutoff, min_units, l_now, l_long, rule, period = local
            if separate:
                why.append(f"{city} cap: single homes and condos are exempt by state law (Costa-Hawkins) for tenancies after 1995")
            elif n < min_units:
                why.append(f"{city} cap: covers buildings of {min_units}+ units only")
            elif u["adu"] and not b:
                why.append(f"{city} cap: ADU assumed newer than the cutoff, so exempt; confirm its age and permits")
            elif b and b > int(cutoff[:4]):
                why.append(f"{city} cap: built after {cutoff}, exempt" + ("; some San Francisco ADUs were permitted on condition of rent control, so check the permit" if u["adu"] and city == "San Francisco" else ""))
            elif not b:
                cap, now = l_long, l_now
                why.append(f"{city} cap assumed (build year unknown): {rule}")
            else:
                cap, now = min(l_long, cap) if cap else l_long, min(l_now, now) if l_now and now else l_now
                why.append(f"{city} cap applies: {rule}")
        u.update(cap=round(cap, 5) if cap else None, cap_now=now, why="; ".join(why))
    anycap = any(u["cap"] for u in units)
    rules.append({"name": "California AB 1482", "applies": "yes" if anycap else "exempt if conditions are met", "cap_now": state_now,
                  "formula": "5% + CPI, at most 10%, increases from 2026-08-01 to 2027-07-31; expires 2030-01-01 unless extended",
                  "exemptions": "under 15 years old; separately sellable home or condo with a non-corporate owner AND notice in the lease; owner-occupied duplex",
                  "source": AG, "source2": SF1482})
    if local:
        rules.append({"name": f"{city} rent ordinance", "applies": "yes" if any(u["cap"] and u["cap"] < .05 + C for u in units) else "no",
                      "cap_now": local[2], "formula": local[4], "period": local[5], "built_on_or_before": local[0], "source": AG})
    if city in CITY_NOTES:
        rules.append({"name": f"{city}: also note", "applies": "info", "formula": CITY_NOTES[city][0], "source": CITY_NOTES[city][1]})
    if adu and city == "San Francisco":
        rules.append({"name": "San Francisco house with a second unit", "applies": "yes", "source": SFSFH,
                      "formula": "Counts as a two-unit building, so the single-family exemption is lost (unless both are rented together where the second unit is unpermitted)"})
    return units, rules


# ---------- main ----------
def local_assumptions(subject, value, cache_dir=None):
    s = subject or {}
    value = float(value)
    state = str(s.get("state") or "CA").strip().upper()
    county = re.sub(r"\s+county$", "", str(s.get("county") or "").strip(), flags=re.I).title()
    city = str(s.get("city") or "").strip().title()
    if city == "San Francisco" and not county:
        county = city
    n, adu, kind, lst = _shape(s)
    this_year = dt.date.today().year
    year = _f(s.get("year_built"))
    age = max(0, this_year - year) if year else 50
    sqft = _f(s.get("sqft")) or 1500.0
    a_ = s.get("adu") if isinstance(s.get("adu"), dict) else {}
    if a_.get("status") == "existing" and a_.get("included_in_sqft") is False:      # insure and repair the ADU too
        sqft += (_f(a_.get("sqft")) or 0) * max(1, int(_f(a_.get("count")) or 1))
    tax_annual, assessed = _f(s.get("tax_annual")), _f(s.get("assessed_value"))
    ca, bay = state == "CA", state == "CA" and county in BAY
    t_eff, ins400, vac_now, vac_5y = STATES.get(state, (.90, 2490, 7.3, 7.0))
    A = {}

    # --- property tax at purchase ---
    if ca:
        rates, fy = _ca_rates(cache_dir)
        known = county in rates
        r = (rates[county] if known else 1.15) / 100
        A["property_tax_rate"] = _e(r, max(.01, r - .0008), r + .0012, BOE_PAGE, fy,
            f"{county or 'California'} average: 1% plus voter-approved bonds, on the purchase price (Prop 13 reassessment at sale). "
            "The exact rate depends on the tax rate area; flat parcel taxes are separate." + ("" if known else " County not recognised, statewide-style 1.15% assumed."))
        resid = tax_annual - r * assessed if tax_annual and assessed else None
        if resid is not None and -.0015 * assessed <= resid <= 8000:
            fx = max(200.0, resid)
            A["property_tax_fixed"] = _e(round(fx), round(max(0, fx - 600)), round(fx + 900), "Subject's own tax bill", fy,
                f"Bill ${tax_annual:,.0f} less {100 * r:.3f}% of assessed ${assessed:,.0f}: the parcel taxes and district charges that do not change at sale. Approximate, because the county average rate is used.")
        else:
            fx = 1200 if bay else 500
            if city == "Piedmont":
                fx = 4400
            A["property_tax_fixed"] = _e(fx, fx * .3, fx * 2.8, "https://edsource.org/2026/wccusd-measure-v-passes/770415", LOOKED_UP,
                "Assumption: flat parcel taxes and district charges. Published examples run from about $250 a parcel (Novato) to $3,174 (Piedmont schools). Read the current bill.")
        A["property_tax_growth_cap"] = _e(.02, .02, .02, "https://www.boe.ca.gov/proptaxes/pdf/pub29.pdf", LOOKED_UP,
            "Prop 13: assessed value rises by inflation, at most 2% a year, until the next sale or new construction (BOE Publication 29).")
    else:
        m = NON_HOMESTEAD.get(state, 1.05)
        avg, actual = t_eff / 100 * m, (tax_annual / value if tax_annual else None)
        ok = actual and .001 < actual < .05
        r = actual if ok and state in NO_RESET else max(avg, actual) if ok else avg
        how = ("Assessment limits end at sale here, so the seller's bill understates the buyer's." if state in RESET else
               "Assessment limits stay with the property, so the current bill is the better guide." if state in NO_RESET else
               "Assessment follows the local schedule; whether a sale triggers it was not checked for this state.")
        A["property_tax_rate"] = _e(r, r * .75, r * 1.35, TF, "2024 data (Facts & Figures 2026)",
            f"State mean effective rate on owner-occupied homes {t_eff:.2f}%, times {m} for a landlord without homestead treatment (the multiplier is an assumption)"
            + (f"; subject's bill is {100 * actual:.2f}% of value" if ok else "") + f". {how} County rates vary widely.")
        A["property_tax_fixed"] = _e(0, 0, 500, TF, LOOKED_UP, "Included in the effective rate.")
        A["property_tax_growth_cap"] = _e(None, None, None, TF, LOOKED_UP, "No cap modelled for landlords: tax follows value. Conservative in states with non-homestead limits (Florida 10%).")

    # --- insurance ---
    psf = 450 if bay else 300 if ca else 200
    if kind == "condo":
        cover, basis = max(60_000, sqft * psf * .30), "interior only (30% of rebuild)"
    else:
        cover, basis = sqft * psf, "full rebuild"
    curve = lambda c: (c / 400_000) ** .8          # NerdWallet: $1,480 at $200k ... $4,445 at $800k fits a 0.8 power
    alt = INS_ALT.get(state)
    prem = (ins400 + alt * curve(4e5) / curve(3e5)) / 2 if alt else ins400
    ins = prem * curve(cover) * 1.25
    lo, hi = .7, 2.6 if ca else 1.7
    if ca and s.get("fire_zone"):
        ins, lo, hi = ins * 2.2, .6, 2.0
    A["insurance_annual"] = _e(round(ins, -1), round(ins * lo, -1), round(ins * hi, -1), NERD, "2026",
        f"State average ${prem:,.0f} at $400k dwelling cover, scaled to ${cover:,.0f} ({basis} at ${psf}/sq ft, an assumption), plus 25% for a landlord policy (III: {III})."
        + (" The two published state averages differ, so they were averaged." if alt else "")
        + (" Wildfire areas can cost several times more or need the FAIR Plan, whose dwelling rates rose 29.1% on average from 2026-10-15; earthquake cover is extra. Get a quote before relying on this." if ca else ""),
        source2=INSCOM if alt else III)
    A["insurance_growth"] = _e(.05, .03, .08, "https://www.kqed.org/news/12094860/california-fair-plan-announces-29-1-rate-hike-for-homeowners-this-fall", LOOKED_UP,
        "Assumption: premiums rise faster than general inflation. No long-run series used.")

    # --- maintenance and capital reserve ---
    cost = 1.3 if bay else 1.1 if ca else 1.0
    m_psf = .60 if age < 15 else .85 if age < 30 else 1.05 if age < 50 else 1.25 if age < 70 else 1.45
    shared = kind == "condo"
    maint = (max(900, sqft * m_psf * (.5 if shared else 1)) + 250 * (n - 1)) * cost
    A["maintenance_annual"] = _e(round(maint, -1), round(maint * .65, -1), round(maint * 1.6, -1), MAINT, LOOKED_UP,
        f"Assumption: ${m_psf:.2f}/sq ft for a home {'about ' if year else 'of unknown age, assumed '}{age:.0f} years old, x{cost} for local labour cost. Belong (Bay Area manager) puts repairs at $0.90-1.30/sq ft; Landlord Studio users logged $2,500 a year on average, $850 median, for a single home; "
        f"the rise with age follows NAHB's 2023 survey figures ($181 a year per $100k of value for post-2010 homes to $1,001 for pre-1960).", source2=NAHB)
    # component: (cost today, life in years)
    parts = {"kitchen and baths": (16 * sqft, 30), "flooring and interior paint": (5 * sqft * .8, 12), "appliances": (3500 * n, 12),
             "water heaters": (2500 * n, 11), "heating and cooling": (9000 + 4000 * (n - 1), 18)}
    if not shared:
        parts["roof"] = (9 * sqft * .85, 25)
        parts["exterior paint and windows"] = (5 * sqft, 18)
        parts["sewer, electrical, plumbing"] = (18_000, 40)
    lifec = sum(c / l for c, l in parts.values())
    wear = .55 if age < 10 else .8 if age < 25 else 1.0 if age < 60 else 1.15
    cap = lifec * wear * cost
    A["capex_annual"] = _e(round(cap, -1), round(cap * .6, -1), round(cap * 1.5, -1), "Built up from component costs and lives in this file", LOOKED_UP,
        f"Assumption: reserve for {', '.join(parts)}, x{wear} for age and x{cost} for local cost. Not a sourced figure. A recent remodel lowers it; deferred work raises it.",
        components={k: round(c / l * wear * cost) for k, (c, l) in parts.items()})

    # --- vacancy, credit, management ---
    v_src, v_note = HVS, f"{state} rental vacancy, mean of the latest four quarters {vac_now}% (five-year mean {vac_5y}%)"
    v = max(vac_now, vac_5y)
    if ca and county in VACANCY_MSA:
        v_m, msa = VACANCY_MSA[county]
        v, v_note = max(v_m, 4.0), msa + ("; floored at 4%, about two weeks empty a year" if v_m < 4 else "")
    v = min(v, 9.0) / 100
    A["vacancy"] = _e(v, max(.02, v - .02), v + .035, v_src, "2026-Q3", v_note + ". Census survey; margins of error are wide." + (" Held to 9% at most." if v >= .09 else ""))
    A["credit_loss"] = _e(.01, .0, .03, "Assumption", LOOKED_UP, "Assumption: unpaid rent averages 1% of rent. One contested eviction costs far more.")
    A["management_pct"] = _e(.08, .05, .10, "https://utopiamanagement.com/?p=1957775", "2026-10-01",
        "Published San Francisco full-service fees run 6-10% of collected rent. Set to 0 to self-manage.")
    A["leasing_fee_months"] = _e(.75, .5, 1.0, "https://utopiamanagement.com/?p=1957775", "2026-10-01", "Published placement fees run 50-85% of one month's rent; other guides say 50-100%. Charged per new tenancy.")
    A["tenancy_years"] = _e(3.0, 2.0, 5.0, "https://www.fool.com/earnings/call-transcripts/2026/02/19/invitation-homes-invh-earnings-transcript/", "2025-Q4",
        "Invitation Homes: average stay over three years, 22.8% turnover. Rent-controlled tenants tend to stay longer.")

    # --- utilities the owner pays, HOA, other ---
    metered = s.get("separately_metered")
    if adu and not metered:
        u_ = (260 * adu, 0, 830 * adu, "Assumption: with shared meters the owner absorbs the second unit's extra use: 60% of a typical PG&E bill ($290 a month for 500 kWh and 31 therms, March 2026) "
              "plus 30% of a $282 water, sewer and trash bill (modelled San Mateo figures). High case: the owner pays everything. Zero if billed back to tenants.")
    elif n > 1:
        u_ = (140 * n, 60 * n, 240 * n, "Assumption: the owner pays common water, sewer and trash, about $140 a unit a month.")
    else:
        u_ = (0, 0, 150, "Assumption: the tenant of a single home pays all utilities.")
    A["utilities_month"] = _e(u_[0], u_[1], u_[2], "https://www.pge.com/assets/pge/docs/account/rate-plans/electric-rate-advisory-0326.pdf", "2026-03", u_[3],
                              source2="https://utility-rates.com/california/san-mateo-ca")
    hoa = _f(s.get("hoa_month"))
    A["hoa_month"] = _e(hoa or 0, hoa or 0, (hoa or 0) * 1.15, "Listing", LOOKED_UP,
                        "From the listing." if hoa else "None given" + (". A condo almost always has dues: check." if kind in ("condo", "townhouse") else "."))
    capped_city = ca and city in LOCAL_CAPS
    oth = 300 + (59 * n if city == "San Francisco" else 150 * n if capped_city else 0)
    A["other_annual"] = _e(oth, 100, oth + 900, "https://media.api.sf.gov/documents/577_All_Rates_11.26.pdf" if city == "San Francisco" else "Assumption", LOOKED_UP,
        "Assumption: $300 for bookkeeping and tax filing" + (f", plus the $59 a unit Rent Board fee (2025-26)" if city == "San Francisco" else ", plus $150 a unit for rent registry fees" if capped_city else "")
        + ". City business taxes on rents are not included.")

    # --- buying and selling costs ---
    xfer, custom = _transfer(city, county, value) if ca else (0.0, "varies")
    share = xfer / 2 if custom == "split" else 0
    A["closing_pct"] = _e(.012 + share, .008 + share, .025 + share, "https://themortgagereports.com/137639/closing-costs-by-state", "2025",
        "Assumption: 1.2% for title, escrow, lender fees and inspections (California averages 0.75% before lender fees, on a $748k sale)"
        + (f", plus half of {city}'s {100 * xfer:.2f}% transfer tax, which buyer and seller customarily split" if share else "") + ". Loan points are separate.", source2=FNF)
    fut = value * 1.029 ** 10
    xs, _ = _transfer(city, county, fut) if ca else (0.0, "")
    seller_x = (xs / 2 if custom == "split" else xs) + (.0011 if ca and city != "San Francisco" else 0)
    comm = .05 if ca else .055
    sell = comm + .006 + seller_x
    A["selling_pct"] = _e(sell, sell - .015, sell + .015, "https://fastexpert.com/blog/real-estate-agent-commissions-by-state/", "2026-10",
        f"{_pct(comm)} commission (2026 surveys: 5.3-5.5% in California, 5.5-5.8% nationally; pricier homes tend to pay less), 0.6% seller escrow and title (assumption)"
        + (f", {100 * seller_x:.2f}% transfer tax at a price ten years out" if ca else "; state transfer taxes not included") + ". Repairs and staging are extra.", source2=FNF)

    # --- mortgage ---
    obs = _fred("MORTGAGE30US", cache_dir)
    asof, base = (obs[-1][0].isoformat(), obs[-1][1]) if obs else SNAPSHOT["MORTGAGE30US"]
    limit = LOAN_LIMIT.get(county, LOAN_BASE) if ca else LOAN_BASE
    A["mortgage_rate_base"] = _e(base / 100, base / 100, base / 100, "https://fred.stlouisfed.org/series/MORTGAGE30US", asof,
        "Freddie Mac weekly average for owner-occupied 30-year loans" + ("" if obs else " (snapshot: FRED could not be reached)") + ".")
    A["investor_addon"] = _e(.00625, .005, .01, "https://themortgagereports.com/27698/investment-property-mortgage-rates-how-much-more-will-you-pay", "2026-11",
        "Guides put investor loans 0.5-0.75 points above owner-occupied, some up to 1.0. Fannie Mae's investor surcharge at 80% LTV is 3.375% of the loan, worth roughly 0.875 points of rate; less at lower LTV. DSCR loans cost more.",
        source2="https://homebuyer.com/learn/loan-level-pricing-adjustments")
    mr = base / 100 + .00625
    A["mortgage_rate"] = _e(mr, base / 100 + .005, base / 100 + .01, "https://fred.stlouisfed.org/series/MORTGAGE30US", asof,
        f"Base plus investor add-on. The 2027 one-unit conforming limit used here is ${limit:,}" + ("" if not ca or county in LOAN_LIMIT else " (national baseline; county not in the table)") + "; a larger loan is a jumbo with different pricing.",
        conforming_limit=limit, source2=FHFA)

    # --- growth ---
    in_sf = ca and county in BAY
    g = _growth("CUURA422SEHA" if in_sf else "CUUR0000SEHA", SNAPSHOT["rent_sf" if in_sf else "rent_us"], cache_dir)
    gv = min(g[1][10], g[1][20], .03)
    A["rent_growth"] = _e(gv, max(0, gv - .015), max(g[1].values()), "https://fred.stlouisfed.org/series/" + ("CUURA422SEHA" if in_sf else "CUUR0000SEHA"), g[0],
        f"BLS rent index, {'San Francisco area' if in_sf else 'US city average'}: {_pct(g[1][10])} a year over 10 years, {_pct(g[1][20])} over 20, {_pct(g[1][30])} over 30. "
        "The lowest of the 10- and 20-year rates and 3% is used (the choice is a judgement)." + (" The index does not cover this county itself." if in_sf and county not in SF_AREA else ""),
        history={str(k): round(x, 4) for k, x in g[1].items()})
    fips = CA_FIPS.get(county) if ca else None
    ap, label, series = None, "", ""
    if fips:
        series = f"ATNHPIUS{fips}A"
        ap, label = _growth(series, SNAPSHOT["hpi"].get(fips), cache_dir), f"{county} County"
    if not ap:
        series = f"{state}STHPI"
        ap, label = _growth(series, SNAPSHOT["hpi"].get(state), cache_dir), state
    if ap:
        h = ap[1]
        av = min(h[10], h[20], h[30], .035)
        A["appreciation"] = _e(av, max(-.01, av - .03), min(.055, (h[20] + h[30]) / 2), "https://fred.stlouisfed.org/series/" + series, ap[0],
            f"FHFA house price index, {label}: {_pct(h[10])} a year over 10 years, {_pct(h[20])} over 20, {_pct(h[30])} over 30. The lowest is used, at most 3.5%. "
            "The 20-year span starts near the 2005-06 peak, so it contains a full crash and recovery. Not a forecast.", history={str(k): round(x, 4) for k, x in h.items()})
    else:
        A["appreciation"] = _e(.025, 0.0, .04, "Assumption", LOOKED_UP, "Assumption: the FHFA index could not be reached for this area.")
    A["expense_growth"] = _e(.03, .02, .04, "Assumption", LOOKED_UP, "Assumption: repairs, dues and fees rise slightly faster than general inflation.")

    # --- rent rules ---
    units, rules = _rent_rules(state, county, city, year, n, adu, kind, lst)
    caps = [u["cap"] for u in units if u["cap"]]
    main = units[0]
    A["rent_growth_cap"] = _e(main["cap"], min(caps) if caps else None, max(caps) if caps else None, AG if ca else (rules[0]["source"] if rules else "Assumption"), LOOKED_UP,
        (main["why"][:1].upper() + main["why"][1:] + ". " if main["why"] else "") +
        "Long-run yearly cap for the main unit during a tenancy" + (f", taking CPI at {100 * C:.2f}% (assumption)" if caps else "") +
        ". Rent can reset to market when a tenant leaves in California. This is a screening aid, not legal advice.",
        cap_now=main["cap_now"], units=units, rules=rules)
    return A


if __name__ == "__main__":
    import sys
    subj = json.loads(sys.argv[1]) if len(sys.argv) > 1 else {"state": "CA", "county": "San Mateo", "city": "Menlo Park", "type": "sfh", "year_built": 1952, "sqft": 1500, "units": 1}
    price = float(sys.argv[2]) if len(sys.argv) > 2 else 1_500_000
    for k, v in local_assumptions(subj, price, sys.argv[3] if len(sys.argv) > 3 else None).items():
        print(f"{k:24} {v['value']!s:>10}  [{v['low']} .. {v['high']}]  {v['asof']}\n    {v['note']}\n    {v['source']}")
