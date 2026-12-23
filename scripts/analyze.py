#!/usr/bin/env python3
"""Server side of the rental analyzer: one stage per call (find, value, rent, costs, seal, prune).

State passes between stages in out/state.json, which exists only on the runner. Nothing personal is
printed: exceptions are caught, stored in the encrypted result and logged by type only.
"""
import json
import math
import os
import re
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
os.environ.setdefault("VAULT_ROOT", str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))
import vault  # noqa: E402

OUT, CACHE, RES = ROOT / "out", str(ROOT / "cache"), ROOT / "results"
STATE = OUT / "state.json"
KEEP = 60


def clean(o):
    """JSON-safe: numpy scalars and NaN out."""
    if isinstance(o, dict):
        return {str(k): clean(v) for k, v in o.items()}
    if isinstance(o, (list, tuple)):
        return [clean(v) for v in o]
    if hasattr(o, "item") and not isinstance(o, str):
        o = o.item()
    if o is None or isinstance(o, (bool, int, str)):
        return o
    if isinstance(o, float):
        return o if math.isfinite(o) else None
    return str(o)


def unbox(box):
    enc, mac = vault.keys()
    p = OUT / "box.json"
    p.write_text(json.dumps(box) if isinstance(box, dict) else box)
    return json.loads(vault.decrypt(p, enc, mac))


def box_up(obj, path):
    import base64, hashlib, hmac, zlib
    enc, mac = vault.keys()
    z = zlib.compressobj(9, zlib.DEFLATED, -15)
    iv = os.urandom(16)
    ct = vault.aes("-e", enc, iv, z.compress(json.dumps(obj, separators=(",", ":")).encode()) + z.flush())
    b = lambda v: base64.b64encode(v).decode()
    path.write_text(json.dumps({"v": 2, "iv": b(iv), "mac": b(hmac.new(mac, iv + ct, hashlib.sha256).digest()), "ct": b(ct)}) + "\n")


def load():
    return json.loads(STATE.read_text())


def save(st):
    STATE.write_text(json.dumps(clean(st)))


def apply_overrides(s, o):
    """Facts the user corrected on the page win over the records."""
    for k in ("sqft", "beds", "baths", "lot", "year_built", "hoa_month", "list_price", "type"):
        if o.get(k) not in (None, ""):
            s[k] = o[k] if k == "type" else float(o[k])
    if o.get("adu") in ("existing", "none"):
        a = dict(s.get("adu") or {})
        a.update(status=o["adu"], by_user=True)
        for k in ("sqft", "beds", "baths"):
            if o.get("adu_" + k) not in (None, ""):
                a[k] = float(o["adu_" + k])
        if "adu_included" in o:
            a["included_in_sqft"] = o["adu_included"]
        s["adu"] = a


