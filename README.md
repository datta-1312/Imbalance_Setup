# Imbalance Setup Screener

A real-time screener for the **imbalance setup** in NSE F&O stocks and their stock futures:
an institution-sized Surge 1, a quiet pullback, then a Surge 2 that is the entry signal.
It ingests live broker snapshots (Angel One SmartAPI or Zerodha Kite Connect), builds 1-minute candles on exchange time, runs every
instrument through the state machine of the specification, and raises alerts with a full
trade plan (entry, stop, targets, size) on a live dashboard and Telegram.

**Version 1 is alerts only and places no orders.** Every default threshold is a starting
value to tune by backtesting, not a proven setting. This is a screening tool, not
investment advice; all trading decisions remain yours.

![Dashboard running the synthetic demo market](docs/screenshot.png)

*The dashboard running `imbalance demo`: fictional symbols and a synthetic market with
injected patterns. The results shown say nothing about whether the setup works.*

- Specification (source of truth): [docs/SPEC.md](docs/SPEC.md)
- Design notes — the state machine restated, every ambiguity and the choice made, open questions: [docs/DESIGN.md](docs/DESIGN.md)

## Quick start: the demo (no broker needed)

The demo runs a synthetic market of fictional stocks through the real engine and dashboard,
with imbalance patterns injected so every path of the state machine shows up.

```bash
python3.12 -m venv .venv && . .venv/bin/activate
pip install -e ".[dev]"
```

```bash
cd dashboard && npm ci && npm run build && cd ..
```

```bash
imbalance demo --speed 10 --start 10:00
```

Open http://localhost:8000. Click any row for the chart, rule checklist, grade breakdown and
event log; turn on sound in the header for the alert tones. In the demo the daily guardrails
are relaxed so entries keep flowing (`--keep-guardrails` keeps them).

## Going live

