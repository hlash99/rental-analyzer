# Rental Analyzer

Paste an address or a listing link; a GitHub Actions job estimates the likely sale price and the rent of each unit
(any ADU included), and the page works out cap rate, cash flow and return.

- `scripts/resolve.py` finds the home and reads the remarks for a second unit
- `scripts/value.py` sale price from nearby sales, then weighs the asking price by how well it has predicted sales locally
- `scripts/rent.py` signed-lease rent per unit from nearby rentals, HUD and Zillow rents
- `scripts/assumptions.py` taxes, insurance, upkeep, vacancy, rent rules, each with its source
- `finance.js`, `deal.js` the investment maths, shared by the page and the hub
- `scripts/backtest_value.py`, `scripts/test_finance.mjs`, `python scripts/resolve.py --selftest` are the tests

Requests and results are encrypted with the dashboard key: this repo and its logs are public.
Estimates only, not an appraisal and not investment advice.
