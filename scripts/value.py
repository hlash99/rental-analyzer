"""What a home would likely sell for: local price model on real sold comps, then the asking price
as a second, separately measured piece of evidence.

estimate_value(subject, cache_dir) -> dict. Never prints addresses (public Actions logs).

1. Pull about two years of nearby sales, widening the radius until there are enough.
2. Fit hedonic.fit (log price on attributes + quarter effects tied to Zillow's zip index).
3. Add a neighbourhood correction: the average miss of the closest sales, shrunk toward zero.
4. Cross-validate all of that on homes it did not see. Those misses give the range.
5. If the home is listed, regress held-out sale prices on model and asking price together, so the
   weight of the asking price is what it has earned locally, not a guess.
"""
import csv
import io
import json
import math
import os
import re
import time
from datetime import datetime, timedelta, timezone

import numpy as np
import pandas as pd
import requests

import hedonic as H

ZHVI = ("https://files.zillowstatic.com/research/public_csvs/zhvi/"
        "{geo}_zhvi_uc_sfrcondo_tier_0.33_0.67_sm_sa_month.csv")
FAMILY = {"sfr": ["single_family"], "multi": ["multi_family", "duplex_triplex"],
          "condo": ["condos", "townhomes", "condo_townhome", "condo_townhome_rowhome_coop"],
          "townhouse": ["condos", "townhomes", "condo_townhome", "condo_townhome_rowhome_coop"]}
STYLE = {"SINGLE_FAMILY": "sfr", "MULTI_FAMILY": "multi", "DUPLEX_TRIPLEX": "multi", "CONDOS": "condo",
         "CONDO": "condo", "APARTMENT": "condo", "COOP": "condo", "TOWNHOMES": "townhouse",
         "TOWNHOUSE": "townhouse", "CONDO_TOWNHOME": "condo", "CONDO_TOWNHOME_ROWHOME_COOP": "condo"}
ADU = re.compile(r"\bJ?ADU\b|accessory dwelling|in[- ]law (?:unit|suite|apartment|quarters)|guest (?:house|cottage|unit)|"
                 r"granny (?:flat|unit)|\bcasita\b|carriage house|second(?:ary)? unit|legal (?:unit|cottage)", re.I)
ADU_NOT = re.compile(r"(?:potential|possib\w+|room|space|perfect|ideal|plans?|opportunity|option|add(?:ing)?|build|"
                     r"future|zoned|permits?|allow\w*|could|can|convert\w*)\W+(?:\w+\W+){0,6}?(?:an? )?(?:J?ADU|"
                     r"accessory|guest|in[- ]law|second)|ADU[- ](?:potential|ready|possib|opportunit|plans)", re.I)


def num(s):
    return pd.to_numeric(s, errors="coerce").astype("float64")


def has_adu(text):
    t = "" if not isinstance(text, str) else text
    return int(bool(ADU.search(t)) and not ADU_NOT.search(t))


def _scrape(scrape_property, fam, radius, since):
    for i in range(3):
        try:
            return scrape_property(location="near", listing_type="sold", radius=radius, date_from=since,
                                   date_to=datetime.now(timezone.utc).strftime("%Y-%m-%d"), property_type=fam,
                                   extra_property_data=False, parallel=False, limit=3000)
        except Exception:
            if i == 2:
                raise
            time.sleep(5 * (i + 1))


