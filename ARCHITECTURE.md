# ETF Shop Bot — Architecture

An automation bot for the **"ETF ki Dukaan" (ETF Shop)** swing-rotation strategy on NSE, using
the Zerodha Kite Connect **Personal** API for orders/GTTs/portfolio and `yfinance` for
historical prices.

## 1. Goals and non-goals

| Goals | Non-goals |
|---|---|
| One fully unattended run per trading day (~14:45 IST) | Intraday / high-frequency trading |
| At most **one** buy order per trading day, never duplicated | Paid Kite historical-data subscription |
| Every filled lot gets its own +6% GTT exit (LIFO lot tracking) | Portfolio optimisation beyond the stated rules |
| Same code path for paper (DRY_RUN) and live trading | A web UI that can trade (the dashboard is strictly read-only) |
| Survive crashes and re-runs, and recover state from the broker | Computing tax/charges (the `charges` column is stored and netted, but nothing estimates it yet) |

## 2. System context

```mermaid
flowchart LR
    cron[cron 14:45 IST<br/>+ 15:35 reconcile] --> bot[ETF Shop Bot<br/>python -m etf_bot]
    bot -- TOTP login, orders, GTTs,<br/>holdings, margins, quote --> kite[(Zerodha Kite Connect)]
    bot -- 1y daily OHLC<br/>(+ LTP fallback) --> yf[(Yahoo Finance<br/>via yfinance)]
    bot -- daily summary / errors --> tg[(Telegram Bot API)]
    bot <--> db[(SQLite<br/>lots, daily_runs, kv)]
    bot -. optional HTTPS_PROXY<br/>(static IP) .-> kite
```

## 3. Component view

```mermaid
flowchart TB
    cli[cli.py<br/>argparse commands] --> cal[market_calendar.py<br/>weekend + NSE holidays]
    cli --> auth[auth.py<br/>TOTP login, token cache]
    cli --> runner[runner.py<br/>DailyRunner]
    runner --> md[market_data.py<br/>52W high + LTP]
    runner --> rank[ranking.py<br/>pure]
    runner --> strat[strategy.py<br/>pure decision engine]
    runner --> rec[reconcile.py<br/>fills, GTTs, exits]
    runner --> notif[notifier.py<br/>Telegram]
    rec --> broker[broker.py<br/>Broker ABC]
    runner --> broker
    broker --> kb[KiteBroker<br/>live]
    broker --> pb[PaperBroker<br/>DRY_RUN, SQLite-backed]
    runner --> db[db.py<br/>Database]
    rec --> db
    auth --> db
```

| Layer | Modules | Notes |
|---|---|---|
| Entry | `cli.py`, `__main__.py` | Loads `.env`, checks the calendar, wires up dependencies, maps exceptions to exit codes and Telegram alerts |
| Orchestration | `runner.py` | One `DailyRunner.run()` = reconcile, then rank, then decide, then buy, then wait for the fill, then GTT, then notify |
| Domain (pure, I/O-free) | `ranking.py`, `strategy.py`, `utils.round_to_tick` | Fully unit-tested, deterministic |
| Integration | `broker.py`, `market_data.py`, `auth.py`, `notifier.py` | Network adapters behind small interfaces so they can be faked in tests |
| State | `db.py` | SQLite (WAL). Single source of truth for lots, P&L and idempotency |

**Key design decision:** the `Broker` interface has two implementations. `KiteBroker` talks to
Zerodha. `PaperBroker` simulates fills and GTT triggers and stores them in SQLite. Everything
above the broker (ranking, decision, lot tracking, reconciliation, notifications) runs the same
code in both modes, so a paper run exercises the real control flow.

## 4. Daily timeline (IST)

| Time | Job | What happens |
|---|---|---|
| 14:45 | `python -m etf_bot run` | Calendar check, TOTP login (token cached for the day), reconcile, rank, decide, place one CNC LIMIT buy, poll up to `ORDER_FILL_TIMEOUT_SEC`, place a GTT for the fill, send the Telegram summary |
| 15:35 | `python -m etf_bot reconcile` | Picks up late or partial fills, places GTTs for them, syncs exits, sends a short summary |

