"""Predict recent sales from earlier ones only. python backtest_value.py CACHE_DIR [n per area]"""
import glob, sys
import numpy as np, pandas as pd
import value as V
for kv in sys.argv[3:]:
    k, x = kv.split('='); setattr(V, k, float(x))
cache, n = sys.argv[1], int(sys.argv[2]) if len(sys.argv) > 2 else 30
def area(f):
    rows = []
    d = pd.read_pickle(f)
    if len(d) < 150 or d.guess.mean() > .5: return rows
    zipc, st = d.zip.mode()[0], d.addr.dropna().iloc[0].split(",")[-1].split()[0]
    ref = d.pid.iloc[0]
    lat, lon = (float(x) for x in f.split("sold_")[1].split("_")[:2])
    dist = np.hypot((d.lat - lat) * 69, (d.lon - lon) * 55)
    recent = d[(d.date > d.date.max() - pd.Timedelta(days=90)) & (dist < .8) & (d.list > 0) & ((d.date - d.list_date).dt.days > 6)]
    for r in recent.sample(min(n, len(recent)), random_state=1).itertuples():
        s = dict(address="x", property_id=r.pid, lat=lat, lon=lon, zip=zipc, state=st, type="sfr", sqft=r.sqft, beds=r.beds, baths=r.baths,
                 lot=r.lot, year_built=r.yb, remarks=r.text, list_price=r.list, status="for_sale")
        # keep the cached pull (keyed by area centre) but move the subject to its real position
        orig = V.pull_sold
        V.pull_sold = lambda s_, rad, since, c, d=d: d
        s.update(lat=r.lat, lon=r.lon)
        try: v = V.estimate_value(s, cache, asof=r.date)
        except Exception as e: print(type(e).__name__, str(e)[:60]); continue
        finally: V.pull_sold = orig
        m, b = v["model"], v["blend"] or v["model"]
        rows.append(dict(area=zipc, m=np.log(m["value"] / r.price), b=np.log(b["value"] / r.price), l=np.log(r.list / r.price),
                         mc=m["low"] <= r.price <= m["high"], bc=b["low"] <= r.price <= b["high"]))
    return rows


if __name__ == "__main__":
    from multiprocessing import Pool
    with Pool(6) as pool:                                     # one area per process
        rows = sum(pool.map(area, sorted(glob.glob(cache + "/sold_*_1_*"))), [])
    t = pd.DataFrame(rows).dropna()
    def rep(g): return pd.Series(dict(n=len(g), model_miss=g.m.abs().median(), model_bias=g.m.median(), model_in_range=g.mc.mean(),
        final_miss=g.b.abs().median(), final_bias=g.b.median(), final_in_range=g.bc.mean(), ask_miss=g.l.abs().median()))
    print(t.groupby("area").apply(rep, include_groups=False).round(3).to_string()); print(rep(t).round(3).to_string())