def pull_sold(subject, radius, since, cache_dir):
    """Sold rows of the home's family. Cached per rounded location and day (the cache is never committed)."""
    from homeharvest import scrape_property
    from homeharvest.core.scrapers.realtor import RealtorScraper
    fam = FAMILY[subject["type"]]
    os.makedirs(cache_dir, exist_ok=True)
    tag = f"sold_{subject['lat']:.3f}_{subject['lon']:.3f}_{radius}_{fam[0]}_{since}_{datetime.now():%Y%m%d}.pkl"
    p = os.path.join(cache_dir, tag)
    if os.path.exists(p):
        return pd.read_pickle(p)
    d = None
    # Search around the coordinates we already verified. Looking the address up again can land on a street of
    # the same name across the country. Rounded to about 100 m, so the exact home is not sent.
    here = {"area_type": "address", "centroid": {"lat": round(subject["lat"], 3), "lon": round(subject["lon"], 3)}}
    lookup, RealtorScraper.handle_location = RealtorScraper.handle_location, lambda self: here
    try:
        d = _scrape(scrape_property, fam, radius, since)
    finally:
        RealtorScraper.handle_location = lookup
    if d is None or not len(d):
        return pd.DataFrame()
    o = pd.DataFrame({
        "pid": d.property_id.astype(str), "addr": d.formatted_address, "city": d.city, "zip": d.zip_code.astype(str),
        "date": pd.to_datetime(d.last_sold_date, errors="coerce"), "price": num(d.sold_price),
        "list": num(d.list_price), "list_date": pd.to_datetime(d.list_date, errors="coerce"),
        "kind": d["style"].astype(str).str.upper().map(STYLE), "sqft": num(d.sqft), "lot": num(d.lot_sqft),
        "beds": num(d.beds), "baths": num(d.full_baths).fillna(0) + 0.5 * num(d.half_baths).fillna(0),
        "yb": num(d.year_built), "hoa": num(d.hoa_fee), "text": d.text, "lat": num(d.latitude), "lon": num(d.longitude),
        "url": d.property_url})
    o["baths"] = o.baths.where(o.baths > 0)
    o["guess"] = False
    if len(o) and o.price.gt(0).mean() < 0.3:      # Texas, Utah etc. keep sale prices private: last asking price instead
        o["guess"] = ~o.price.gt(0)
        o["price"] = o.price.where(o.price.gt(0), o.list)
    o = o.dropna(subset=["date", "price", "lat", "lon", "sqft"])
    miles = np.hypot((o.lat - subject["lat"]) * 69.05, (o.lon - subject["lon"]) * 69.05 * math.cos(math.radians(subject["lat"])))
    o = o[miles <= radius * 1.15 + 0.1]                        # trust the distance, not the search
    o = o.sort_values("date").drop_duplicates(["pid", "date"], keep="last").reset_index(drop=True)
    if len(o):
        o.to_pickle(p)
    return o


def zhvi(subject, cache_dir):
    """Quarterly Zillow index for the zip, else the state. Returns (series by pd.Period, label)."""
    os.makedirs(cache_dir, exist_ok=True)
    for geo, col, val in (("Zip", "RegionName", str(subject["zip"])), ("State", "StateName", subject["state"]),
                          ("State", "RegionName", subject["state"])):
        p = os.path.join(cache_dir, f"zhvi_{geo}_{val}_{datetime.now():%Y%m}.json")
        if os.path.exists(p):
            m = json.load(open(p))
        else:
            m = None
            try:
                with requests.get(ZHVI.format(geo=geo), stream=True, timeout=300) as r:
                    r.raise_for_status()
                    rows = csv.reader(x.decode("utf-8") for x in r.iter_lines())
                    head = next(rows)
                    if col not in head:
                        continue
                    ci = head.index(col)
                    for parts in rows:
                        if parts[ci].zfill(5 if geo == "Zip" else 0) == val:
                            m = {h[:7]: float(v) for h, v in zip(head, parts) if h[:2] == "20" and v}
                            break
            except requests.RequestException:
                continue
            if not m or len(m) < 36:
                continue
            json.dump(m, open(p, "w"))
        s = pd.Series(m).sort_index()
        s.index = pd.PeriodIndex(s.index, freq="M")
        return s, ("zip " + val if geo == "Zip" else val)
    return None, None


def frame(d, subject):
    d = d.copy()
    kx = 69.05 * math.cos(math.radians(subject["lat"]))
    d["dx"], d["dy"] = (d.lon - subject["lon"]) * kx, (d.lat - subject["lat"]) * 69.05
    d["dist"] = np.hypot(d.dx, d.dy)
    fl = pd.DataFrame([H.text_flags(t) for t in d.text], index=d.index).astype(float)
    fl["adu"] = [float(has_adu(t)) for t in d.text]
    known = d.text.notna()
    for c in fl:
        fl.loc[~known, c] = fl.loc[known, c].mean() if known.any() else 0.0
    d = d.join(fl)
    d["lsq"] = np.log(d.sqft)
    for c in ("beds", "baths", "yb"):
        d[c] = d[c].fillna(d[c].median())
    d["age"] = ((d.date.dt.year - d.yb).clip(0, 100)) / 10
    d["new"] = (d.date.dt.year - d.yb <= 12).astype(float)
    d["llot"] = np.log(d.lot.fillna(d.lot.median() if d.lot.notna().any() else 5000).clip(1000, 60000))
    d["hoac"] = d.hoa.fillna(d.hoa.median() if d.hoa.notna().any() else 0).clip(0, 2500) / 100
    d["townhouse"] = (d.kind == "townhouse").astype(float)
    d["q"] = d.date.dt.to_period("Q")
    return d


