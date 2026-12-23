/* One place that turns a server result into finance.js inputs, used by the page and by the hub numbers. */
(function (root, factory) {
  var F = typeof require === "function" ? require("./finance.js") : root.Finance, api = factory(F);
  if (typeof module === "object" && module.exports) module.exports = api;
  root.Deal = api;
})(typeof globalThis !== "undefined" ? globalThis : this, function (F) {
  "use strict";
  function listed(st) { var s = st.subject; return s.list_price && (s.status === "for_sale" || s.status === "pending"); }
  function startPrice(st) { return Math.round(listed(st) ? st.subject.list_price : st.value.value); }
  function hasAdu(st) { return st.units.some(function (u) { return u.type === "adu"; }); }
  /* aduOn=false: the whole property goes to one tenant, ADU included in their home */
  function rents(st, aduOn) {
    return aduOn === false && st.rent_whole ? [st.rent_whole] : st.rent.units;
  }
  function inputs(st, o) {
    o = o || {};
    var us = rents(st, o.aduOn), tot = us.reduce(function (a, u) { return a + u.rent; }, 0);
    var k = o.rent ? o.rent / tot : 1, caps = (st.costs.rent_growth_cap || {}).units || [];
    var units = us.map(function (u, i) {
      var c = caps[i] || caps[0], out = { name: u.name, rentMonthly: u.rent * k };
      if (c && c.cap !== undefined) out.growthCap = c.cap;
      return out;
    });
    var lo = us.reduce(function (a, u) { return a + u.low; }, 0) * k, hi = us.reduce(function (a, u) { return a + u.high; }, 0) * k;
    // Units do not all miss the same way: the total's range is narrower than the sum of the ranges
    if (us.length > 1) {
      var q = function (side) { return Math.sqrt(us.reduce(function (a, u) { return a + Math.pow((u[side] - u.rent) * k, 2); }, 0)); };
      var t = tot * k; lo = (lo + t - q("low")) / 2; hi = (hi + t + q("high")) / 2;
    }
    var over = { price: o.price || startPrice(st), units: units, downPct: o.downPct === undefined ? 0.25 : o.downPct,
                 holdYears: o.holdYears || 10, ranges: { rent: [lo, hi] } };
    ["rate", "mgmtPct", "vacancyPct", "appreciation", "rentGrowth", "insuranceAnnual", "rehab", "maintenanceAnnual", "capexAnnual", "incomeTax", "marketValue"].forEach(function (f) {
      if (o[f] !== undefined && o[f] !== null) over[f] = o[f];
    });
    if (o.aduOn === false) over.utilitiesMonthly = 0;
    return F.fromAssumptions(st.costs, over);
  }
  function hub(st) {
    var i = inputs(st), r = F.analyze(i), be = F.solve(i, { cashFlow: 0 });
    return { price: i.price, rent: r.grossRent / 12, cap: r.capRate, cashFlow: r.cashFlowMonthly, coc: r.cashOnCash, irr: r.irr.levered, breakEven: be.price };
  }
  return { listed: listed, startPrice: startPrice, hasAdu: hasAdu, rents: rents, inputs: inputs, hub: hub };
});