Kite access tokens expire at about 06:00 the next day, so each trading day starts with one fresh
login. Re-runs on the same day reuse the cached token after a `profile()` check.

## 5. Run sequence

```mermaid
sequenceDiagram
    participant C as cron
    participant R as DailyRunner
    participant D as SQLite
    participant M as MarketData
    participant B as Broker
    participant T as Telegram
    C->>R: run
    R->>D: begin_run(today)  (INSERT OR IGNORE)
    R->>M: snapshots(watchlist)  (yfinance 1y + Kite quote)
    R->>B: reconcile: order_status / gtt_result / holdings
    R->>D: update lots (OPEN / CLOSED / P&L)
    R->>R: rank_etfs() then decide()
    alt BUY and run status is STARTED/FAILED
        R->>D: claim_buy()  atomic CAS to ORDER_PENDING
        R->>B: place_buy_limit(tag=ETFSHOPyyyymmdd)
        R->>D: create lot PENDING_BUY, run ORDER_PLACED
        R->>B: poll order_status (timeout)
        R->>B: place_gtt_sell(buy*1.06)
        R->>D: lot OPEN + gtt_id
    else NO BUY / already done
        R->>D: run NO_BUY (reason)
    end
    R->>T: daily summary
```

## 6. State model

### Lot lifecycle (one row per buy, which is one slot)

```mermaid
stateDiagram-v2
    [*] --> PENDING_BUY: buy order placed
    PENDING_BUY --> OPEN: COMPLETE (or partial fill, then the order ended)
    PENDING_BUY --> CANCELLED: rejected / cancelled with 0 filled
    OPEN --> OPEN: GTT placed / re-placed (expired, deleted, failed)
    OPEN --> CLOSED: GTT sell (or direct sell) COMPLETE, realized P&L booked
```

A slot is busy while its lot is `PENDING_BUY` or `OPEN`. Closing a lot frees the slot. When
`COMPOUND_PROFITS=true`, the realized P&L is added to capital, so the slot size becomes
`(capital + realized P&L) / 40`.

### Daily run lifecycle (idempotency lock)

```mermaid
stateDiagram-v2
    [*] --> STARTED: begin_run
    STARTED --> NO_BUY: decision = none
    STARTED --> ORDER_PENDING: claim_buy (atomic CAS)
    FAILED --> ORDER_PENDING: retry allowed (no order reached broker)
    ORDER_PENDING --> ORDER_PLACED: order id stored
    ORDER_PENDING --> FAILED: place_order raised and no tagged order found
    ORDER_PENDING --> ORDER_PLACED: crash recovery found tagged order
```

A buy is allowed only from `STARTED` or `FAILED`. The move to `ORDER_PENDING` is a conditional
`UPDATE ... WHERE status IN (...)`, so two processes racing on the same day cannot both place an
order. Every buy order carries the tag `ETFSHOP<yyyymmdd>`. If the process crashes between
sending an order and saving its id, the next run finds that order in `kite.orders()` by tag and
adopts it instead of buying again.

## 7. Data sources

| Data | Source | Why |
|---|---|---|
| 52-week high | `yfinance` (`<SYMBOL>.NS`, 1y daily `Close` by default, or `High`), combined with today's high and the LTP | Free. The Personal tier has no historical API |
| LTP | Kite `quote()`. In `LTP_SOURCE=auto`, falls back to yfinance 1-minute bars | **Caveat:** the free Personal tier is documented as excluding market-data APIs. In `auto` mode the bot detects the permission error, uses yfinance, and flags this in Telegram |
| Holdings, positions, margins, orders, GTTs | Kite | Authoritative broker state |

## 8. Reliability and safety guardrails

- **Calendar:** weekends and the built-in NSE holiday list (2025–2026, extendable with
  `NSE_HOLIDAYS_FILE`). If the current year is missing from the list, the bot logs a warning.
- **Order window:** live buys only between 09:15 and 15:25 IST.
- **Never MARKET:** buys are CNC LIMIT at `LTP × 1.001`, rounded up to the tick. Exits are GTT
  single-leg CNC LIMIT orders at `buy × 1.06`, rounded up to the tick.