def features(kind):
    base = ["lsq", "beds", "baths", "age", "new", "remodel", "fixer", "view", "dx", "dy"]
    return base + (["hoac", "townhouse"] if kind in ("condo", "townhouse") else ["llot", "adu"])


def similarity(d, s):
    """Weight of each sale: near, similar in size."""
    r = max(d.dist.quantile(0.5), 0.25)
    return (np.exp(-0.5 * (d.dist / (NEAR_WEIGHT * r)) ** 2) * np.exp(-0.5 * ((d.lsq - s["lsq"]) / 0.55) ** 2) + 0.05).to_numpy()


def near_bias(tr, res, x, y, scale=0.35):
    """Neighbourhood correction at (x, y): kernel mean of the misses nearby, shrunk by k0 pseudo-sales of zero."""
    w = np.exp(-0.5 * (np.hypot(tr.dx.to_numpy() - x, tr.dy.to_numpy() - y) / scale) ** 2)
    return float((w * res).sum() / (w.sum() + NEAR_PRIOR))


def fit_predict(tr, te, feats, zq, w, scale):
    m = H.fit(tr, feats, zq, w)
    res = np.clip(m["res_loo"], -0.5, 0.5)
    out = []
    for _, r in te.iterrows():
        mu, se = H.predict(m, r, r.q)
        out.append((mu + near_bias(tr, res, r.dx, r.dy, scale=scale), se))
    return m, np.array(out)


def wquant(v, w, q):
    o = np.argsort(v)
    c = np.cumsum(w[o])
    return float(np.interp(q, (c - 0.5 * w[o]) / c[-1], v[o]))


# Tuned by backtest_value.py on three areas and checked on others: pseudo-sales pulling the blend toward
# "sells at its asking price", and how much wider than the held-out misses the range must be.
SLOPE_PRIOR, SHIFT_PRIOR, WIDEN = 20.0, 5.0, 1.3
NEAR_PRIOR, NEAR_SCALE, NEAR_WEIGHT = 2.0, 0.3, 1.0     # neighbourhood correction: strength, reach, comp weight by distance



