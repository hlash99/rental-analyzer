// node scripts/test_finance.mjs   (no dependencies; exits 1 on any failure)
import test from "node:test";
import assert from "node:assert/strict";
import { createRequire } from "node:module";
import { readFileSync } from "node:fs";
import vm from "node:vm";

const path = new URL("../finance.js", import.meta.url);
const F = createRequire(import.meta.url)(path.pathname);
const near = (a, b, tol = 1e-6, msg) => assert.ok(Math.abs(a - b) <= tol, `${msg || ""} got ${a}, want ${b} ±${tol}`);

// Hand-worked example. Every expected number below was worked out on paper from these round inputs.
//   gross 60,000; loss 6% = 3,600; EGI 56,400
//   tax 10,000 + 1,000; ins 2,400; maint 5,000; mgmt 8% = 4,512; leasing 5,000*.6/3 = 1,000; hoa/util/other 0/1,200/300
//   opex 25,412; NOI before 30,988; capex 4,000; NOI after 26,988
const HAND = {
  price: 1_000_000, rentMonthly: 5000, downPct: 0.4, rate: 0.06, termYears: 30, closingPct: 0.01, rehab: 15_000,
  taxRate: 0.01, taxFixedAnnual: 1000, taxGrowthCap: 0.02, insuranceAnnual: 2400, insuranceGrowth: 0.05,
  maintenanceAnnual: 5000, capexAnnual: 4000, vacancyPct: 0.05, creditLossPct: 0.01, mgmtPct: 0.08,
  leasingFeeMonths: 0.6, tenancyYears: 3, utilitiesMonthly: 100, otherAnnual: 300, expenseGrowth: 0.03,
  rentGrowth: 0.03, appreciation: 0.03, holdYears: 10, sellingPct: 0.06,
};

test("hand-worked year 1", () => {
  const r = F.analyze(HAND);
  near(r.grossRent, 60_000); near(r.egi, 56_400); near(r.opex.propertyTax, 11_000); near(r.opex.management, 4512);
  near(r.opex.leasing, 1000); near(r.opex.total, 25_412); near(r.noi.beforeReserves, 30_988); near(r.noi.afterReserves, 26_988);
  near(r.capRates.onPrice.beforeReserves, 0.030988, 1e-12); near(r.capRates.onPrice.afterReserves, 0.026988, 1e-12);
  near(r.allInCost, 1_025_000); near(r.capRates.onAllIn.beforeReserves, 30_988 / 1_025_000, 1e-12);
  near(r.grm, 1_000_000 / 60_000, 1e-12);
  near(r.cashInvested.total, 425_000);           // 400k down + 10k closing + 15k rehab
  // $600k at 6%/30y: the published payment factor is 5.99550525 per $1,000
  near(r.monthlyPayment, 600 * 5.99550525, 0.001);
  near(r.debtService, 43_167.64, 0.01);
  near(r.cashFlow, 26_988 - 43_167.64, 0.01); near(r.cashOnCash, -16_179.64 / 425_000, 1e-7);
  near(r.dscr, 30_988 / 43_167.64, 1e-6);
  // (25,412 - 4,512 + 4,000 + 43,167.64) / (60,000 * .92)
  near(r.breakEvenOccupancy, 68_067.64 / 55_200, 1e-6);
});

test("break-even occupancy really gives zero cash flow", () => {
  const r = F.analyze({ ...HAND, rentMonthly: 9000 });
  const z = F.analyze({ ...HAND, rentMonthly: 9000, vacancyPct: 1 - r.breakEvenOccupancy, creditLossPct: 0 });
  near(z.cashFlow, 0, 1e-6);
});

test("cap rate ignores financing", () => {
  const a = F.analyze(HAND), b = F.analyze({ ...HAND, downPct: 1 }), c = F.analyze({ ...HAND, rate: 0.12, pointsPct: 0.02 });
  assert.equal(a.capRate, b.capRate); assert.equal(a.capRate, c.capRate);
  assert.deepEqual(a.capRates, c.capRates); near(a.irr.unlevered, c.irr.unlevered, 1e-12);
});

test("reserve treatment moves the headline only, never cash flow", () => {
  const b = F.analyze(HAND), a = F.analyze({ ...HAND, reserveTreatment: "after" });
  near(b.capRate - a.capRate, 0.004, 1e-12); assert.equal(a.cashFlow, b.cashFlow); assert.equal(a.irr.levered, b.irr.levered);
  assert.deepEqual(a.capRates, b.capRates);
});

