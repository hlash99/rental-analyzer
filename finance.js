/* Rental purchase maths. Pure, no dependencies. Browser: window.Finance; node: import or require.
 *
 * CONVENTIONS
 *  - Fractions everywhere (0.05 = 5%). Field names say Monthly or Annual. Money is nominal.
 *  - Year t rent is the rent during year t; year 1 is not grown. Flows are at year end.
 *  - NOI never contains financing. Two versions are always returned:
 *      noi.beforeReserves  excludes the capital (capex) reserve: the usual listing/broker convention
 *      noi.afterReserves   subtracts it: closer to what the owner keeps
 *    `reserveTreatment` picks which one is the headline capRate / dscr ('before' by default).
 *    Cash flow, cash-on-cash, break-even and IRR ALWAYS subtract the reserve.
 *  - Property tax = assessed value x taxRate + taxFixedAnnual. The assessed value starts at the
 *    purchase price. With taxGrowthCap (California 0.02) it grows at the cap but never sits above
 *    market value (Prop 8); with taxGrowthCap null it follows appreciation.
 *  - A rent cap binds inside a tenancy and the rent returns to market at turnover (1/tenancyYears
 *    of tenancies a year), unless vacancyDecontrol is false.
 */
(function (root, factory) {
  var api = factory();
  if (typeof module === "object" && module.exports) module.exports = api;
  root.Finance = api;
})(typeof globalThis !== "undefined" ? globalThis : this, function () {
  "use strict";

  var DEFAULTS = {
    price: 0,
    marketValue: null,        // null = worth what was paid
    rentMonthly: 0,           // used when units is empty
    units: [],                // [{name, rentMonthly, growthCap?}] growthCap null = uncapped, absent = rentGrowthCap
    otherIncomeMonthly: 0,
    downPct: 0.25,            // 1 = all cash
    rate: 0.0775,
    termYears: 30,
    pointsPct: 0,             // of the loan
    closingPct: 0.012,
    closingFixed: 0,
    rehab: 0,
    taxRate: 0.012,
    taxFixedAnnual: 0,
    taxGrowthCap: 0.02,
    insuranceAnnual: 0,
    insuranceGrowth: 0.05,
    maintenanceAnnual: 0,
    capexAnnual: 0,
    hoaMonthly: 0,
    utilitiesMonthly: 0,
    otherAnnual: 0,
    expenseGrowth: 0.03,
    vacancyPct: 0.05,
    creditLossPct: 0.01,
    mgmtPct: 0.08,            // of collected income
    leasingFeeMonths: 0.75,   // months of rent per new tenancy
    tenancyYears: 3,
    rentGrowth: 0.029,
    rentGrowthCap: null,
    vacancyDecontrol: true,
    appreciation: 0.029,
    holdYears: 10,
    sellingPct: 0.061,
    reserveTreatment: "before",
    incomeTax: null           // off unless {enabled:true, ...}; see INCOME_TAX_DEFAULTS
  };

  // Rough and optional. Every number is an assumption about one filer, not a sourced figure.
  var INCOME_TAX_DEFAULTS = {
    enabled: false,
    ordinaryRate: 0.40,       // federal + state marginal
    capitalGainRate: 0.28,    // federal long-term + NIIT + state (California taxes gains as income)
    recaptureRate: 0.34,      // federal 25% unrecaptured s.1250 + state
    buildingPct: 0.35,        // share of price that is depreciable structure
    depreciationYears: 27.5,
    losses: "suspend"         // 'suspend' = passive losses carried to later income/sale; 'use' = usable now
  };

  function num(x, d) { return typeof x === "number" && isFinite(x) ? x : d; }
  function sum(a) { return a.reduce(function (s, x) { return s + x; }, 0); }
  function div(a, b) { return b > 0 ? a / b : null; }

  function normalize(inputs) {
    var i = Object.assign({}, DEFAULTS, inputs || {});
    Object.keys(DEFAULTS).forEach(function (k) {
      // null is meaningful for taxGrowthCap (no cap), so it must not fall back to the default
      if (typeof DEFAULTS[k] === "number" && !(k === "taxGrowthCap" && i[k] === null)) i[k] = num(i[k], DEFAULTS[k]);
    });
    i.downPct = Math.min(1, Math.max(0, i.downPct));
    i.holdYears = Math.max(1, Math.round(i.holdYears));
    i.termYears = Math.max(1, i.termYears);
    i.tenancyYears = Math.max(0.5, i.tenancyYears);
    i.marketValue = num(i.marketValue, null);
    i.rentGrowthCap = num(i.rentGrowthCap, null);
    i.units = (i.units && i.units.length) ? i.units : [{ name: "Home", rentMonthly: i.rentMonthly }];
    return i;
  }

  /* ---------- loans ---------- */
  function monthlyPayment(loan, rate, years) {
    var n = Math.round(years * 12), r = rate / 12;
    if (!(loan > 0)) return 0;
    if (Math.abs(r) < 1e-12) return loan / n;
    return loan * r / (1 - Math.pow(1 + r, -n));
  }

  function amortize(loan, rate, years, maxYears) {
    var pay = monthlyPayment(loan, rate, years), n = Math.round(years * 12), r = rate / 12;
    var bal = Math.max(0, loan), out = [];
    for (var y = 1; y <= maxYears; y++) {
      var interest = 0, principal = 0;
      for (var m = (y - 1) * 12 + 1; m <= y * 12 && m <= n && bal > 0; m++) {
        var it = bal * r, pr = m === n ? bal : Math.min(bal, pay - it);
        interest += it; principal += pr; bal -= pr;
      }
      if (bal < 1e-6) bal = 0;
      out.push({ year: y, interest: interest, principal: principal, payment: interest + principal, balance: bal });
    }
    return out;
  }

  /* ---------- IRR ---------- */
  function npv(rate, flows) {
    var v = 0;
    for (var t = flows.length - 1; t >= 0; t--) v = v / (1 + rate) + flows[t];
    return v;
  }

  // {irr, reason, multiple}. irr is null when no rate above -100% makes NPV zero.
  function irrDetail(flows) {
    var pos = flows.some(function (x) { return x > 0; }), neg = flows.some(function (x) { return x < 0; });
    if (!pos || !neg) return { irr: null, reason: pos ? "no_outflow" : "never_paid_back", multiple: false };
    var grid = [], k;
    for (k = 1; k < 100; k++) grid.push(-1 + k / 100);          // -99% .. -1%
    for (k = 0; k <= 200; k++) grid.push(k / 200);              // 0 .. 100%
    for (k = 1; k <= 60; k++) grid.push(Math.pow(10, k / 20));  // up to 100,000%
    var roots = [], a = grid[0], fa = npv(a, flows);
    if (fa === 0) roots.push(a);
    for (k = 1; k < grid.length; k++) {
      var b = grid[k], fb = npv(b, flows);
      if (fb === 0) roots.push(b);
      else if (fa !== 0 && (fa < 0) !== (fb < 0)) {
        var lo = a, hi = b, flo = fa;
        for (var j = 0; j < 100; j++) {
          var mid = (lo + hi) / 2, fm = npv(mid, flows);
          if (fm === 0) { lo = hi = mid; break; }
          if ((fm < 0) === (flo < 0)) { lo = mid; flo = fm; } else hi = mid;
        }
        roots.push((lo + hi) / 2);
      }
      a = b; fa = fb;
    }
    if (!roots.length) return { irr: null, reason: "no_real_irr", multiple: false };
    roots.sort(function (x, y) { return Math.abs(x) - Math.abs(y); });
    return { irr: roots[0], reason: null, multiple: roots.length > 1 };
  }
  function irr(flows) { return irrDetail(flows).irr; }

  /* ---------- yearly paths ---------- */
  function rentPaths(i) {
    var years = i.holdYears, p = Math.min(1, 1 / i.tenancyYears), g = i.rentGrowth;
    return i.units.map(function (u) {
      var market = num(u.rentMonthly, 0) * 12, r = market, out = [market];
      var cap = u.growthCap === undefined ? i.rentGrowthCap : num(u.growthCap, null);
      for (var y = 2; y <= years; y++) {
        market *= 1 + g;
        if (cap === null || cap >= g) r = market;
        else {
          var held = Math.min(r * (1 + cap), market);
          r = i.vacancyDecontrol ? p * market + (1 - p) * held : held;
        }
        out.push(r);
      }
      return { name: u.name || "Unit", annual: out };
    });
  }

  function yearOperations(i, y, paths) {
    var rent = sum(paths.map(function (u) { return u.annual[y - 1]; }));
    var rent1 = sum(paths.map(function (u) { return u.annual[0]; }));
    var eg = Math.pow(1 + i.expenseGrowth, y - 1);
    var other = i.otherIncomeMonthly * 12 * (rent1 > 0 ? rent / rent1 : eg);
    var gross = rent + other;
    var loss = gross * (i.vacancyPct + i.creditLossPct);
    var egi = gross - loss;
    var start = (i.marketValue === null ? i.price : i.marketValue) * Math.pow(1 + i.appreciation, y - 1);
    var assessed = i.taxGrowthCap === null
      ? i.price * Math.pow(1 + i.appreciation, y - 1)
      : Math.min(i.price * Math.pow(1 + i.taxGrowthCap, y - 1), y === 1 ? Infinity : start);
    var opex = {
      propertyTax: assessed * i.taxRate + i.taxFixedAnnual * eg,
      insurance: i.insuranceAnnual * Math.pow(1 + i.insuranceGrowth, y - 1),
      maintenance: i.maintenanceAnnual * eg,
      management: egi * i.mgmtPct,
      leasing: rent / 12 * i.leasingFeeMonths / i.tenancyYears,
      hoa: i.hoaMonthly * 12 * eg,
      utilities: i.utilitiesMonthly * 12 * eg,
      other: i.otherAnnual * eg
    };
    var total = sum(Object.keys(opex).map(function (k) { return opex[k]; }));
    var capex = i.capexAnnual * eg;
    return {
      rent: rent, otherIncome: other, gross: gross, vacancyAndCredit: loss, egi: egi, assessed: assessed,
      opexItems: opex, opex: total, capexReserve: capex,
      noiBefore: egi - total, noiAfter: egi - total - capex
    };
  }

  function analyze(inputs) {
    var i = normalize(inputs), warnings = [], T = i.holdYears;
    var before = i.reserveTreatment !== "after";
    var loan = i.price * (1 - i.downPct), down = i.price - loan;
    var closing = i.price * i.closingPct + i.closingFixed, points = loan * i.pointsPct;
    var cash = down + closing + points + i.rehab;
    var allIn = i.price + closing + i.rehab;
    var am = amortize(loan, i.rate, i.termYears, T);
    var paths = rentPaths(i), mv0 = i.marketValue === null ? i.price : i.marketValue;

    var rows = [], first = null;
    for (var y = 1; y <= T; y++) {
      var o = yearOperations(i, y, paths), a = am[y - 1];
      if (y === 1) first = o;
      var value = mv0 * Math.pow(1 + i.appreciation, y);
      rows.push({
        year: y, rent: o.rent, otherIncome: o.otherIncome, egi: o.egi, opex: o.opex, capexReserve: o.capexReserve,
        propertyTax: o.opexItems.propertyTax, assessedValue: o.assessed,
        noi: before ? o.noiBefore : o.noiAfter, noiBeforeReserves: o.noiBefore, noiAfterReserves: o.noiAfter,
        debtService: a.payment, interest: a.interest, principal: a.principal,
        cashFlow: o.noiAfter - a.payment, balance: a.balance, value: value, equity: value - a.balance
      });
    }

    var last = rows[T - 1], sellCost = last.value * i.sellingPct;
    var sale = { year: T, value: last.value, sellingCosts: sellCost, loanPayoff: last.balance,
                 netBeforeDebt: last.value - sellCost, netProceeds: last.value - sellCost - last.balance };

    var lev = [-cash], unl = [-allIn];
    rows.forEach(function (r) { lev.push(r.cashFlow); unl.push(r.noiAfterReserves); });
    lev[T] += sale.netProceeds; unl[T] += sale.netBeforeDebt;
    // A loan of 100%+ can leave nothing invested; IRR is then undefined.
    var li = cash > 0 ? irrDetail(lev) : { irr: null, reason: "no_cash_invested", multiple: false }, ui = irrDetail(unl);
    if (li.multiple) warnings.push("Levered cash flows change sign more than once; the IRR shown is the root nearest zero.");

    // Money in = purchase cash plus every negative year; money out = every positive flow.
    var put = -sum(lev.filter(function (x) { return x < 0; })), got = sum(lev.filter(function (x) { return x > 0; }));

    var parts = {
      cashFlow: sum(rows.map(function (r) { return r.cashFlow; })),
      principalPaydown: loan - last.balance,
      appreciation: last.value - mv0,
      purchaseDiscount: mv0 - i.price,
      costs: -(closing + points + i.rehab + sellCost)
    };
    var profit = sum(Object.keys(parts).map(function (k) { return parts[k]; }));
    var perYear = {};
    Object.keys(parts).forEach(function (k) { perYear[k] = div(parts[k], cash * T); });

    var ds = rows[0].debtService, noiHead = before ? first.noiBefore : first.noiAfter;
    // Occupancy at which year-1 cash flow is zero: management scales with rent, other costs do not.
    var fixed = first.opex - first.opexItems.management + first.capexReserve;
    var beo = div(fixed + ds, first.gross * (1 - i.mgmtPct));

    var res = {
      price: i.price, loan: loan, downPayment: down,
      cashInvested: { total: cash, downPayment: down, closing: closing, points: points, rehab: i.rehab },
      allInCost: allIn,
      grossRent: first.rent, grossIncome: first.gross, vacancyAndCredit: first.vacancyAndCredit, egi: first.egi,
      units: paths.map(function (u) { return { name: u.name, annualRent: u.annual[0] }; }),
      opex: Object.assign({}, first.opexItems, { total: first.opex, capexReserve: first.capexReserve,
                                                 totalWithReserve: first.opex + first.capexReserve }),
      opexRatio: div(first.opex, first.egi),
      noi: { headline: noiHead, beforeReserves: first.noiBefore, afterReserves: first.noiAfter,
             treatment: before ? "before" : "after" },
      capRate: div(noiHead, i.price),
      capRates: {
        onPrice: { beforeReserves: div(first.noiBefore, i.price), afterReserves: div(first.noiAfter, i.price) },
        onAllIn: { beforeReserves: div(first.noiBefore, allIn), afterReserves: div(first.noiAfter, allIn) }
      },
      grm: div(i.price, first.gross),
      rentToPrice: div(first.rent / 12, i.price),
      monthlyPayment: monthlyPayment(loan, i.rate, i.termYears),
      debtService: ds,
      cashFlow: rows[0].cashFlow, cashFlowMonthly: rows[0].cashFlow / 12,
      cashFlowWithoutReserve: first.noiBefore - ds,
      cashOnCash: div(rows[0].cashFlow, cash),
      dscr: ds > 0 ? noiHead / ds : null,
      dscrs: { beforeReserves: ds > 0 ? first.noiBefore / ds : null, afterReserves: ds > 0 ? first.noiAfter / ds : null },
      breakEvenOccupancy: beo,                                              // >1: loses money even when full
      breakEvenRatio: div(first.opex + first.capexReserve + ds, first.gross), // simple lender version
      years: rows, sale: sale,
      flows: { levered: lev, unlevered: unl },
      irr: { levered: li.irr, unlevered: ui.irr, leveredReason: li.reason, unleveredReason: ui.reason, multiple: li.multiple },
      equityMultiple: div(got, put),
      extraCashNeeded: -sum(rows.map(function (r) { return Math.min(0, r.cashFlow); })),
      profit: { total: profit, parts: parts },
      roi: { averageAnnual: div(profit, cash * T), split: perYear },
      afterTax: null, warnings: warnings
    };
    var tx = Object.assign({}, INCOME_TAX_DEFAULTS, i.incomeTax || {});
    if (tx.enabled) res.afterTax = afterTax(i, tx, rows, sale, cash, closing);
    return res;
  }

  // Simple estimate only. Ignores points amortisation, cost segregation, QBI and the $25k allowance.
  function afterTax(i, tx, rows, sale, cash, closing) {
    var depPerYear = i.price * tx.buildingPct / tx.depreciationYears, dep = 0, carried = 0, capex = 0;
    var flows = [-cash], taxes = [];
    rows.forEach(function (r) {
      var d = Math.min(depPerYear, Math.max(0, i.price * tx.buildingPct - dep)); dep += d; capex += r.capexReserve;
      var income = r.noiBeforeReserves - r.interest - d, tax;
      if (tx.losses === "use") tax = income * tx.ordinaryRate;
      else if (income < 0) { carried -= income; tax = 0; }
      else { var used = Math.min(carried, income); carried -= used; tax = (income - used) * tx.ordinaryRate; }
      taxes.push(tax); flows.push(r.cashFlow - tax);
    });
    var basis = i.price + closing + i.rehab + capex - dep, gain = sale.netBeforeDebt - basis;
    var recapture = Math.max(0, Math.min(dep, gain));
    var saleTax = recapture * tx.recaptureRate + (gain - recapture) * tx.capitalGainRate - carried * tx.ordinaryRate;
    flows[flows.length - 1] += sale.netProceeds - saleTax;
    var d2 = irrDetail(flows);
    return { settings: tx, annualDepreciation: depPerYear, taxes: taxes, taxYear1: taxes[0], cashFlowYear1: rows[0].cashFlow - taxes[0],
             saleTax: saleTax, gain: gain, releasedLosses: carried, flows: flows, irr: d2.irr, irrReason: d2.reason };
  }

  /* ---------- solver ---------- */
  var METRICS = {
    capRate: function (r) { return r.capRate; },                                  // headline treatment, on price
    capRateBeforeReserves: function (r) { return r.capRates.onPrice.beforeReserves; },
    capRateAfterReserves: function (r) { return r.capRates.onPrice.afterReserves; },
    cashFlow: function (r) { return r.cashFlow; },                                // annual dollars, year 1
    cashOnCash: function (r) { return r.cashOnCash; },
    dscr: function (r) { return r.loan > 0 ? r.dscr : Infinity; },
    irr: function (r) { return r.irr.levered; },
    irrUnlevered: function (r) { return r.irr.unlevered; }
  };

  /* Highest price at which the metric still reaches the target. target: {metric:'capRate', value:0.05}
   * or shorthand {capRate:0.05}. Property tax, loan, closing and selling costs all move with price;
   * dollar inputs (insurance, repairs, rent) do not. With marketValue null the exit value also
   * moves with price; set marketValue to hold the home's worth fixed while the price changes. */
  function solve(inputs, target) {
    var metric = target.metric, value = target.value;
    if (!metric) { metric = Object.keys(target)[0]; value = target[metric]; }
    var get = METRICS[metric];
    if (!get) throw new Error("Unknown target metric: " + metric);
    value = num(value, 0);
    function at(p) { return analyze(Object.assign({}, inputs, { price: p })); }
    function gap(p) { var v = get(at(p)); return v === null ? -Infinity : v - value; }
    var LO = 1000, HI = 1e9, N = 240, k, hit = -1, ps = [];
    for (k = 0; k <= N; k++) ps.push(LO * Math.pow(HI / LO, k / N));
    for (k = N; k >= 0; k--) if (gap(ps[k]) >= 0) { hit = k; break; }
    var fail = { metric: metric, target: value, price: null, achieved: null, result: null };
    if (hit < 0) return Object.assign(fail, { reason: "never_met" });
    if (hit === N) return Object.assign(fail, { reason: "always_met" });
    var lo = ps[hit], hi = ps[hit + 1];
    for (k = 0; k < 100 && hi - lo > 1e-6; k++) { var mid = (lo + hi) / 2; if (gap(mid) >= 0) lo = mid; else hi = mid; }
    var r = at(lo);
    return { metric: metric, target: value, price: lo, achieved: get(r), reason: null, result: r };
  }

  /* ---------- scenarios ---------- */
  // Fallback shifts used where inputs.ranges has no [low, high] for a field. Judgement, not data.
  var add = function (d) { return function (x) { return x + d; }; }, mul = function (m) { return function (x) { return x * m; }; };
  var SHIFTS = {
    bear: { rent: mul(0.92), vacancyPct: add(0.03), rentGrowth: add(-0.015), appreciation: add(-0.029), expenseGrowth: add(0.01),
            insuranceAnnual: mul(1.4), maintenanceAnnual: mul(1.25), capexAnnual: mul(1.25), insuranceGrowth: add(0.03) },
    bull: { rent: mul(1.05), vacancyPct: add(-0.015), rentGrowth: add(0.0075), appreciation: add(0.015), expenseGrowth: add(-0.005),
            insuranceAnnual: mul(0.9), maintenanceAnnual: mul(0.9), capexAnnual: mul(0.9), insuranceGrowth: add(-0.01) }
  };
  var GOOD_WHEN_HIGH = { rent: true, rentGrowth: true, appreciation: true };

  function scenarios(inputs) {
    var base = normalize(inputs), ranges = (inputs && inputs.ranges) || {}, out = {};
    ["bear", "base", "bull"].forEach(function (name) {
      var i = Object.assign({}, base);
      if (name !== "base") Object.keys(SHIFTS[name]).forEach(function (k) {
        var rg = ranges[k], useHigh = !!GOOD_WHEN_HIGH[k] === (name === "bull");
        if (k === "rent") {
          var tot = sum(base.units.map(function (u) { return num(u.rentMonthly, 0); }));
          var f = rg && tot > 0 ? rg[useHigh ? 1 : 0] / tot : SHIFTS[name].rent(1);
          i.units = base.units.map(function (u) { return Object.assign({}, u, { rentMonthly: num(u.rentMonthly, 0) * f }); });
          i.rentMonthly = base.rentMonthly * f;
        } else {
          i[k] = rg ? rg[useHigh ? 1 : 0] : SHIFTS[name][k](base[k]);
          if (k === "vacancyPct") i[k] = Math.max(0, i[k]);
        }
      });
      out[name] = { inputs: i, result: analyze(i) };
    });
    return out;
  }

  /* ---------- bridge from scripts/assumptions.py ---------- */
  var MAP = {
    property_tax_rate: "taxRate", property_tax_fixed: "taxFixedAnnual", property_tax_growth_cap: "taxGrowthCap",
    insurance_annual: "insuranceAnnual", insurance_growth: "insuranceGrowth", maintenance_annual: "maintenanceAnnual",
    capex_annual: "capexAnnual", vacancy: "vacancyPct", credit_loss: "creditLossPct", management_pct: "mgmtPct",
    leasing_fee_months: "leasingFeeMonths", tenancy_years: "tenancyYears", utilities_month: "utilitiesMonthly",
    hoa_month: "hoaMonthly", other_annual: "otherAnnual", closing_pct: "closingPct", selling_pct: "sellingPct",
    mortgage_rate: "rate", rent_growth: "rentGrowth", appreciation: "appreciation", expense_growth: "expenseGrowth",
    rent_growth_cap: "rentGrowthCap"
  };
  // a = local_assumptions() output. overrides wins; put price, units, downPct, holdYears there,
  // with units in the same order as the subject's units.
  function fromAssumptions(a, overrides) {
    var i = { ranges: {} };
    Object.keys(MAP).forEach(function (k) {
      var e = a && a[k];
      if (!e || e.value === undefined) return;
      i[MAP[k]] = e.value;
      if (typeof e.low === "number" && typeof e.high === "number") i.ranges[MAP[k]] = [e.low, e.high];
    });
    var o = overrides || {};
    var out = Object.assign({}, i, o);
    out.ranges = Object.assign({}, i.ranges, o.ranges || {});
    // Give each unit its own rent cap (a newer ADU can be exempt while the main house is not).
    var caps = a && a.rent_growth_cap && a.rent_growth_cap.units;
    if (caps && out.units && out.units.length === caps.length) out.units = out.units.map(function (u, k) {
      return u.growthCap === undefined ? Object.assign({}, u, { growthCap: caps[k].cap }) : u;
    });
    // A slider that moved a value also moves its bear/bull range by the same amount.
    Object.keys(i.ranges).forEach(function (k) {
      if (o.ranges && o.ranges[k]) return;
      if (typeof o[k] === "number" && typeof i[k] === "number") {
        var d = o[k] - i[k];
        out.ranges[k] = [i.ranges[k][0] + d, i.ranges[k][1] + d];
        if (k !== "rentGrowth" && k !== "appreciation") out.ranges[k] = out.ranges[k].map(function (x) { return Math.max(0, x); });
      }
    });
    return out;
  }

  return { DEFAULTS: DEFAULTS, INCOME_TAX_DEFAULTS: INCOME_TAX_DEFAULTS, analyze: analyze, solve: solve, scenarios: scenarios,
           fromAssumptions: fromAssumptions, irr: irr, irrDetail: irrDetail, npv: npv, monthlyPayment: monthlyPayment, amortize: amortize };
});
