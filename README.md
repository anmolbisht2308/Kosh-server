# Kosh: all your mutual funds and stocks, one honest view

Kosh is Business 2. People upload the holdings statement from each app they invest with: one per demat account (Zerodha, Groww, Dhan, Upstox, INDstocks…), their mutual fund app, and their US stocks account (INDmoney, Vested…). Excel, CSV or PDF. Each statement becomes one account, and uploading a newer one from the same account replaces it. Kosh then shows everything they own in one place:
- **Holdings:** every mutual fund, stock and ETF across all demats, plus US stocks, counted once (fund units that show up both in a demat and in a fund app's folio are counted once).
- **Live value:** fund NAVs from AMFI, Indian stock closes from NSE and US closes from Yahoo, converted to rupees at the day's ECB rate. Refreshed every 4 hours.
- **Gain:** on every holding whose statement lists what was paid.
- **What Regular plans cost:** the last 12 months' return of each Regular plan compared with the Direct plan of the same fund, shown in ₹ per year.
- **Plain facts:** concentration ("one holding is 32% of everything"), several funds in the same category, a statement that's getting old.
- **Today's change:** for stocks and funds.

It is **not investment advice** and never recommends what to buy or sell.

## Running cost: only the server

| Need | What Kosh uses | Cost |
|---|---|---|
| Read statements | Our own parser (`imports.py`): Excel via openpyxl, CSV, and PDFs via [pypdfium2](https://github.com/pypdfium2-team/pypdfium2) | Free |
| Fund names → ISIN | Matched by name, plan and option against the AMFI NAV file (closest NAV breaks ties) | Free |
| US prices and USD→INR | Yahoo chart JSON (no key) and [frankfurter.dev](https://frankfurter.dev) (ECB rates) | Free |
| Fund prices and categories | AMFI daily NAV file (`portal.amfiindia.com/spages/NAVAll.txt`) | Free, official |
| Stock prices | NSE daily bhavcopy CSV, matched by ISIN | Free, public |
| 1-year NAV history (Direct vs Regular) | [api.mfapi.in](https://www.mfapi.in) | Free, no key |
| Company names | NSE `EQUITY_L.csv` (full names, matched by ISIN) | Free, public |
| Fund facts: expense ratio, risk, category, returns | Kuvera's public scheme data via [mf.captnemo.in](https://mf.captnemo.in) (Direct plans; cached 7 days) | Free, no key |
| Market cap (Large/Mid/Small) | AMFI's half-yearly *Average Market Capitalization* list | Free, official |
| Industry of each stock | NSE index constituent lists (niftyindices.com, ~750 companies) | Free, public |
| Login | Email + password, with a one-time **recovery code** instead of password-reset emails | Free, no email service |
| Database | MongoDB Atlas free tier (M0) | Free |
| API hosting | Google Cloud Run (scales to zero) | Free tier at small scale |
| Website | Cloudflare Workers static assets (the Next.js static export) | Free, unlimited requests |

There is no SMS, payment gateway, paid market data or email service.

## Project layout

```
kosh/
  api/   Python 3.13 · FastAPI · openpyxl · pypdfium2 · MongoDB  → Cloud Run
  web/   Next.js 16 · React 19 · Tailwind 4            → Cloudflare Workers
```

**API** (`api/src/kosh_api/`)
- `main.py`: routes for sign-up/login/recovery, statement upload, portfolio, demo, CSV export, account deletion and the scheduler price refresh.
- `imports.py`: reads a holdings statement (xlsx/csv/pdf), works out the broker, account and date, and turns it into stocks, funds, bonds and US stocks.
- `normalize.py`: merges every uploaded account into one set of holdings without double counting. Statements from the old CAS upload still show as accounts until removed.
- `prices.py`: AMFI and NSE downloads, caching, and pairing each Regular plan with its Direct twin.
- `analytics.py`: XIRR, live valuation, allocation, accounts, movers, history and insights.
- `enrich.py`: readable names (NSE company names, AMFI/Kuvera scheme names instead of the statement's registrar text), one position per ISIN with a per-account breakdown, fund facts, the fee maths (₹/year, Regular→Direct saving) and the 12-month value history printed on NSDL/CDSL statements.
- `exposure.py`: market-cap, sector and geography look-through. Direct stocks are exact; each fund's split is estimated from SEBI's category rules (no free source publishes every fund's holdings in one place).
- `demo.py`: a sample portfolio built from real ISINs, so people can try Kosh without a statement.
- `security.py`: bcrypt hashes, JWT sessions (a password change logs out other devices) and rate limits.

**Privacy**
- The PDF and its password are read in memory and never written anywhere (only the numbers read from it are kept).
- PAN, phone and address are never stored, and demat account numbers are cut to their last 4 digits.
- Users can export or delete everything themselves.

## Run it locally

You need Python with [uv](https://docs.astral.sh/uv/), Node 22 and MongoDB on `127.0.0.1:27017`.

```bash
cd api && cp .env.example .env && uv sync && uv run --env-file .env uvicorn kosh_api.main:app --reload --port 8000
```

```bash
cd web && npm install && npm run dev -- -p 3300
```

Open http://localhost:3300. Sign up and press **Try a sample portfolio**, or upload your holdings statements.

## Tests

```bash
cd api && FETCH_PRICES=false uv run pytest
```
These unit tests cover XIRR, the AMFI and NSE parsers, statement normalising, de-duplication, ETF pricing and the rate limits.

```bash
cd web && npx playwright test
```
This runs the end-to-end checks on desktop and a Pixel 7 phone (the API and web app must be running):
- every page: no errors, no sideways scroll, and an axe accessibility scan (WCAG AA)
- sign-up, login, logout and password recovery
- the dashboard and the fund detail popup
- uploads (several at once, the same account replacing itself, files that aren't statements, locked PDFs), CSV export, password change and account deletion
- popup and menu behaviour, plus API rules: auth, rate limits, one user never seeing another's data, and the portfolio maths

```bash
cd web && TOUR=1 npx playwright test e2e/tour.spec.ts
```
This saves screenshots of every screen, popup and menu (phone and desktop) to `web/e2e/.results/tour/`, for a person to look over after UI changes.

## Deploy (once the GitHub repos exist)

1. **Database:** in MongoDB Atlas, create a free M0 cluster and a user just for Kosh. Use a connection string ending in `/kosh`.
2. **API:** in `api/`, copy `deploy/.env.deploy.example` to `deploy/.env.deploy` and fill it in. Then run:
   ```bash
   ./deploy/gcp.sh
   ```
   It creates the secrets, deploys to Cloud Run in Mumbai, and schedules a price refresh every 4 hours.
3. **Website:** `cd web && ./deploy/cloudflare.sh`. It builds the static site against the live API (`NEXT_PUBLIC_API_URL`, defaulting to the Cloud Run URL) and deploys the `kosh` Worker, which serves kosh.anmolbisht.com and kosh.anmolbisht.workers.dev (see `web/wrangler.jsonc`).
4. **Connect them:** run `./deploy/gcp.sh` again with `WEB_ORIGIN=https://<your domain>` (kept in `deploy/.env.deploy`), so the browser is allowed to call the API.

## Known limits

- **Statement layouts change.** The parser finds columns by name and was checked against real Groww (stocks and funds), Dhan, INDstocks and INDmoney US statements. A broker that changes its layout may need a new column name in `imports.py`.
- **Holdings statements have no transaction history,** so there is no XIRR from SIPs for new uploads. US cost is converted at today's rate, so US gains mix price and currency moves.
- **NSE sometimes blocks cloud servers.** If it does, stock prices fall back to the statement's prices (with their date shown), and fund prices from AMFI still update.
- **The Direct vs Regular figure is an estimate:** it is the last 12 months' return gap, applied to today's value.
- **Bonds are shown at statement values** (there is no free daily price for them).
- **Forgotten passwords:** with no email service, the recovery code is the only way back in. A user who loses both the code and the password must create a new account and upload the statement again (about a minute).