test("amortization identities", () => {
  for (const [L, r, n] of [[600_000, 0.06, 30], [250_000, 0.0775, 15], [1, 0.12, 30]]) {
    const s = F.amortize(L, r, n, n), p = F.monthlyPayment(L, r, n);
    near(s.reduce((t, y) => t + y.principal, 0), L, 1e-6 * L + 1e-9); near(s[n - 1].balance, 0, 1e-6);
    near(s.reduce((t, y) => t + y.payment, 0), p * 12 * n, 1e-6 * L + 1e-9);
    const i = r / 12, k = 60, closed = L * (1 + i) ** k - p * ((1 + i) ** k - 1) / i;   // closed-form balance
    near(s[4].balance, closed, 1e-6 * L + 1e-9);
    // present value of the payments is the loan
    let pv = 0; for (let m = 1; m <= n * 12; m++) pv += p / (1 + i) ** m; near(pv, L, 1e-6 * L);
  }
});

test("0% rate, and a loan paid off inside the hold", () => {
  const r = F.analyze({ ...HAND, rate: 0 });
  near(r.debtService, 20_000); near(r.years[9].balance, 400_000, 1e-6); near(r.years[0].interest, 0);
  const s = F.analyze({ ...HAND, termYears: 5, holdYears: 8 });
  assert.equal(s.years[4].balance, 0); assert.equal(s.years[5].debtService, 0);
});

test("all cash", () => {
  const r = F.analyze({ ...HAND, downPct: 1 });
  assert.equal(r.loan, 0); assert.equal(r.debtService, 0); assert.equal(r.dscr, null);
  near(r.cashFlow, 26_988); near(r.irr.levered, r.irr.unlevered, 1e-10);
  near(r.cashOnCash, r.capRates.onAllIn.afterReserves, 1e-12);
});

test("IRR against known answers and NPV = 0", () => {
  near(F.irr([-100, 110]), 0.10, 1e-10); near(F.irr([-100, 10, 10, 110]), 0.10, 1e-10);
  near(F.irr([-100, 0, 121]), 0.10, 1e-10); near(F.irr([-100, 50]), -0.5, 1e-10);
  near(F.irr([-1000, 300, 420, 680]), 0.163405600688, 1e-9);           // widely published textbook case, ~16.34%
  for (const x of [HAND, { ...HAND, rentMonthly: 12_000 }, { ...HAND, appreciation: -0.02 }]) {
    const r = F.analyze(x);
    near(F.npv(r.irr.levered, r.flows.levered), 0, 1e-4); near(F.npv(r.irr.unlevered, r.flows.unlevered), 0, 1e-4);
  }
});

test("no real IRR returns null with a reason", () => {
  assert.equal(F.irrDetail([-100, -5, -5]).irr, null); assert.equal(F.irrDetail([-100, -5]).reason, "never_paid_back");
  assert.equal(F.irrDetail([100, 5]).reason, "no_outflow");
  assert.equal(F.irrDetail([10, -20, 15]).reason, "no_real_irr");      // 10x²-20x+15 has a negative discriminant
  const r = F.analyze({ ...HAND, appreciation: -0.10, downPct: 0.05 });  // sells below the loan, negative every year
  assert.equal(r.irr.levered, null); assert.equal(r.irr.leveredReason, "never_paid_back");
  assert.ok(r.sale.netProceeds < 0); assert.equal(r.equityMultiple, 0); assert.ok(r.roi.averageAnnual < 0);
  assert.equal(F.irrDetail([-100, 230, -132]).multiple, true);         // roots 10% and 20%
  near(F.irr([-100, 230, -132]), 0.10, 1e-9);
});

test("closed-form IRR: constant yield plus constant growth", () => {
  // No costs, everything grows at g, all cash: IRR = NOI1/price + g exactly (Gordon).
  const g = 0.03, r = F.analyze({ price: 500_000, rentMonthly: 2500, downPct: 1, closingPct: 0, sellingPct: 0, taxRate: 0.01,
    taxGrowthCap: null, vacancyPct: 0, creditLossPct: 0, mgmtPct: 0, leasingFeeMonths: 0, insuranceGrowth: g, expenseGrowth: g,
    rentGrowth: g, appreciation: g, holdYears: 12 });
  near(r.irr.levered, 25_000 / 500_000 + g, 1e-9);
});