def rental_units(s, adu_on=True):
    """Split the property into units that would be rented separately, never counting area twice."""
    a, out = s.get("adu") or {}, []
    remodel = int(bool(re.search(r"remodel|renovat|updated kitchen|rebuilt|newly", s.get("remarks") or "", re.I)))
    n, sq = int(s.get("units") or 1), float(s["sqft"])
    base = dict(year_built=s.get("year_built"), stated_rent=None, remodel=remodel)
    if s["type"] == "multi" and n > 1:
        beds, baths = float(s.get("beds") or n), float(s.get("baths") or n)
        spread = [int(beds // n) + (1 if i < beds % n else 0) for i in range(n)]
        tot = sum(b + 1.5 for b in spread)
        for i, b in enumerate(spread):
            out.append(dict(base, name=f"Unit {i + 1}", type="multi", sqft=round(sq * (b + 1.5) / tot), beds=b,
                            baths=max(1, round(baths / n * 2) / 2)))
        return out, [f"Unit sizes are an even split of the building's {beds:.0f} bedrooms: check the actual unit mix."]
    notes, main = [], dict(base, name="Main home", type=s["type"], sqft=sq, beds=s.get("beds"), baths=s.get("baths"))
    if a.get("status") == "existing" and adu_on:
        count = max(1, int(a.get("count") or 1))
        asq, guess = a.get("sqft"), False
        if not asq:
            asq, guess = min(500.0, sq * 0.3), True
            notes.append(f"The ADU's size is not stated: assumed {asq:.0f} sq ft.")
        abeds = a.get("beds") if a.get("beds") is not None else (0 if asq < 380 else 1 if asq < 750 else 2)
        abath = a.get("baths") or 1
        inc = a.get("included_in_sqft")
        if inc is not False and sq - asq * count >= 500:       # unknown: assume the total already contains it
            main["sqft"] = sq - asq * count
            if inc is None:
                notes.append("Unclear whether the listed size includes the ADU: assumed it does, which gives the lower rent.")
            for k, v, least in (("beds", abeds, 1), ("baths", abath, 1)):
                if main[k]:
                    main[k] = max(least, float(main[k]) - v * count)
        for i in range(count):
            out.append(dict(base, name="ADU" if count == 1 else f"ADU {i + 1}", type="adu", sqft=asq, beds=abeds, baths=abath,
                            stated_rent=a.get("rented_for"), kind=a.get("kind"), size_guessed=guess))
    return [main] + out, notes


def find(st):
    import resolve
    s = resolve.resolve(st["request"]["text"])
    street = str(s.get("address") or "").split(",")[0].strip()
    unit = f" Unit {s['unit']}" if s.get("unit") and str(s["unit"]).lower() not in street.lower() else ""
    s["address"] = f"{street}{unit}, {s.get('city')}, {s.get('state')} {s.get('zip')}"
    s["property_id"] = s.get("realtor_id")
    apply_overrides(s, st["request"].get("overrides") or {})
    if not s.get("sqft"):
        raise ValueError("No living area is on record. Add the square footage under “Correct the facts” and run it again.")
    st["subject"] = s


def value(st):
    import value as V
    s = dict(st["subject"])
    a = s.get("adu") or {}
    if a.get("status") == "existing" and a.get("included_in_sqft") is False and a.get("sqft"):
        s["sqft"] = float(s["sqft"]) + 0.6 * float(a["sqft"]) * max(1, int(a.get("count") or 1))
        s["adu"] = dict(a, status="counted")
        st["notes"].append("The ADU is outside the listed size: the sale model counts its area at 60% (an assumption).")
    st["value"] = V.estimate_value(s, CACHE)


def rent(st):
    import rent as R
    s = st["subject"]
    units, notes = rental_units(s)
    st["notes"] += notes
    st["rent"] = R.estimate_rent(s, units, CACHE)
    st["units"] = units
    if any(u["type"] == "adu" for u in units):                 # the same home with the ADU left out / used by the main tenant
        whole = [dict(rental_units(s, False)[0][0], name="Whole property")]
        st["rent_whole"] = R.estimate_rent(s, whole, CACHE)["units"][0]


def costs(st):
    import assumptions as A
    s = dict(st["subject"])
    price = s.get("list_price") if s.get("status") in ("for_sale", "pending") else None
    st["costs"] = A.local_assumptions(s, price or st["value"]["value"], CACHE)


def summary(st):
    s, v, r = st.get("subject") or {}, st.get("value") or {}, st.get("rent") or {}
    rents = [u.get("rent") or 0 for u in r.get("units", [])]
    return dict(id=st["job"], ts=st["ts"], address=s.get("address"), city=s.get("city"), ask=s.get("list_price"), status=s.get("status"),
                photo=(s.get("photos") or [None])[0], value=v.get("value"), rent=sum(rents) or None,
                adu=(s.get("adu") or {}).get("status") == "existing", error=st.get("error"), hub=st.get("hub"))


def seal():
    if not STATE.exists():
        return
    st = load()
    RES.mkdir(exist_ok=True)
    idx_p, enc, mac = ROOT / "index.enc.json", *vault.keys()
    idx = json.loads(vault.decrypt(idx_p, enc, mac)) if idx_p.exists() else {"items": []}
    if st["request"].get("op") == "delete":
        gone = str(st["request"].get("id"))
        idx["items"] = [i for i in idx["items"] if i["id"] != gone]
        if re.fullmatch(r"[0-9a-f]{16}", gone):
            (RES / f"{gone}.enc.json").unlink(missing_ok=True)
    else:
        if not st.get("error") and not st.get("costs"):
            st["error"] = "The run stopped before finishing. Try again."
        if not st.get("error"):
            st["hub"] = hub_numbers(st)
        box_up(st, RES / f"{st['job']}.enc.json")
        me = summary(st)
        same = lambda i: i["id"] == me["id"] or (me["address"] and i.get("address") == me["address"])
        if me["error"]:
            idx["items"] = [i for i in idx["items"] if i["id"] != me["id"]]
        else:
            for i in idx["items"]:
                if same(i) and i["id"] != me["id"]:
                    (RES / f"{i['id']}.enc.json").unlink(missing_ok=True)
            idx["items"] = [me] + [i for i in idx["items"] if not same(i)]
        for i in idx["items"][KEEP:]:
            (RES / f"{i['id']}.enc.json").unlink(missing_ok=True)
        idx["items"] = idx["items"][:KEEP]
    idx["updated"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    box_up(idx, idx_p)


def hub_numbers(st):
    """Cap rate etc. for the hub tile, from the same finance.js the page uses."""
    import subprocess
    try:
        r = subprocess.run(["node", str(ROOT / "scripts" / "hub_numbers.mjs"), str(STATE)], capture_output=True, text=True, timeout=60)
        return json.loads(r.stdout)
    except Exception as e:
        print(f"::warning::hub numbers {type(e).__name__}")
        return None


def prune():
    """The Actions cache of a public repo can be read by others: keep area-wide files, drop anything tied to the home."""
    for p in Path(CACHE).rglob("*"):
        if p.is_file() and not re.match(r"(zhvi_State|zori_|hud_|fmr_|safmr_|fred_|acs_)", p.name):
            p.unlink()


def main(stage):
    OUT.mkdir(exist_ok=True)
    os.makedirs(CACHE, exist_ok=True)
    if stage == "find":
        job = os.environ["JOB"]
        if not re.fullmatch(r"[0-9a-f]{16}", job):
            sys.exit("bad job id")
        save(dict(job=job, ts=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), request=unbox(os.environ["BOX"]), notes=[], timing={}))
    if stage == "seal":
        return seal()
    if stage == "prune":
        return prune()
    st = load()
    if st.get("error") or st["request"].get("op") == "delete":
        return
    t = time.time()
    try:
        {"find": find, "value": value, "rent": rent, "costs": costs}[stage](st)
    except Exception as e:
        # ValueError texts are written for the reader; anything else gets a plain sentence
        st["error"] = str(e) if isinstance(e, (ValueError, LookupError)) and str(e) else f"The “{stage}” step failed ({type(e).__name__}). Try again in a few minutes."
        if os.environ.get("DEBUG"):
            raise
        print(f"::warning::{stage} failed: {type(e).__name__}")
    st["timing"][stage] = round(time.time() - t, 1)
    save(st)


if __name__ == "__main__":
    main(sys.argv[1])