The screener supports two brokers' market data: **Angel One SmartAPI** and **Zerodha Kite
Connect**. Pick one with `broker.adapter` in the config or `--broker angel|kite` on the
command line. Credentials go in a `.env` file in the folder you run `imbalance` from
(copy `.env.example`); it is read automatically and never committed. To keep them out of
plain text, move them into Windows Credential Manager afterwards (see
[Keeping credentials out of .env](#keeping-credentials-out-of-env)).

### Angel One (SmartAPI)

1. On Angel One's SmartAPI portal, create an app (it gives you the **API key**) and enable
   **TOTP** for your account (you'll see a QR code and a secret key; add it to an
   authenticator app).
2. Fill in `.env`: `ANGEL_API_KEY`, `ANGEL_CLIENT_CODE` (your Angel One client ID) and
   `ANGEL_PIN`. Optionally add `ANGEL_TOTP_SECRET` (the secret key shown next to the QR code
   when you enabled TOTP, not the 6-digit code): with it the screener logs in by itself every
   morning; without it you type the 6-digit code each day. Anyone holding these values can log in to your account, so keep
   `.env` private.
3. Start the screener (it waits for the 08:30 IST start-up routine; `--now` starts it right away):

   ```bash
   imbalance live --broker angel
   ```

4. Without a stored TOTP secret, open http://localhost:8000/angel/login when asked and enter
   the 6-digit code (or run `imbalance login --broker angel --totp 123456`).

Things to confirm on the first live day: the instrument master downloads and the universe
size looks right (≈200 F&O stocks), ticks arrive, and futures volume units
(`broker.angel.futures_volume_unit`). If the login is refused because of the IP headers, set
`broker.angel.public_ip` to your public IP; if the websocket refuses the token, set
`broker.angel.ws_auth_bearer: false`.

### Zerodha Kite Connect

1. Create a Kite Connect app on a plan with live market data and historical data, and set its
   redirect URL to `http://127.0.0.1:8000/kite/callback`.
2. Fill in `.env`: `KITE_API_KEY`, `KITE_API_SECRET`.
3. Start the screener:

   ```bash
   imbalance live --broker kite
   ```

4. Each morning, log in at http://localhost:8000/kite/login (Kite access tokens expire daily;
   the screener shows a banner and sends a Telegram reminder). From a terminal,
   `imbalance login` prints the login URL and `imbalance login --request-token <url>` saves
   the session.

### Keeping credentials out of .env

Instead of leaving the API key, client ID and PIN in `.env` as plain text, keep them in the
operating system's credential store (Windows Credential Manager; the Keychain on macOS):

```bash
imbalance credentials set --broker angel
```

It asks for each value with typing hidden (press Enter to keep the value already in `.env`),
saves them, then offers to blank those values in `.env`. `imbalance credentials status` shows
where each credential is read from without printing any value; `--telegram`, `--api-token` and
`--name NAME` store the others, and `imbalance credentials delete --broker angel` removes
them. A value in `.env` or the environment still takes precedence over the stored one. The
entries appear in Control Panel → Credential Manager → Windows Credentials as
`imbalance-screener:<NAME>`. Windows encrypts them with your login, so other users of the PC
can't read them, but programs running under your own account can. Docker has no credential
store, so there they stay in `.env`.

### What happens each morning

The start-up routine downloads the broker's instrument master and builds the day's universe:

- the cash share and current-month future of every F&O stock (next month's too in rollover week);
- the NIFTY 500 stocks that are not in F&O, as cash shares only (see below);
- NIFTY and BANKNIFTY futures for the market regime.

It then fetches the F&O ban list and NSE's large/mid/small cap lists, and builds 20-session
same-minute baselines. Baselines come from recorded candles when available, else from the
broker's historical API, so the first run takes a few minutes. Finally it loads price bands
from the quote API and applies the liquidity floor (₹25 cr a day; ₹10 cr for small caps). It
then subscribes to live data (Kite full mode / Angel One snap quote) and records every
snapshot. Add `--daemon` to keep it running across trading days.

### Large, mid and small caps

Every stock is tagged by its NSE index membership: **large cap** (NIFTY 100), **mid cap**
(NIFTY Midcap 150) or **small cap** (NIFTY Smallcap 250). The lists are downloaded from NSE
each morning, and the last good copy in `data/reference/cap_lists.json` is used when NSE
can't be reached.

- **Which stocks:** NIFTY 500 stocks outside F&O are watched as cash shares only, so they have
  no OI reading or cash–futures confirmation, and grading leaves those components out.
  `universe.cash_caps` picks which sizes are added; `[]` means F&O stocks only.
- **Thresholds:** small caps trade far less money per minute, so they get their own rupee
  floors in `cap_overrides`: Surge 1 ₹1 cr (₹4 cr for others), Surge 2 ₹0.75 cr (₹3 cr) and a
  ₹10 cr daily-turnover floor (₹25 cr). These are starting values to tune: in the dashboard,
  open **Parameters** and set **Apply to** to a cap size.
- **Where it shows:** a tag next to each symbol (L / M / S), an **All caps · Large · Mid ·
  Small** filter in the toolbar, the cap size in alerts and Telegram messages, and a **Cap
  size** grouping in the Follow-up view.

`imbalance universe --broker angel` prints how many stocks of each size were found.

The dashboard listens on this machine only (`127.0.0.1`) by default; `--host 0.0.0.0` (or
`api.host`) exposes it to your network, and then `IMBALANCE_API_TOKEN` should be set.

**Telegram:** create a bot with Telegram's `@BotFather`, put `TELEGRAM_BOT_TOKEN` and
`TELEGRAM_CHAT_ID` in `.env`, and set `alerts.telegram.enabled: true`. Which alert types are
sent and the minimum grade are configurable.

### Docker Compose

```bash
cp .env.example .env
docker compose up -d --build
```

This runs the screener with TimescaleDB for candles and Redis for pub/sub
(`config/compose.yaml`). `docker compose --profile demo up --build demo` serves the demo on
port 8001.

## Configuration

Everything lives in [config/default.yaml](config/default.yaml): all §10 parameters, session
timings (the 2025–26 changes are config, not code), broker, storage, alerts and grading
weights. Changes are picked up without a restart.

- **Presets:** named partial overrides under `presets`, selected with `active_preset`.
- **Per-symbol overrides:** `symbol_overrides: {RELIANCE: {...}, "TATASTEEL:FUT": {...}}`.
- **Dashboard edits** go to `config/local.yaml` (merged on top, validated before writing).
  Set `IMBALANCE_API_TOKEN` to require a bearer token for edits, mutes and pauses.
- `imbalance check-config` validates a file.

Reference data: `data/reference/events.csv` (results, ex-dates, index events, halts) and
`holidays.csv`; see [data/reference/README.md](data/reference/README.md).

## Following up on screened setups

To see how effective the screening is, every setup the screener confirms (Surge 1 onwards)
is followed on its signal day (D0) and the next 5 trading days (`followup.days`).

- **What is measured:** each day's close in the setup's direction, from the entry price, or
  from the Surge 1 close for setups that never reached an entry. A win is a close beyond that
  price. Also measured: the best and worst move, and which of the stop, T1 and T2 was reached
  first. For setups without an entry, the stop is the far end of the Surge 1 candle and the
  targets use the same R multiples as the trade plan.
- **Where to see it:** open **Follow-up** in the dashboard. It shows a summary grouped by
  stage, grade, direction, EQ/FUT, cap size, OI reading or time of day, and every setup day by day.
  **Download CSV** saves the setups with the values they were screened on, for a spreadsheet.
- **When it updates:** `imbalance live` updates it after start-up (for earlier days) and
  after the session (for the day's setups). It uses the candles the screener recorded, and
  fetches the broker's history for days the screener did not run. The records are kept in
  `data/followup.sqlite`.

From a terminal:

```bash
imbalance followup update --broker angel
```

```bash
imbalance followup report --by grade
```

```bash
imbalance followup export --out followup.csv
```

`update` fetches missing days only when today's broker login exists; `report` groups by
`stage`, `grade`, `direction`, `kind`, `cap`, `oi` or `time`.

## Backtesting, replay and the paper-trading gate

The backtest calls the same engine as live mode.

```bash
imbalance universe --out universe.json
```

```bash
imbalance history --universe universe.json --days 365
```

Both use the broker from the config (or `--broker angel|kite`).

```bash
imbalance backtest --history data/history --from 2025-11-01 --to 2026-10-31 --out reports/
```

`reports/report.md` has the funnel (Surge 1 → armed → Surge 2 → winners), win rate, average
R, expectancy, profit factor, drawdown and MAE/MFE — overall and split by grade, time of
day, EQ vs FUT, OI reading, event day and market regime — and **the core test**: entering at
Surge 2 against entering at Surge 1 and against random entries at the same times of day.
If Surge 2 doesn't beat both after costs, the imbalance story isn't adding value.

- `--walk-forward` tunes `backtest.walk_forward.grid` (fit 6 months, test 2, roll) and
  reports parameter sensitivity.
- Candle-only backtests use candle shape for direction (no buy/sell split or intra-minute
  OI in broker history); fills at candle prices plus the configured slippage, costs from
  the configured table (placeholder rates — confirm them against your contract notes).
- `--mode ticks` replays recorded days through the full pipeline (buy/sell split, OI).
- `imbalance replay --date 2026-11-18 [--serve --speed 20]` replays a recorded day, fast or
  through the dashboard. The live clock is recorded too, so a replay reproduces the live
  event log exactly.
- `imbalance backtest --synthetic-days 30` checks the pipeline on synthetic data (it says
  nothing about the trading idea).
- `imbalance paper-report` summarises live alerts with simulated fills against the gate:
  at least 4 weeks and 50 entry signals with positive expectancy after costs, then compare
  with the backtest range before using real money.

## How it works

```
Kite websocket ─┐                     ┌─ event log (JSONL: every transition and its inputs)
Simulated feed ─┼─► Processor ────────┼─ alert dispatcher ─► dashboard (WebSocket) / Telegram
Recorded ticks ─┘   candle builder    ├─ raw recorder (Parquet: snapshots, feed and clock events)
                    setup engine      └─ candle store (SQLite or PostgreSQL/TimescaleDB)
```

- **Turnover** is the change in cumulative ATP × volume across each candle's boundaries, so
  missed snapshots never lose turnover; implausible values fall back to ΔV × mid and are flagged.
- **Candles** close for all instruments together at the minute boundary + 1.5 s, which keeps
  replays deterministic and lets the same-minute cash–futures check see both legs.
- **Provisional** alerts fire mid-candle on running turnover; **confirmed** alerts at the close,
  or a cancellation with the failed rules.
- Feed gaps and 30-second silences flag candles as gap-affected (they cannot trigger) and
  invalidate live setups; the pre-open auction and the cash closing auction are excluded.
- The optional short setup runs the same code on a mirrored price view.

Measured here (4-vCPU container): sustained **1,000 snapshots/s over 422 instruments**, tick-to-state
latency **p50 1.1 ms, p99 7 ms** (target < 50 ms), with all instruments' candles closed every
minute; raw processing ≈150,000 snapshots/s; confirmed alerts are produced at the candle
close (boundary + grace) in a few milliseconds.

## Tests

```bash
pytest -q
```

Every acceptance scenario of §13 is an automated test (mapping in
[docs/DESIGN.md §5](docs/DESIGN.md#5-acceptance-scenarios--tests)), plus unit tests for the
Kite binary parser and reconnect logic, candle builder, baselines, universe, trade
management, storage, API and backtests. The PostgreSQL store test runs when
`IMBALANCE_TEST_PG_DSN` is set.

## Compliance and limitations

- No orders are sent. Adding automatic orders brings in SEBI's retail algo framework
  (static IP, exchange Algo ID, daily 2FA, kill switch, audit trail) — confirm current rules
  with your broker first.
- Broker market data is licensed for the account holder's own use; offering this screener to
  others can require an exchange data-redistribution licence.
- Snapshot feeds (about one update per second) do not show every trade, so the buy/sell split
  is an estimate. A volume spike is not proof of an institution: news, block deals, index
  flows, option hedging, short covering and operator activity leave similar footprints.
- Feed specifics to verify on your account: futures volume units
  (`broker.kite.futures_volume_unit`), whether block-window trades appear in day volume, and
  the OI update frequency.

## Project layout

```
config/            default.yaml (all parameters), compose.yaml
src/imbalance/     engine, candle builder, baselines, adapters, storage, alerts, api, backtest, cli
dashboard/         React + Vite dashboard
tests/             acceptance scenarios 1–15 and unit tests
docs/              SPEC.md, DESIGN.md
```