test("California assessed value: 2% cap, Prop 8 floor, no cap elsewhere", () => {
  const up = F.analyze({ ...HAND, appreciation: 0.06 });
  near(up.years[9].assessedValue, 1_000_000 * 1.02 ** 9, 1e-4); near(up.years[1].propertyTax, 1_020_000 * 0.01 + 1030, 1e-6);
  const down = F.analyze({ ...HAND, appreciation: -0.03 });
  near(down.years[4].assessedValue, 1_000_000 * 0.97 ** 4, 1e-4);
  const free = F.analyze({ ...HAND, appreciation: 0.06, taxGrowthCap: null });
  near(free.years[9].assessedValue, 1_000_000 * 1.06 ** 9, 1e-4);
});

test("rent caps: held rent, turnover reset, exempt unit", () => {
  const u = (o) => F.analyze({ ...HAND, rentGrowth: 0.04, ...o }).years;
  near(u({ rentGrowthCap: 0.08 })[9].rent, 60_000 * 1.04 ** 9, 1e-4);                       // loose cap does nothing
  near(u({ rentGrowthCap: 0.02, vacancyDecontrol: false })[9].rent, 60_000 * 1.02 ** 9, 1e-4);
  near(u({ rentGrowthCap: 0.02, tenancyYears: 4 })[1].rent, 60_000 * (0.25 * 1.04 + 0.75 * 1.02), 1e-6);
  near(u({ rentGrowthCap: 0.02, tenancyYears: 1 })[9].rent, 60_000 * 1.04 ** 9, 1e-4);      // new tenant every year
  const two = u({ rentGrowthCap: 0.02, vacancyDecontrol: false, units: [{ name: "House", rentMonthly: 4000 }, { name: "ADU", rentMonthly: 1000, growthCap: null }] });
  near(two[4].rent, 48_000 * 1.02 ** 4 + 12_000 * 1.04 ** 4, 1e-6);
});

test("profit identity: parts add to the sum of the flows", () => {
  for (const x of [HAND, { ...HAND, marketValue: 1_100_000, pointsPct: 0.01 }, { ...HAND, downPct: 1 }]) {
    const r = F.analyze(x);
    near(r.profit.total, r.flows.levered.reduce((a, b) => a + b, 0), 1e-5);
    near(Object.values(r.roi.split).reduce((a, b) => a + b, 0), r.roi.averageAnnual, 1e-12);
    near(r.years[9].equity, r.years[9].value - r.years[9].balance, 1e-9);
  }
});

test("solver round trips", () => {
  const rich = { ...HAND, rentMonthly: 9000 };
  for (const [t, get] of [
    [{ capRate: 0.05 }, (r) => r.capRate], [{ metric: "capRateAfterReserves", value: 0.045 }, (r) => r.capRates.onPrice.afterReserves],
    [{ cashFlow: 0 }, (r) => r.cashFlow], [{ dscr: 1.25 }, (r) => r.dscr], [{ irr: 0.10 }, (r) => r.irr.levered],
    [{ cashOnCash: 0.04 }, (r) => r.cashOnCash], [{ irrUnlevered: 0.07 }, (r) => r.irr.unlevered]]) {
    const s = F.solve(rich, t), v = Object.values(t).find((x) => typeof x === "number");
    assert.equal(s.reason, null, JSON.stringify(t)); near(get(F.analyze({ ...rich, price: s.price })), v, 1e-3 * Math.max(1e-3, Math.abs(v)) + (t.cashFlow === 0 ? 0.01 : 0));
    assert.ok(get(F.analyze({ ...rich, price: s.price * 1.01 })) < v);  // any dearer and it misses
  }
  // Closed form: NOI(P) = K - taxRate*P, so P = K / (cap + taxRate). K = 30,988 + 10,000 in HAND.
  near(F.solve(HAND, { capRate: 0.04 }).price, 40_988 / 0.05, 0.01);
  // Recover the price from its own IRR
  near(F.solve(rich, { irr: F.analyze(rich).irr.levered }).price, 1_000_000, 1);
});

test("solver reports unreachable targets", () => {
  assert.equal(F.solve({ ...HAND, downPct: 1 }, { dscr: 1.2 }).reason, "always_met");
  assert.equal(F.solve({ ...HAND, rentMonthly: 0 }, { cashFlow: 0 }).reason, "never_met");
  assert.throws(() => F.solve(HAND, { metric: "nope", value: 1 }));
});