- **No retry on writes:** order and GTT placement are never retried blindly. Only read calls
  are retried, with exponential backoff.
- **Funds checks:** strategy cash (`capital − cost of active lots`) and broker
  `margins().net` must both cover the order value.
- **Per-lot fault isolation:** a reconciliation error on one lot becomes a Telegram warning and
  does not abort the others.
- **Holdings cross-check:** if Kite holds fewer units than the DB expects for a symbol, the bot
  sends a warning (for example, after a manual sell outside the bot).
- **Direct-sell fallback:** if the price is already at or within 0.25% of the target when an
  exit is (re)placed, a GTT would be rejected, so the bot places a CNC LIMIT sell instead.
- **Paper and live separation:** a separate default DB file (`etf_shop_paper.db`), plus an
  `is_paper` column and a `mode` key on every row.

## 9. Security

- Secrets are read only from `.env`, which is git-ignored. Keep it at `chmod 600`.
- The access token is cached in SQLite for the day only. Protect `data/` with the same
  permissions as `.env`.
- `HTTPS_PROXY` is passed explicitly to the Kite client and the login session. This supports
  static-IP routing, which SEBI's retail-algo framework and Zerodha require for order APIs.
- Automating the Kite login with TOTP is common practice, but it is your own responsibility
  under Zerodha's terms. Keep the TOTP secret as safe as your password.

### Web dashboard (`etf_bot/web`, `python -m etf_bot web`)

- **Read-only.** The dashboard never imports the broker and has no route that writes trading
  state. It opens the PAPER and LIVE DBs lazily and shows "no database yet" if a file is missing
  (it never creates one). Every query is filtered by `is_paper`/`mode`, so the two stay isolated
  even if both modes point at one file.
- **Concurrency.** SQLite runs in WAL mode with `busy_timeout=30000`, so dashboard reads never
  block, and never get blocked by, the 14:45/15:35 cron writes. Rows are fully fetched while the
  connection lock is held, because one connection is shared across the web threadpool. Migrations
  are additive and idempotent and tolerate a concurrent `ALTER TABLE` from another process.
- **Fail closed.** `UI_PASSWORD` is required, and binding to a non-loopback host requires 12+
  characters. The default bind is `127.0.0.1:8080`. On Oracle Cloud, keep it on loopback and
  publish it through an HTTPS reverse proxy (Caddy/nginx) or an SSH tunnel, then set
  `UI_COOKIE_SECURE=true`.
- **Auth.** The password check is timing-safe (`hmac.compare_digest` on UTF-8 bytes). The login
  body is capped at 4 KB. After 5 failures in 15 minutes the client is locked out (HTTP 429);
  behind a proxy this lockout is global. The session cookie is an HMAC-signed expiry token
  (7 days), `HttpOnly` and `SameSite=Lax`, and `Secure` on https. Its key derives from
  `UI_SESSION_SECRET` (random per process if empty) plus the password, so changing either
  invalidates every session.
- **Output safety.** Jinja2 autoescaping is forced on. Pages contain no JavaScript, and the CSP
  is `default-src 'none'`. The dashboard also sends `X-Frame-Options: DENY`, `nosniff`,
  `no-store` and `no-referrer`. `/docs` and `/openapi.json` are disabled. Run messages and notes
  are redacted (URL credentials, `access_token=`-style pairs, configured secrets). CSV cells
  starting with `= + - @` (or tab/CR/LF) are prefixed with `'`. `Settings.__repr__` hides all
  secrets.
- **Dashboard writes in the runner** (`latest_quotes`, `portfolio_snapshots`) are best-effort.
  A failure is logged and never aborts a run, because an order may already have been placed.

## 10. Deployment

A small Linux VM with a static IP (or a dynamic-IP host behind a static-IP proxy), Python 3.10+,
a virtualenv, cron in IST, and the log file `logs/etf_bot.log` (rotating). Exit codes:
`0` ok or skipped, `1` failure (also sent to Telegram), `2` configuration error.