def estimate_value(subject, cache_dir="cache", folds=8, asof=None):
    """asof: pretend today is that date (used by backtest_value.py)."""
    s = dict(subject)
    now = pd.Timestamp(asof) if asof is not None else pd.Timestamp.now()
    warn = []
    if not s.get("sqft"):
        raise ValueError("No living area is on record for this home, so it cannot be compared with sales.")
    kind = s.get("type") if s.get("type") in FAMILY else "sfr"
    s["type"] = kind
    since = (datetime.now() - timedelta(days=760)).strftime("%Y-%m-01")
    d, radius = pd.DataFrame(), None
    for radius in (1, 2, 4, 8, 15):
        d = pull_sold(s, radius, since, cache_dir)
        if len(d):
            if asof is not None:
                d = d[d.date < now]
            d = d[(d.pid != str(s.get("property_id"))) & d.price.gt(20_000) & d.sqft.between(s["sqft"] / 2.6, s["sqft"] * 2.6)]
            ppsf = np.log(d.price / d.sqft)
            d = d[(ppsf - ppsf.median()).abs() < 1.1]
        if len(d) >= 140 or (radius >= 4 and len(d) >= 70) or (radius >= 15 and len(d) >= 25):
            break
    if len(d) < 25:
        raise ValueError(f"Only {len(d)} usable sales nearby: too few for a reliable value.")
    private = bool("guess" in d and d.guess.mean() > 0.5)
    if private:
        warn.append("This state keeps sale prices private: comps use the last asking price, so the value is less certain.")
    if radius >= 4:
        warn.append(f"Few similar sales close by, so comps come from up to {radius} miles away.")
    d = frame(d, s)
    zs, zlab = zhvi(s, cache_dir)
    qs = pd.period_range(d.q.min(), pd.Period(now, "Q"), freq="Q")
    if zs is None:
        warn.append("No Zillow index for this area: prices are not trend-adjusted from outside data.")
        zq = pd.Series(1.0, index=qs)
    else:
        z = zs.groupby(zs.index.asfreq("Q")).mean()
        zq = z.reindex(qs).ffill().bfill()
    flags = H.text_flags(s.get("remarks"))
    a = s.get("adu") or {}
    med = d[["beds", "baths", "yb", "lot", "hoa"]].median()
    pick = lambda v, k: float(v) if v not in (None, "") and not (isinstance(v, float) and math.isnan(v)) else float(med[k] if med[k] == med[k] else 0)
    yb = pick(s.get("year_built"), "yb")
    x = {**{k: float(v) for k, v in flags.items()}, "adu": float(a.get("status") == "existing" and kind != "multi"), "lsq": math.log(s["sqft"]),
         "beds": pick(s.get("beds"), "beds"), "baths": pick(s.get("baths"), "baths"), "age": min(max(now.year - yb, 0), 100) / 10,
         "new": float(now.year - yb <= 12), "llot": math.log(min(max(pick(s.get("lot"), "lot") or 5000, 1000), 60000)),
         "hoac": min(pick(s.get("hoa_month"), "hoa"), 2500) / 100, "townhouse": float(kind == "townhouse"),
         "dx": 0.0, "dy": 0.0, "q": qs[-1]}
    if not s.get("remarks"):
        for k in ("remodel", "fixer", "view", "adu"):
            if k != "adu" or not a:
                x[k] = float(d[k].mean())
        warn.append("No listing remarks: condition is assumed average for the area.")
    feats = [f for f in features(kind) if d[f].std() > 1e-9]
    for f in feats:                                            # never extrapolate past what was seen nearby
        x[f] = float(np.clip(x[f], d[f].min(), d[f].max()))
    w = similarity(d, x)
    scale = float(np.clip(d.dist.median() * NEAR_SCALE, 0.1, 3.0))
    subj = pd.DataFrame([x])
    m, pr = fit_predict(d, subj, feats, zq, w, scale)
    mu, se = pr[0]
    # held-out test of the whole procedure
    rng = np.random.default_rng(7)
    f = rng.permutation(np.arange(len(d)) % folds)
    cv = np.full(len(d), np.nan)
    for k in range(folds):
        a_, b_ = d[f != k], d[f == k]
        _, p = fit_predict(a_, b_, feats, zq, w[f != k], scale)
        cv[f == k] = p[:, 0]
    y = np.log(d.price.to_numpy())
    miss = y - cv
    age_w = np.exp(-((d.date.max() - d.date).dt.days.to_numpy()) / 365)
    ww = w * age_w
    extra = se ** 2
    lo, hi = wquant(miss, ww, 0.10), wquant(miss, ww, 0.90)
    grow = math.sqrt(1 + extra / max(np.average(miss ** 2, weights=ww), 1e-6))
    model = dict(value=math.exp(mu), low=math.exp(mu + min(lo, -0.02) * grow), high=math.exp(mu + max(hi, 0.02) * grow),
                 median_miss=wquant(np.abs(miss), ww, 0.5))
    # asking price: only sales genuinely marketed before closing
    out = dict(model=model, blend=None)
    ok = (d.list.gt(0) & ((d.date - d.list_date).dt.days >= 6) & (np.abs(np.log(d.price / d.list.where(d.list > 0))) < 0.5)).to_numpy()
    stats = {}
    if private:
        ok[:] = False                                          # sale vs asking cannot be measured here
    if ok.sum() >= 25:
        gap = np.log(d.list.to_numpy()[ok]) - cv[ok]            # asking vs model
        tgt = y[ok] - cv[ok]                                    # sold vs model
        days = (d.date - d.list_date).dt.days.to_numpy()[ok]
        dom = (s.get("dom") or 0) if s.get("status") == "for_sale" else 0
        # still unsold after `dom` days: homes that had already closed by then say less about this one
        wo = ww[ok] * np.where(days < dom + 21, 0.3, 1.0) if (days >= dom + 21).sum() >= 15 else ww[ok]
        ratio = np.exp(y[ok] - np.log(d.list.to_numpy()[ok]))
        stats = dict(n=int(ok.sum()), median_sale_to_ask=wquant(ratio, wo, .5), over_ask_share=float(np.average(ratio > 1.0001, weights=wo)))
        lst = s.get("list_price")
        if lst and s.get("status") in ("for_sale", "pending"):
            def ab(i):
                g, t, v = gap[i], tgt[i], wo[i]
                u = v.sum() / len(v)                           # one typical sale's weight
                P = np.diag([SHIFT_PRIOR * u, SLOPE_PRIOR * u * np.average(g ** 2, weights=v) + 1e-9])
                p0 = np.array([0.0, 1.0])
                vv = v.copy()
                for _ in range(4):
                    A = np.vstack([np.ones(len(g)), g]).T
                    c = np.linalg.solve((A * vv[:, None]).T @ A + P, (A * vv[:, None]).T @ t + P @ p0)
                    e = t - A @ c
                    h = 1.5 * 1.4826 * np.median(np.abs(e)) + 1e-6
                    vv = v * np.minimum(1, h / np.maximum(np.abs(e), 1e-9))
                return c
            n = ok.sum()
            ff, e = rng.permutation(np.arange(n) % folds), np.empty(n)
            for k in range(folds):
                c = ab(ff != k)
                e[ff == k] = tgt[ff == k] - c[0] - c[1] * gap[ff == k]
            c = ab(np.ones(n, bool))
            g0 = math.log(lst) - mu
            gc = float(np.clip(g0, *np.quantile(gap, [0.01, 0.99])))
            bl = mu + c[0] + c[1] * gc
            out["blend"] = dict(value=math.exp(bl), low=math.exp(bl + WIDEN * min(wquant(e, wo, .1), -.01)), high=math.exp(bl + WIDEN * max(wquant(e, wo, .9), .01)),
                                median_miss=wquant(np.abs(e), wo, .5), ask_weight=float(np.clip(c[1], 0, 1)), ask_vs_model=math.exp(g0) - 1)
            if abs(g0 - gc) > 0.02:
                warn.append("The asking price is far from what similar homes sold for. Check condition, size on record, or an unusual sale.")
    if not out["blend"] and s.get("list_price") and s.get("status") in ("for_sale", "pending"):
        # too few sales here to measure what an asking price is worth: assume 60%, and keep the wide range
        g0 = math.log(s["list_price"]) - mu
        k = math.exp(0.6 * float(np.clip(g0, -0.5, 0.5)))
        out["blend"] = dict(value=model["value"] * k, low=min(model["low"] * k, model["low"]) if g0 < 0 else model["low"] * math.sqrt(k),
                            high=model["high"] * k if g0 > 0 else model["high"] * math.sqrt(k), median_miss=model["median_miss"],
                            ask_weight=0.6, ask_vs_model=math.exp(g0) - 1, assumed=True)
        warn.append("Too few local sales show both asking and sale price, so the weight given to the asking price is assumed (60%).")
    best = out["blend"] or model
    if not d.price.min() * 0.5 < best["value"] < d.price.max() * 2:
        raise ValueError("The nearby sales do not give a believable value for this home. Check the size and type on record.")
    # comps shown: closest in place, size, time; each brought to today and to this home's attributes
    m_now = np.array([H.predict(m, r, r.q)[0] for _, r in d.iterrows()])
    adj = np.exp(y - m_now + H.predict(m, x, x["q"])[0])
    sim = np.exp(-d.dist / max(scale * 2, .3)) * np.exp(-np.abs(d.lsq - x["lsq"]) / .25) * np.exp(-np.abs(d.beds - x["beds"]) / 2) * \
        np.exp(-((d.date.max() - d.date).dt.days) / 500)
    top = d.assign(sim=sim, adj=adj).sort_values("sim", ascending=False).head(12)
    clean = lambda v, r=0: None if v is None or v != v else (int(round(v)) if r == 0 else round(float(v), r))
    comps = [dict(address=r.addr, url=r.url, dist_mi=round(r.dist, 2), date=r.date.strftime("%Y-%m-%d"), price=clean(r.price),
                  list=clean(r.list), sqft=clean(r.sqft), beds=clean(r.beds), baths=clean(r.baths, 1), lot=clean(r.lot),
                  year_built=clean(r.yb), adu=bool(r.adu >= .99), adjusted=clean(r.adj)) for r in top.itertuples()]
    miss_pct = best["median_miss"]
    conf = "low" if private else "high" if miss_pct < .06 and len(d) >= 100 else "medium" if miss_pct < .11 else "low"
    adu_coef = H.coef(m, "adu") if "adu" in feats else None
    return dict(value=best["value"], low=best["low"], high=best["high"], median_miss=miss_pct, confidence=conf,
                model=model, blend=out["blend"], market=stats, private_prices=private, n_sales=int(len(d)), radius_mi=radius, since=since,
                adu_effect=None if adu_coef is None else math.exp(adu_coef) - 1, n_adu_sales=int((d.adu >= .99).sum()),
                index_label=zlab, index={str(k): round(v) for k, v in (zs[zs.index >= "2015-01"].items() if zs is not None else [])},
                comps=comps, warnings=warn)