test("scenarios are ordered and use supplied ranges", () => {
  const s = F.scenarios(HAND);
  assert.ok(s.bear.result.irr.levered < s.base.result.irr.levered && s.base.result.irr.levered < s.bull.result.irr.levered);
  assert.ok(s.bear.result.capRate < s.base.result.capRate && s.base.result.capRate < s.bull.result.capRate);
  near(s.base.result.cashFlow, F.analyze(HAND).cashFlow, 1e-9);
  const q = F.scenarios({ ...HAND, ranges: { rent: [4500, 5600], appreciation: [0, 0.05], insuranceAnnual: [2000, 9000] } });
  near(q.bear.result.grossRent, 54_000, 1e-9); near(q.bull.result.grossRent, 67_200, 1e-9);
  assert.equal(q.bear.inputs.insuranceAnnual, 9000); assert.equal(q.bull.inputs.appreciation, 0.05);
});

test("income tax is off by default; simple case by hand", () => {
  assert.equal(F.analyze(HAND).afterTax, null);
  // All cash, no growth or costs. NOI 20,000; depreciation 275,000/27.5 = 10,000; tax 10,000*.3 = 3,000 a year.
  // Sale at cost: gain = 10 years of depreciation = 100,000, all recapture at 25% = 25,000.
  const r = F.analyze({ price: 500_000, rentMonthly: 20_000 / 12, downPct: 1, closingPct: 0, sellingPct: 0, taxRate: 0, vacancyPct: 0,
    creditLossPct: 0, mgmtPct: 0, leasingFeeMonths: 0, rentGrowth: 0, appreciation: 0, expenseGrowth: 0, holdYears: 10,
    incomeTax: { enabled: true, ordinaryRate: 0.3, capitalGainRate: 0.2, recaptureRate: 0.25, buildingPct: 0.55 } });
  near(r.afterTax.taxYear1, 3000, 1e-6); near(r.afterTax.saleTax, 25_000, 1e-4); assert.ok(r.afterTax.irr < r.irr.levered);
  const s = F.analyze({ ...HAND, incomeTax: { enabled: true } });      // passive losses held back, then released at sale
  assert.equal(s.afterTax.taxYear1, 0); assert.ok(s.afterTax.releasedLosses > 0);
});

test("fromAssumptions maps values, ranges and slider moves", () => {
  const a = { property_tax_rate: { value: 0.01123, low: 0.0105, high: 0.0125 }, rent_growth_cap: { value: null, low: null, high: null },
              insurance_annual: { value: 3000, low: 2000, high: 7000 }, mortgage_rate: { value: 0.0778, low: 0.0765, high: 0.0803 } };
  const i = F.fromAssumptions(a, { price: 1e6, rentMonthly: 5000, insuranceAnnual: 3500 });
  assert.equal(i.taxRate, 0.01123); assert.equal(i.rate, 0.0778); assert.equal(i.rentGrowthCap, null);
  const c = F.fromAssumptions({ rent_growth_cap: { value: 0.0165, units: [{ cap: 0.0165 }, { cap: null }] } },
    { price: 1e6, units: [{ rentMonthly: 4000 }, { rentMonthly: 2000 }] });
  assert.deepEqual(c.units.map((u) => u.growthCap), [0.0165, null]);
  assert.deepEqual(i.ranges.insuranceAnnual, [2500, 7500]); assert.ok(F.analyze(i).cashFlow < 0);
});

test("missing or odd inputs never give NaN", () => {
  for (const x of [{}, { price: 1e6 }, { price: 1e6, rentMonthly: null, downPct: 0, closingPct: 0 }, { price: 1e6, rate: "x", holdYears: 0 }]) {
    const bad = []; JSON.stringify(F.analyze(x), (k, v) => { if (typeof v === "number" && !Number.isFinite(v)) bad.push(k); return v; });
    assert.deepEqual(bad, []);
  }
  assert.equal(F.analyze({ price: 1e6, downPct: 0, closingPct: 0 }).irr.leveredReason, "no_cash_invested");
});

test("loads in a browser-like global as window.Finance", () => {
  const ctx = {}; ctx.window = ctx; ctx.globalThis = ctx; vm.createContext(ctx);
  vm.runInContext(readFileSync(path, "utf8"), ctx);
  near(ctx.window.Finance.analyze(HAND).capRate, 0.030988, 1e-12);
});
