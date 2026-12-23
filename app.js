(() => {
"use strict";
const USER = "hlash99", REPO = "rental-analyzer", API = `https://api.github.com/repos/${USER}/${REPO}`;
const $ = id => document.getElementById(id), F = Finance;
const esc = s => String(s ?? "").replace(/[&<>"']/g, c => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
const safeUrl = u => /^https:\/\//i.test(u || "") ? esc(u) : "";
const store = { get(k) { try { return localStorage.getItem(k); } catch (e) { return null; } }, set(k, v) { try { v === null ? localStorage.removeItem(k) : localStorage.setItem(k, v); } catch (e) {} } };
/* ---------- formatting ---------- */
const MINUS = "\u2212";
const usd = v => v == null || !isFinite(v) ? "–" : (v < -0.5 ? MINUS : "") + "$" + Math.round(Math.abs(v)).toLocaleString("en-US");
const big = v => { if (v == null || !isFinite(v)) return "–"; const a = Math.abs(v), s = v < 0 ? MINUS : "";
  return s + "$" + (a >= 1e6 ? (a / 1e6).toFixed(2) + "M" : a >= 1e4 ? Math.round(a / 1e3) + "K" : Math.round(a).toLocaleString("en-US")); };
const r10 = v => usd(Math.round(v / 5) * 5);
const pct = (v, d = 1) => v == null || !isFinite(v) ? "–" : (v < -5e-5 ? MINUS : "") + (Math.abs(v) * 100).toFixed(d) + "%";
const day = s => s ? new Date(s.length === 10 ? s + "T12:00" : s).toLocaleDateString([], { month: "short", day: "numeric", year: "numeric" }) : "";
/* ---------- the lock: same key and format as /gate.js ---------- */
const sub = crypto.subtle, utf = s => new TextEncoder().encode(s), un64 = s => Uint8Array.from(atob(s), c => c.charCodeAt(0));
const b64 = u => { let s = ""; u.forEach(b => s += String.fromCharCode(b)); return btoa(s); };
const cat = (a, b) => { const c = new Uint8Array(a.length + b.length); c.set(a); c.set(b, a.length); return c; };
async function subkeys() { const raw = await dash.unlocked, h = async l => new Uint8Array(await sub.digest("SHA-256", cat(raw, utf(l)))); return { enc: await h("enc"), mac: await h("mac") }; }
async function squeeze(u, S) { return new Uint8Array(await new Response(new Blob([u]).stream().pipeThrough(new S("deflate-raw"))).arrayBuffer()); }
async function seal(o) {
  const k = await subkeys(), iv = crypto.getRandomValues(new Uint8Array(16)), z = await squeeze(utf(JSON.stringify(o)), CompressionStream);
  const ek = await sub.importKey("raw", k.enc, "AES-CBC", false, ["encrypt"]), ct = new Uint8Array(await sub.encrypt({ name: "AES-CBC", iv }, ek, z));
  const mk = await sub.importKey("raw", k.mac, { name: "HMAC", hash: "SHA-256" }, false, ["sign"]);
  return JSON.stringify({ v: 2, iv: b64(iv), mac: b64(new Uint8Array(await sub.sign("HMAC", mk, cat(iv, ct)))), ct: b64(ct) });
}
async function unseal(box) {
  const k = await subkeys(), iv = un64(box.iv), ct = un64(box.ct);
  const mk = await sub.importKey("raw", k.mac, { name: "HMAC", hash: "SHA-256" }, false, ["verify"]);
  if (!await sub.verify("HMAC", mk, un64(box.mac), cat(iv, ct))) throw new Error("This result does not match the dashboard password.");
  const ek = await sub.importKey("raw", k.enc, "AES-CBC", false, ["decrypt"]);
  return JSON.parse(new TextDecoder().decode(await squeeze(new Uint8Array(await sub.decrypt({ name: "AES-CBC", iv }, ek, ct)), DecompressionStream)));
}
/* ---------- GitHub ---------- */
const token = () => store.get("gh_pat");
const gh = (p, o = {}) => fetch(API + p, { cache: "no-store", ...o, headers: { Accept: "application/vnd.github+json", ...(token() ? { Authorization: "Bearer " + token() } : {}), ...(o.headers || {}) } });
/* The committed file is readable through the API at once; the Pages copy follows about a minute later. */
async function readBox(path) {
  if (token()) { const r = await gh(`/contents/${path}?ref=main`, { headers: { Accept: "application/vnd.github.raw+json" } }); if (r.ok) return unseal(await r.json()); }
  const r = await fetch(`${path}?_=${Date.now()}`); if (!r.ok) throw new Error("HTTP " + r.status); return unseal(await r.json());
}
function setToken() {
  const v = prompt("Paste a GitHub fine-grained token with “Actions: read and write” on your repositories.\nIt stays in this browser, shared with the ↻ buttons on your dashboards.\nLeave blank to remove it.", "");
  if (v === null) return false;
  store.set("gh_pat", v.trim() || null); return !!v.trim();
}
$("tok").onclick = setToken;
/* ---------- progress ---------- */
const STAGES = [["Set up", "Starting the server"], ["Find the home", "Finding the home and any ADU"], ["Compare with nearby sales", "Comparing with nearby sales"],
  ["Compare with nearby rentals", "Comparing with nearby rentals"], ["Look up costs and local rules", "Looking up taxes, insurance and rent rules"], ["Lock and publish the result", "Encrypting the result"]];
let tick = null;
function progress(job, steps) {
  const p = $("prog"); p.hidden = false; p.className = "card";
  let now = STAGES.findIndex(s => steps[s[0]] !== "completed"); if (now < 0) now = STAGES.length;
  p.innerHTML = `<h3>Analyzing ${esc(job.text.length > 70 ? job.text.slice(0, 70) + "…" : job.text)}</h3><p class="sub"><span id="el"></span> elapsed. Usually about a minute; you can leave this page and come back.</p>
    <ul class="steps">${STAGES.map((s, i) => `<li class="${i < now ? "done" : i === now ? "now" : ""}"><i>${i < now ? "✓" : ""}</i>${s[1]}</li>`).join("")}</ul>`;
  const t = () => { const e = $("el"); if (e) { const s = Math.round((Date.now() - job.at) / 1000); e.textContent = `${Math.floor(s / 60)}:${String(s % 60).padStart(2, "0")}`; } };
  clearInterval(tick); t(); tick = setInterval(t, 1000);
}
function fail(msg, extra = "") {
  clearInterval(tick); const p = $("prog"); p.hidden = false; p.className = "card err"; $("run").disabled = false;
  p.innerHTML = `<h3>That did not work</h3><p style="margin:4px 0 0">${esc(msg)}</p>${extra}`;
}
const wait = ms => new Promise(r => setTimeout(r, ms));
async function start(text, overrides) {
  text = text.trim(); if (!text) return $("q").focus();
  if (!token() && !setToken()) return fail("Starting an analysis needs your GitHub token in this browser, the same one the ↻ buttons on your dashboards use.");
  $("run").disabled = true;
  const job = { id: [...crypto.getRandomValues(new Uint8Array(8))].map(b => b.toString(16).padStart(2, "0")).join(""), text, at: Date.now() };
  progress(job, {});
  try {
    const r = await gh("/actions/workflows/analyze.yml/dispatches", { method: "POST", body: JSON.stringify({ ref: "main", inputs: { job: job.id, box: await seal({ op: "analyze", text, overrides: overrides || {} }) } }) });
    if (!r.ok) return fail([401, 403, 404].includes(r.status) ? "GitHub refused the token. It needs “Actions: read and write” and access to the rental-analyzer repository." : `GitHub answered ${r.status}. Try again in a minute.`,
      `<p style="margin:10px 0 0"><a href="https://github.com/settings/personal-access-tokens" target="_blank" rel="noopener">Edit the token on GitHub</a>, or use “Token” at the top to replace it.</p>`);
    store.set("ra_job", JSON.stringify(job)); await follow(job);
  } catch (e) { fail("Could not reach GitHub. Check the connection and try again."); }
}
async function follow(job) {
  $("run").disabled = true; progress(job, {}); let run = null;
  while (Date.now() - job.at < 16 * 6e4) {
    try {
      if (!run) { const j = await (await gh("/actions/runs?event=workflow_dispatch&per_page=15")).json(); run = (j.workflow_runs || []).find(x => (x.display_title || "").includes(job.id)); }
      if (run) {
        const j = await (await gh(`/actions/runs/${run.id}/jobs`)).json(), b = (j.jobs || [])[0];
        if (b) {
          const st = {}; (b.steps || []).forEach(s => st[s.name] = s.status); progress(job, st);
          if (st["Lock and publish the result"] === "completed" || b.status === "completed") {
            let res = null; for (let i = 0; i < 6 && !res; i++) { try { res = await readBox(`results/${job.id}.enc.json`); } catch (e) { await wait(3000); } }
            store.set("ra_job", null);
            if (!res) return fail("The run ended without a result. Try again in a few minutes.");
            if (res.error) return fail(res.error);
            clearInterval(tick); $("prog").hidden = true; $("run").disabled = false; show(res); list(); return;
          }
        }
      }
    } catch (e) { /* a dropped poll is retried */ }
    await wait(document.hidden ? 8000 : 3000);
  }
  store.set("ra_job", null); fail("The server took too long. Try again.");
}
/* ---------- saved homes ---------- */
async function list() {
  let ix; try { ix = await readBox("index.enc.json"); } catch (e) { return; }
  $("recentBox").hidden = !ix.items.length;
  $("recent").innerHTML = ix.items.map(i => { const h = i.hub || {}; return `<button class="card rc${cur && cur.job === i.id ? " on" : ""}" data-id="${esc(i.id)}">${safeUrl(i.photo) ? `<img alt="" loading="lazy" src="${safeUrl(i.photo)}">` : `<div class="ph">🏠</div>`}
    <div><b>${esc((i.address || "").split(",")[0])}</b><span>${esc(i.city || "")} · ${big(h.price || i.value)}${i.adu ? " · ADU" : ""}</span><span>Rent ${r10(i.rent)} · cap ${pct(h.cap)}</span></div></button>`; }).join("");
  $("recent").querySelectorAll("[data-id]").forEach(b => b.onclick = () => openJob(b.dataset.id));
  return ix;
}
async function openJob(id) { try { show(await readBox(`results/${id}.enc.json`)); scrollTo({ top: 0, behavior: "smooth" }); list(); } catch (e) { fail("Could not open that analysis: " + e.message); } }
/* ---------- result ---------- */
let cur = null, o = {};
const TYPE = { sfr: "House", condo: "Condo", townhouse: "Townhouse", multi: "Multi-unit" };
const COL = { main: "var(--blue)", adu: "var(--orange)" };
function show(st) {
  cur = st;
  o = { price: Deal.startPrice(st), downPct: .25, holdYears: 10, aduOn: true, rent: null };
  const base = Deal.inputs(st, o);
  Object.assign(o, { rate: base.rate, mgmtPct: base.mgmtPct, vacancyPct: base.vacancyPct, appreciation: base.appreciation, rentGrowth: base.rentGrowth, upkeep0: (base.maintenanceAnnual + base.capexAnnual) / 12 });
  o.upkeep = o.upkeep0; o.m0 = base.maintenanceAnnual; o.x0 = base.capexAnnual;
  const s = st.subject, v = st.value, a = s.adu || {}, on = Deal.listed(st);
  const facts = [TYPE[s.type] || "Home", s.units > 1 ? s.units + " units" : "", s.beds ? +s.beds + " bd" : "", s.baths ? +s.baths + " ba" : "", s.sqft ? Math.round(s.sqft).toLocaleString() + " sq ft" : "",
    s.lot ? Math.round(s.lot).toLocaleString() + " sq ft lot" : "", s.year_built ? "built " + Math.round(s.year_built) : ""].filter(Boolean).join(" · ");
  const aduText = { existing: `ADU counted${a.sqft ? `: ${Math.round(a.sqft)} sq ft` : ""}${a.permitted === false ? ", not permitted" : a.permitted ? ", permitted" : ""}`, potential: "Room for an ADU, none built", unclear: "Possible second unit, not counted" }[st.units.some(u => u.type === "multi") ? "" : a.status];
  const link = (s.source_urls || []).map(safeUrl).filter(Boolean)[0], img = safeUrl((s.photos || [])[0]);
  $("out").innerHTML = `
  <section class="home">${img ? `<img alt="Photo of the home" src="${img}">` : ""}<div style="min-width:0"><h2>${esc(s.address)}</h2><div class="muted" style="font-size:13.5px;margin-top:3px">${esc(facts)}</div>
    <div class="chips"><span class="chip">${on ? `Asking ${usd(s.list_price)}` : s.status === "sold" ? `Sold${s.last_sold_date ? " " + day(String(s.last_sold_date).slice(0, 10)) : ""}` : "Not for sale"}</span>${on && s.dom != null ? `<span class="chip">${s.dom} days listed</span>` : ""}
    ${aduText ? `<span class="chip ${a.status === "existing" ? "adu" : "w"}">${esc(aduText)}</span>` : ""}${link ? `<a class="chip" href="${link}" target="_blank" rel="noopener">Listing ↗</a>` : ""}<span class="chip">Checked ${day(st.ts)}</span></div></div></section>
  <section class="four" id="four"></section><p class="line" id="line"></p>
  <section class="card" style="margin-top:14px"><h3>Cautious, expected and good cases</h3><p class="sub">Each case moves rent, vacancy, costs and growth together, at the price and loan set below.</p><div class="scroll" id="cases"></div></section>
  <h2>Try your own numbers</h2><section class="card"><div class="ctl" id="ctl"></div></section>
  <h2>Where the money goes</h2><div class="grid">
    <section class="card s6"><h3>Sale price: how sure is it?</h3><p class="sub" id="valsub"></p><div id="cVal"></div></section>
    <section class="card s6"><h3>Rent by unit</h3><p class="sub" id="rentsub"></p><div id="cRent"></div></section>
    <section class="card s12"><h3>A month in year one</h3><p class="sub">From full rent down to what lands in, or leaves, your account.</p><div id="cFall"></div></section>
    <section class="card s6"><h3>What price makes it work?</h3><p class="sub">Monthly cash flow at each purchase price, with your loan terms.</p><div id="cOffer"></div></section>
    <section class="card s6"><h3>Where the return comes from</h3><p class="sub" id="wealthsub"></p><div id="cWealth"></div></section></div>
  <h2>Highest price for each goal</h2><section class="card scroll" id="goals"></section>
  <h2>The evidence</h2><div class="grid"><section class="card s12"><h3>Nearby sales</h3><p class="sub" id="compsub"></p><div id="cComps"></div><div class="scroll" id="tComps"></div></section>
    <section class="card s12"><h3>Nearby rentals</h3><p class="sub" id="rcompsub"></p><div class="scroll" id="tRent"></div></section></div>
  <div id="checks"></div>
  <section class="card" style="margin-top:12px"><details><summary>Year by year</summary><div class="scroll" id="years"></div></details>
    <details><summary>Every cost and where it comes from</summary><div class="scroll" id="srcs"></div></details>
    <details id="fix"><summary>Correct the facts and run it again</summary>${fixForm(s, a)}</details>
    <details><summary>Remove this home</summary><p class="sub">Deletes the saved analysis from your dashboard.</p><button class="btn ghost" id="del">Remove</button></details></section>`;
  controls(); fixed(); draw();
  $("fixgo").onclick = rerun; $("del").onclick = remove;
}
function fixForm(s, a) {
  const f = (k, l, v) => `<label>${l}<input inputmode="decimal" data-f="${k}" value="${v == null ? "" : esc(+v)}"></label>`;
  return `<div class="facts">${f("sqft", "Living area (sq ft)", s.sqft)}${f("beds", "Bedrooms", s.beds)}${f("baths", "Bathrooms", s.baths)}${f("year_built", "Year built", s.year_built)}
    <label>ADU on site<select data-f="adu"><option value="">As detected</option><option value="existing"${a.by_user && a.status === "existing" ? " selected" : ""}>Yes, exists</option><option value="none"${a.by_user && a.status === "none" ? " selected" : ""}>No</option></select></label>
    ${f("adu_sqft", "ADU size (sq ft)", a.sqft)}${f("adu_beds", "ADU bedrooms", a.beds)}<label>ADU in living area?<select data-f="adu_included"><option value="">Unknown</option><option value="1"${a.included_in_sqft === true ? " selected" : ""}>Yes</option><option value="0"${a.included_in_sqft === false ? " selected" : ""}>No, extra</option></select></label></div>
    <button class="btn" id="fixgo" style="margin-top:14px">Run again</button>`;
}
function rerun() {
  const ov = {}; const was = cur.subject, a = was.adu || {};
  $("fix").querySelectorAll("[data-f]").forEach(e => { const k = e.dataset.f, v = e.value.trim().replace(/,/g, ""); if (v === "") return;
    if (k === "adu") ov.adu = v; else if (k === "adu_included") ov.adu_included = v === "1";
    else if (isFinite(+v) && (k.startsWith("adu_") ? +v !== a[k.slice(4)] || ov.adu : +v !== +was[k])) ov[k] = +v; });
  if (!ov.adu && ["adu_sqft", "adu_beds"].some(k => k in ov)) ov.adu = "existing";
  if (!ov.adu && a.status === "existing" && "adu_included" in ov && ov.adu_included !== a.included_in_sqft) ov.adu = "existing";
  if (!ov.adu) delete ov.adu_included;
  scrollTo({ top: 0, behavior: "smooth" }); start(cur.request.text, Object.assign({}, cur.request.overrides, ov));
}
async function remove() {
  if (!confirm("Remove this analysis from your dashboard?")) return;
  const id = [...crypto.getRandomValues(new Uint8Array(8))].map(b => b.toString(16).padStart(2, "0")).join("");
  const r = await gh("/actions/workflows/analyze.yml/dispatches", { method: "POST", body: JSON.stringify({ ref: "main", inputs: { job: id, box: await seal({ op: "delete", id: cur.job }) } }) }).catch(() => null);
  if (!r || !r.ok) return fail("Could not remove it: GitHub refused the request.");
  $("out").innerHTML = ""; const c = document.querySelector(`[data-id="${cur.job}"]`); if (c) c.remove(); cur = null;
}
/* ---------- controls ---------- */
function controls() {
  const p0 = Deal.startPrice(cur), rents = () => Deal.rents(cur, o.aduOn).reduce((a, u) => a + u.rent, 0), r0 = rents();
  const C = [["price", "Purchase price", p0 * .5, p0 * 1.3, 1000, usd], ["rent", "Total monthly rent", r0 * .6, r0 * 1.4, 25, usd], ["downPct", "Down payment", .1, 1, .05, v => v >= .999 ? "All cash" : pct(v, 0)],
    ["rate", "Mortgage rate", .03, .1, .00125, v => pct(v, 2)], ["holdYears", "Years you keep it", 1, 30, 1, v => v], ["appreciation", "Home price growth a year", -.02, .07, .0025, v => pct(v, 2)],
    ["rentGrowth", "Rent growth a year", 0, .06, .0025, v => pct(v, 2)], ["vacancyPct", "Time empty", 0, .15, .005, pct], ["upkeep", "Upkeep and repair fund, a month", 0, o.upkeep0 * 2.5, 25, usd]];
  $("ctl").innerHTML = C.map(([k, l, a, b, st]) => `<label><span class="t">${l}<b id="v_${k}"></b></span><input type="range" id="c_${k}" min="${a}" max="${b}" step="${st}"></label>`).join("") +
    `<div><span class="muted" style="font-size:12.5px">Property manager</span><br><span class="seg" id="sg_m"><button data-v="1">Hire one</button><button data-v="0">Self-manage</button></span></div>` +
    (Deal.hasAdu(cur) && cur.rent_whole ? `<div><span class="muted" style="font-size:12.5px">ADU</span><br><span class="seg" id="sg_a"><button data-v="1">Rent it out</button><button data-v="0">One tenant for all</button></span></div>` : "");
  const mg = o.mgmtPct;
  const sync = () => { C.forEach(([k, , , , , f]) => { const v = k === "rent" ? (o.rent || rents()) : o[k]; $("c_" + k).value = v; $("v_" + k).textContent = f(v); });
    [["sg_m", o.mgmtPct > 0], ["sg_a", o.aduOn]].forEach(([id, on]) => { if ($(id)) $(id).querySelectorAll("button").forEach(b => b.setAttribute("aria-pressed", String((b.dataset.v === "1") === on))); }); };
  C.forEach(([k]) => $("c_" + k).oninput = e => { o[k] = +e.target.value; sync(); draw(); });
  const seg = (id, fn) => { if ($(id)) $(id).onclick = e => { const b = e.target.closest("button"); if (b) { fn(b.dataset.v === "1"); sync(); draw(); } }; };
  seg("sg_m", y => o.mgmtPct = y ? (mg || .08) : 0); seg("sg_a", y => { o.aduOn = y; o.rent = null; }); sync();
}
/* ---------- drawing ---------- */
const tip = $("tip");
addEventListener("pointermove", e => hover(e)); addEventListener("pointerdown", e => hover(e));
function hover(e) { const m = e.target.closest && e.target.closest("[data-t]"); if (!m) { tip.style.opacity = 0; return; }
  tip.textContent = m.dataset.t; tip.style.opacity = 1; const w = tip.offsetWidth, h = tip.offsetHeight;
  tip.style.left = Math.min(innerWidth - w - 8, Math.max(8, e.clientX - w / 2)) + "px"; tip.style.top = (e.clientY - h - 14 < 4 ? e.clientY + 18 : e.clientY - h - 14) + "px"; }
const widthOf = id => Math.max(280, Math.round($(id).clientWidth || 340));
const svg = (w, h, body, label) => `<svg viewBox="0 0 ${w} ${h}" width="${w}" height="${h}" role="img" aria-label="${esc(label)}">${body}</svg>`;
const tx = (x, y, s, a = "start", c = "") => `<text x="${x}" y="${y}" text-anchor="${a}" class="${c}">${esc(s)}</text>`;
const nice = (lo, hi, n) => { const st = (hi - lo) / n, p = Math.pow(10, Math.floor(Math.log10(st))), m = [1, 2, 2.5, 5, 10].find(k => k * p >= st) * p, a = []; for (let x = Math.ceil(lo / m) * m; x <= hi + m * 1e-6; x += m) a.push(Math.abs(x) < m * 1e-6 ? 0 : x); return a; };
const bar = (x, y, w, h, r, fill, t, right) => { r = Math.min(r, h / 2, w); const d = right ? `M${x} ${y}h${w - r}q${r} 0 ${r} ${r}v${h - 2 * r}q0 ${r} ${-r} ${r}h${-(w - r)}z` : `M${x} ${y + h}v${-(h - r)}q0 ${-r} ${r} ${-r}h${w - 2 * r}q${r} 0 ${r} ${r}v${h - r}z`; return `<path d="${d}" fill="${fill}" data-t="${esc(t)}"/>`; };
function draw() {
  const uk = o.upkeep0 ? o.upkeep / o.upkeep0 : 1; o.maintenanceAnnual = o.m0 * uk; o.capexAnnual = o.x0 * uk;
  const st = cur, v = st.value, i = Deal.inputs(st, o), R = F.analyze(i), sc = F.scenarios(i), on = Deal.listed(st);
  const us = Deal.rents(st, o.aduOn), base = us.reduce((a, u) => a + u.rent, 0), rent = R.grossRent / 12, rg = i.ranges.rent;
  const cf = R.cashFlowMonthly, sign = x => x >= 0 ? "good" : "bad";
  $("four").innerHTML = [["Likely sale price", big(v.value), `80% range ${big(v.low)} to ${big(v.high)}`],
    ["Realistic rent", r10(rent) + "<span style='font-size:.5em;font-weight:600'> /mo</span>", us.length > 1 ? us.map(u => `${esc(u.name)} ${r10(u.rent * rent / base)}`).slice(0, 4).join(" + ") : `80% range ${r10(rg[0])} to ${r10(rg[1])}`],
    ["Cap rate", pct(R.capRate), `${pct(R.capRates.onPrice.afterReserves)} after saving for big repairs`],
    ["Return on your cash", R.irr.levered == null ? "Loses it all" : pct(R.irr.levered) + "<span style='font-size:.5em;font-weight:600'> /yr</span>", `over ${o.holdYears} years, sale included; ${pct(R.cashOnCash)} cash in year one`]]
    .map(([l, a, x]) => `<div class="card"><div class="l">${l}</div><div class="v">${a}</div><div class="x">${x}</div></div>`).join("");
  const be = F.solve(i, { cashFlow: 0 });
  $("line").innerHTML = `At <b>${usd(i.price)}</b> with ${o.downPct >= .999 ? "all cash" : pct(o.downPct, 0) + " down"} (${big(R.cashInvested.total)} in), this home ${cf >= 0 ? `pays you <b class="good">${r10(cf)}</b>` : `costs you <b class="bad">${r10(-cf)}</b>`} a month after every bill and a repair fund.` +
    (be.price ? ` It breaks even at <b>${big(be.price)}</b>${on ? `, ${pct(Math.abs(be.price / st.subject.list_price - 1), 0)} ${be.price < st.subject.list_price ? "below" : "above"} asking` : ""}.` : " No price makes it break even with this loan.");
  const row = (l, f) => `<tr><td>${l}</td>${["bear", "base", "bull"].map(k => `<td>${f(sc[k].result, sc[k].inputs)}</td>`).join("")}</tr>`;
  $("cases").innerHTML = `<table class="fit"><thead><tr><th></th><th>Cautious</th><th>Expected</th><th>Good</th></tr></thead><tbody>${row("Rent a month", r => r10(r.grossRent / 12))}${row("Cap rate", r => pct(r.capRate))}${row("Cash flow a month", r => `<span class="${sign(r.cashFlow)}">${r10(r.cashFlowMonthly)}</span>`)}${row("Home price growth", (r, x) => pct(x.appreciation))}${row(`Return a year, ${o.holdYears} years`, r => r.irr.levered == null ? "Loses it all" : pct(r.irr.levered))}</tbody></table>`;
  valueChart(); rentChart(us, rent / base); fall(R); offer(i, be); wealth(i, R); goals(i);
  $("years").innerHTML = `<table><thead><tr>${["Year", "Rent", "Running costs", "Repair fund", "Loan payments", "Cash flow", "Loan left", "Home value"].map(h => `<th>${h}</th>`).join("")}</tr></thead><tbody>${R.years.map(y => `<tr><td>${y.year}</td><td>${usd(y.rent)}</td><td>${usd(y.opex)}</td><td>${usd(y.capexReserve)}</td><td>${usd(y.debtService)}</td><td class="${sign(y.cashFlow)}">${usd(y.cashFlow)}</td><td>${usd(y.balance)}</td><td>${usd(y.value)}</td></tr>`).join("")}</tbody></table>`;
}
function valueChart() {
  const v = cur.value, s = cur.subject, on = Deal.listed(cur), W = widthOf("cVal"), rows = [["Likely price", v.value, v.low, v.high, "var(--blue)"]];
  if (v.blend || v.capped) rows.push(["Nearby sales only", v.model.value, v.model.low, v.model.high, "var(--slate)"]);
  const all = rows.flatMap(r => [r[2], r[3]]).concat(on ? [s.list_price] : [], o.price), lo = Math.min(...all) * .97, hi = Math.max(...all) * 1.03, X = q => 8 + (q - lo) / (hi - lo) * (W - 16);
  const H = rows.length * 58 + 48; let b = "";
  nice(lo, hi, W < 420 ? 3 : 5).forEach(t => b += `<line x1="${X(t)}" x2="${X(t)}" y1="20" y2="${H - 24}" stroke="var(--grid)"/>` + tx(X(t), H - 8, big(t), "middle"));
  rows.forEach((r, k) => { const y = 34 + k * 58; b += tx(8, y, r[0], "start", "k") + `<rect x="${X(r[2])}" y="${y + 10}" width="${X(r[3]) - X(r[2])}" height="12" rx="6" fill="${r[4]}" opacity=".42" data-t="${esc(`${r[0]}\n80% range ${usd(r[2])} to ${usd(r[3])}`)}"/><circle cx="${X(r[1])}" cy="${y + 16}" r="7" fill="${r[4]}" stroke="#101b2b" stroke-width="2" data-t="${esc(`${r[0]}: ${usd(r[1])}`)}"/>`; });
  if (on) b += `<line x1="${X(s.list_price)}" x2="${X(s.list_price)}" y1="18" y2="${H - 24}" stroke="#eef4fc" stroke-width="1.5" stroke-dasharray="6 4"/>` + tx(X(s.list_price), 12, "Asking " + big(s.list_price), X(s.list_price) > W * .75 ? "end" : X(s.list_price) < W * .25 ? "start" : "middle", "k");
  $("cVal").innerHTML = svg(W, H, b, "Likely sale price and range");
  const m = v.market || {}, w = v.blend && v.blend.ask_weight;
  $("valsub").textContent = v.capped ? "Set by a price-restricted program, not by the market. The grey bar shows similar homes without that limit." : `Tested on ${v.n_sales.toLocaleString()} nearby sales, the typical miss is ${pct(v.median_miss)}.` + (!v.capped && m.median_sale_to_ask ? ` Homes here typically close at ${pct(m.median_sale_to_ask, 0)} of asking.` : "") + (w != null ? ` The asking price carries ${pct(w, 0)} of the weight.` : "");
}
function rentChart(us, k) {
  const tot = us.reduce((a, u) => a + u.rent, 0), col = (u, j) => cur.units[j] && cur.units[j].type === "adu" && us.length > 1 ? COL.adu : ["var(--blue)", "var(--green)", "var(--orange)", "var(--slate)"][cur.units[j] && cur.units[j].type === "multi" ? j % 4 : 0];
  let h = us.length > 1 ? `<div class="leg">${us.map((u, j) => `<span><i style="background:${col(u, j)}"></i>${esc(u.name)}</span>`).join("")}</div><div class="tall">${us.map((u, j) => `<div style="flex:${u.rent};background:${col(u, j)}" data-t="${esc(`${u.name}: ${r10(u.rent * k)} a month, ${pct(u.rent / tot, 0)}`)}">${u.rent / tot > .16 ? r10(u.rent * k) : ""}</div>`).join("")}</div>` : "";
  h += `<div class="scroll"><table class="fit"><thead><tr><th>Unit</th><th>Rent</th><th>80% range</th><th>Comps</th></tr></thead><tbody>${us.map((u, j) => { const x = us === cur.rent.units ? cur.units[j] : cur.subject; return `<tr><td>${esc(u.name)}<span class="muted"> · ${x.beds != null ? (+x.beds === 0 ? "studio" : +x.beds + " bd") + ", " : ""}${Math.round(x.sqft).toLocaleString()} sq ft</span></td><td>${r10(u.rent * k)}</td><td>${r10(u.low * k)} to ${r10(u.high * k)}</td><td>${u.n_comps}</td></tr>`; }).join("")}</tbody></table></div>`;
  $("cRent").innerHTML = h;
  let sub = "Expected signed rent for a new one-year lease, not the asking rent.";
  if (Deal.hasAdu(cur) && cur.rent_whole && o.aduOn) { const add = cur.rent.units.reduce((a, u) => a + u.rent, 0) - cur.rent_whole.rent; sub = `Renting the ADU separately ${add >= 0 ? "adds" : "loses"} about ${r10(Math.abs(add))} a month compared with one tenant for everything.`; }
  $("rentsub").textContent = sub;
}
function fall(R) {
  const m = x => x / 12, P = R.opex, items = [["Full rent", m(R.grossIncome), "in"], ["Empty or unpaid", -m(R.vacancyAndCredit)], ["Property tax", -m(P.propertyTax)], ["Insurance", -m(P.insurance)], ["Upkeep", -m(P.maintenance)],
    ["Manager and leasing", -m(P.management + P.leasing)], ["HOA, utilities, other", -m(P.hoa + P.utilities + P.other)], ["Operating income", m(R.noi.beforeReserves), "sum"], ["Repair fund", -m(P.capexReserve)], ["Mortgage", -m(R.debtService)], ["Cash flow", R.cashFlowMonthly, "end"]]
    .filter(x => x[2] || Math.abs(x[1]) >= 1);
  const W = widthOf("cFall"), L = W < 480 ? 126 : 158, right = 66, rh = 27, H = items.length * rh + 6; let run = 0, lo = 0, hi = 0;
  const pos = items.map(([l, v, k]) => { let a, b; if (k) { a = 0; b = v; run = v; } else { a = run; b = run + v; run = b; } lo = Math.min(lo, a, b); hi = Math.max(hi, a, b); return [l, v, k, a, b]; });
  const X = q => L + (q - lo) / (hi - lo) * (W - L - right); let g = `<line x1="${X(0)}" x2="${X(0)}" y1="0" y2="${H}" stroke="#3a4d66"/>`;
  pos.forEach(([l, v, k, a, b], j) => { const y = j * rh + 5, x = X(Math.min(a, b)), w = Math.max(2, Math.abs(X(b) - X(a))), c = k === "end" ? (v >= 0 ? "var(--good)" : "var(--bad)") : k ? "var(--blue)" : "var(--slate)";
    g += tx(0, y + 13, l, "start", k ? "k" : "") + `<rect x="${x}" y="${y}" width="${w}" height="17" rx="4" fill="${c}" data-t="${esc(`${l}: ${usd(v)} a month\n${usd(v * 12)} a year`)}"/>` + tx(Math.max(X(a), X(b)) + 7, y + 13, usd(v), "start", k ? "k" : ""); });
  $("cFall").innerHTML = svg(W, H, g, "Monthly rent, costs and cash flow");
}
function axes(W, H, X, Y, xt, yt, fx, fy, L, B) { let g = ""; yt.forEach(t => g += `<line x1="${L}" x2="${W - 6}" y1="${Y(t)}" y2="${Y(t)}" stroke="${t === 0 ? "#4b6180" : "var(--grid)"}"/>` + tx(L - 7, Y(t) + 4, fy(t), "end")); xt.forEach(t => g += tx(X(t), H - B + 18, fx(t), "middle")); return g; }
function offer(i, be) {
  const W = widthOf("cOffer"), H = 250, L = 58, B = 26, p0 = Deal.startPrice(cur), lo = Math.min(p0 * .5, (be.price || p0) * .9), hi = p0 * 1.2, n = 40, pts = [];
  for (let k = 0; k <= n; k++) { const p = lo + (hi - lo) * k / n; pts.push([p, F.analyze({ ...i, price: p }).cashFlowMonthly]); }
  const ys = pts.map(p => p[1]).concat(0), y0 = Math.min(...ys), y1 = Math.max(...ys), pad = (y1 - y0) * .1, X = q => L + 8 + (q - lo) / (hi - lo) * (W - L - 24), Y = q => 26 + (y1 + pad - q) / (y1 - y0 + 2 * pad) * (H - B - 30);
  let g = axes(W, H, X, Y, nice(lo, hi, W < 420 ? 3 : 5), nice(y0, y1, 4), big, usd, L, B);
  const now = F.analyze(i).cashFlowMonthly;
  g += `<path d="M${pts.map(p => X(p[0]).toFixed(1) + " " + Y(p[1]).toFixed(1)).join("L")}" fill="none" stroke="var(--blue)" stroke-width="2" stroke-linecap="round"/>`;
  const px = Math.min(Math.max(i.price, lo), hi);
  g += `<line x1="${X(px)}" x2="${X(px)}" y1="20" y2="${H - B}" stroke="#eef4fc" stroke-width="1.5" stroke-dasharray="6 4"/>` + tx(X(px), 12, "Your price " + big(i.price), X(px) > W * .7 ? "end" : "middle", "k") + `<circle cx="${X(px)}" cy="${Y(now)}" r="6" fill="var(--blue)" stroke="#101b2b" stroke-width="2"/>`;
  if (be.price && be.price > lo && be.price < hi) g += `<circle cx="${X(be.price)}" cy="${Y(0)}" r="6" fill="var(--good)" stroke="#101b2b" stroke-width="2"/>` + tx(X(be.price) + 9, Y(0) - 9, "Breaks even " + big(be.price), X(be.price) > W * .62 ? "end" : "start", "k");
  const bw = (W - L - 24) / n; pts.forEach(p => g += `<rect x="${X(p[0]) - bw / 2}" y="20" width="${bw}" height="${H - B - 20}" fill="transparent" data-t="${esc(`${usd(p[0])}: ${usd(p[1])} a month`)}"/>`);
  $("cOffer").innerHTML = svg(W, H, g, "Monthly cash flow by purchase price");
}
function wealth(i, R) {
  const W = widthOf("cWealth"), P = R.profit.parts, rows = [["Rent after all costs", P.cashFlow], ["Loan paid down", P.principalPaydown], ["Home price growth", P.appreciation], ["Buying and selling costs", P.costs], ["Total gain", R.profit.total, 1]];
  const L = W < 420 ? 128 : 160, right = 62, lo = Math.min(0, ...rows.map(r => r[1])), hi = Math.max(1, ...rows.map(r => r[1])), room = lo < 0 ? 56 : 0, X = q => L + room + (q - lo) / (hi - lo) * (W - L - right - room), H = rows.length * 38 + 4;
  let g = `<line x1="${X(0)}" x2="${X(0)}" y1="0" y2="${H}" stroke="#4b6180"/>`;
  rows.forEach(([l, v, t], j) => { const y = j * 38 + 8, a = X(Math.min(0, v)), w = Math.max(2, Math.abs(X(v) - X(0))); g += tx(0, y + 14, l, "start", t ? "k" : "") + `<rect x="${a}" y="${y}" width="${w}" height="20" rx="4" fill="${t ? "var(--blue)" : v < 0 ? "var(--orange)" : "var(--green)"}" data-t="${esc(`${l}: ${usd(v)} over ${i.holdYears} years`)}"/>` + (v < 0 ? tx(a - 6, y + 14, big(v), "end", "k") : tx(X(v) + 6, y + 14, big(v), "start", "k")); });
  $("cWealth").innerHTML = svg(W, H, g, "Sources of total gain");
  const flat = F.analyze({ ...i, appreciation: 0 }).irr.levered;
  $("wealthsub").textContent = `Totals over ${i.holdYears} years on ${big(R.cashInvested.total)} invested. If prices never rise, the return is ${flat == null ? "a total loss" : pct(flat) + " a year"}.`;
}
function goals(i) {
  const ask = Deal.listed(cur) ? cur.subject.list_price : cur.value.value, w = Deal.listed(cur) ? "asking" : "the estimate";
  const G = [["Breaks even every month", { cashFlow: 0 }], ["Rent covers the loan 1.25 times", { dscr: 1.25 }], ["5% cap rate", { capRate: .05 }], ["6% cap rate", { capRate: .06 }], ["8% return a year on your cash", { irr: .08 }, { marketValue: cur.value.value }]];
  $("goals").innerHTML = `<table class="fit"><thead><tr><th>Goal</th><th>Pay at most</th><th>Compared with ${w}</th></tr></thead><tbody>${G.map(([l, t, x]) => { const s = F.solve({ ...i, ...(x || {}) }, t), d = s.price && s.price / ask - 1; return `<tr><td>${l}</td><td>${s.price ? big(s.price) : s.reason === "always_met" ? "Any price" : "No price works"}</td><td>${s.price ? (d >= 0 ? pct(d, 0) + " above" : pct(-d, 0) + " below") : ""}</td></tr>`; }).join("")}</tbody></table><p class="sub" style="margin:10px 0 0">The return goal assumes the home is worth ${big(cur.value.value)} whatever you pay for it.</p>`;
}
/* ---------- parts that do not change with the sliders ---------- */
function fixed() {
  const st = cur, s = st.subject, v = st.value, R = st.rent;
  $("compsub").textContent = `Closest of ${v.n_sales.toLocaleString()} sales within ${v.radius_mi} mile${v.radius_mi > 1 ? "s" : ""}. “As this home” moves each sale to today's prices and to this home's size and features.`;
  const c = v.comps, W = widthOf("cComps"), H = 260, L = 54, B = 26, xs = c.map(k => k.sqft).concat(s.sqft), ys = c.map(k => k.price).concat(v.low, v.high), x0 = Math.min(...xs) * .94, x1 = Math.max(...xs) * 1.05, y0 = Math.min(...ys) * .94, y1 = Math.max(...ys) * 1.04;
  const X = q => L + 8 + (q - x0) / (x1 - x0) * (W - L - 22), Y = q => 14 + (y1 - q) / (y1 - y0) * (H - B - 22);
  let g = axes(W, H, X, Y, nice(x0, x1, W < 420 ? 3 : 6), nice(y0, y1, 4), q => q.toLocaleString() + " sq ft", big, L, B);
  g += `<line x1="${X(s.sqft)}" x2="${X(s.sqft)}" y1="${Y(v.low)}" y2="${Y(v.high)}" stroke="var(--orange)" stroke-width="3" opacity=".55"/>`;
  c.forEach(k => g += `<circle cx="${X(k.sqft)}" cy="${Y(k.price)}" r="6" fill="var(--blue)" stroke="#101b2b" stroke-width="2" data-t="${esc(`${(k.address || "").split(",")[0]}\n${usd(k.price)} on ${day(k.date)}\n${k.sqft.toLocaleString()} sq ft, ${k.dist_mi} mi away`)}"/>`);
  g += `<path d="M${X(s.sqft)} ${Y(v.value) - 9}l9 9l-9 9l-9 -9z" fill="var(--orange)" stroke="#101b2b" stroke-width="2" data-t="${esc(`This home: ${usd(v.value)}`)}"/>`;
  $("cComps").innerHTML = `<div class="leg"><span><i style="background:var(--blue);border-radius:50%"></i>Nearby sale</span><span><i style="background:var(--orange);transform:rotate(45deg)"></i>This home, likely price and range</span></div>` + svg(W, H, g, "Sale price by living area");
  const a = (u, t) => safeUrl(u) ? `<a href="${safeUrl(u)}" target="_blank" rel="noopener">${esc(t)}</a>` : esc(t), bb = k => `${k.beds != null ? +k.beds : "–"} / ${k.baths != null ? +k.baths : "–"}`;
  $("tComps").innerHTML = `<table><thead><tr>${["Address", "Sold", "Price", "As this home", "Sq ft", "Bd / ba", "Miles"].map(h => `<th>${h}</th>`).join("")}</tr></thead><tbody>${c.map(k => `<tr><td>${a(k.url, (k.address || "").split(",")[0])}${k.adu ? " <span class='chip adu'>ADU</span>" : ""}</td><td>${day(k.date)}</td><td>${usd(k.price)}</td><td>${big(k.adjusted)}</td><td>${(k.sqft || 0).toLocaleString()}</td><td>${bb(k)}</td><td>${k.dist_mi}</td></tr>`).join("")}</tbody></table>`;
  const mk = R.market || {}, z = mk.zori_latest;
  $("rcompsub").textContent = "Current asking rents most like each unit." + (typeof z === "number" ? ` Zillow's typical rent in this area is ${r10(z)}${typeof mk.zori_yoy === "number" ? `, ${mk.zori_yoy >= 0 ? "up" : "down"} ${pct(Math.abs(mk.zori_yoy))} in a year` : ""}.` : "");
  $("tRent").innerHTML = R.units.map(u => `<h3 style="margin-top:14px">${esc(u.name)}</h3><table><thead><tr>${["Address", "Asking rent", "Sq ft", "Bd / ba", "Miles", "Days listed"].map(h => `<th>${h}</th>`).join("")}</tr></thead><tbody>${(u.comps || []).slice(0, 8).map(k => `<tr><td>${a(k.url, (k.address || "Listing").split(",")[0])}</td><td>${usd(k.rent)}</td><td>${k.sqft ? Math.round(k.sqft).toLocaleString() : "–"}</td><td>${bb(k)}</td><td>${k.dist_mi == null ? "–" : (+k.dist_mi).toFixed(1)}</td><td>${k.days_old ?? "–"}</td></tr>`).join("") || `<tr><td colspan="6">No similar rentals listed nearby: based on area averages.</td></tr>`}</tbody></table>`).join("");
  const cg = st.costs.rent_growth_cap || {}, src = u => safeUrl(u) ? ` <a href="${safeUrl(u)}" target="_blank" rel="noopener">Source</a>` : "";
  const rules = (cg.units || []).filter(u => u.why).map(u => `<b>${esc(u.unit)}:</b> ${typeof u.cap_now === "number" ? `rent can rise at most ${pct(u.cap_now)} a year for a sitting tenant. ` : ""}${esc(u.why)}.`)
    .concat((cg.rules || []).filter(r => r.applies !== "no").map(r => `<b>${esc(r.name)}:</b> ${esc(r.formula || "")}${r.exemptions ? `. Exempt: ${esc(r.exemptions)}` : ""}.${src(r.source)}`.replace("..", ".")));
  const ad = s.adu || {}, warn = [...(s.warnings || []), ...(st.notes || []), ...(v.warnings || []), ...(R.warnings || [])];
  if ((ad.evidence || []).length) warn.unshift(`The listing's words about a second unit: ${ad.evidence.slice(0, 3).map(e => "“" + e + "”").join(", ")}.`);
  const est = Object.entries(s.estimates || {}).filter(e => e[1]).map(([k, x]) => `${k} ${big(typeof x === "number" ? x : x.value)}`);
  if (est.length) warn.push("For comparison only, not used here: " + est.slice(0, 4).join(", ") + ".");
  $("checks").innerHTML = `<div class="grid" style="margin-top:12px"><section class="card ${rules.length ? "s6" : "s12"}"><h3>Check before you offer</h3><ul class="notes">${[...new Set(warn)].map(w => `<li>${esc(w)}</li>`).join("")}<li>Get an insurance quote and read the current lease, if there is one. Both can change these numbers a lot.</li></ul></section>${rules.length ? `<section class="card s6"><h3>Local rent rules</h3><ul class="notes">${rules.map(r => `<li>${r}</li>`).join("")}</ul></section>` : ""}</div>`;
  const NAME = { property_tax_rate: "Property tax rate", property_tax_fixed: "Fixed parcel taxes, a year", insurance_annual: "Insurance, a year", maintenance_annual: "Upkeep, a year", capex_annual: "Big-repair fund, a year", vacancy: "Time empty", credit_loss: "Unpaid rent", management_pct: "Property manager", leasing_fee_months: "Leasing fee, months of rent", tenancy_years: "Typical stay, years", utilities_month: "Utilities you pay, a month", hoa_month: "HOA, a month", other_annual: "Other, a year", closing_pct: "Buying costs", selling_pct: "Selling costs", mortgage_rate: "Mortgage rate", rent_growth: "Rent growth", appreciation: "Home price growth", expense_growth: "Cost growth", insurance_growth: "Insurance growth" };
  const val = x => x == null ? "–" : Math.abs(x) < 0.2 && x !== 0 ? pct(x, 2) : Math.abs(x) >= 20 ? usd(x) : String(x);
  $("srcs").innerHTML = `<table><thead><tr><th>Cost</th><th>Used</th><th>Range</th><th style="text-align:left">Basis</th></tr></thead><tbody>${Object.entries(NAME).filter(([k]) => st.costs[k]).map(([k, n]) => { const e = st.costs[k]; return `<tr><td>${n}</td><td>${val(e.value)}</td><td>${val(e.low)} to ${val(e.high)}</td><td class="wrapt">${esc(e.note)} ${safeUrl(e.source) ? `<a href="${safeUrl(e.source)}" target="_blank" rel="noopener">Source</a>` : ""}</td></tr>`; }).join("")}</tbody></table>`;
}
/* ---------- start ---------- */
$("go").onsubmit = e => { e.preventDefault(); start($("q").value); };
let rz; addEventListener("resize", () => { clearTimeout(rz); rz = setTimeout(() => { if (cur) { draw(); fixed(); } }, 150); });
window.RA = { show, seal, unseal };          // used by the page test
dash.unlocked.then(async () => {
  let q = null; try { q = sessionStorage.getItem("ra_q"); sessionStorage.removeItem("ra_q"); } catch (e) {}
  const job = JSON.parse(store.get("ra_job") || "null"), ix = await list();
  if (q) { $("q").value = q; start(q); }
  else if (job && Date.now() - job.at < 16 * 6e4) follow(job);
  else if (ix && ix.items.length && !cur) openJob(ix.items[0].id);
});
})();
