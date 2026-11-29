# ETF Shop Bot: Low-Level Design

## 1. Package layout

```
etf-shop-bot/
├── etf_bot/
│   ├── __main__.py         # python -m etf_bot → cli.main()
│   ├── cli.py              # argparse commands, logging, dependency wiring
│   ├── config.py           # Settings (frozen dataclass) ← .env
│   ├── constants.py        # watchlist, IST tz, market hours, lot/run states
│   ├── utils.py            # round_to_tick, price helpers, fmt_inr, retry, clock
│   ├── market_calendar.py  # NSE holidays, is_trading_day, market-hours checks
│   ├── db.py               # Database (SQLite): lots, daily_runs, kv, paper_orders
│   ├── market_data.py      # MarketDataService: yfinance 52W high + Kite/yf LTP
│   ├── ranking.py          # ETFSnapshot, RankedETF, rank_etfs()   (pure)
│   ├── strategy.py         # StrategyParams, Decision, decide()     (pure)
│   ├── broker.py           # Broker ABC, KiteBroker, PaperBroker
│   ├── reconcile.py        # Reconciler, ReconcileReport
│   ├── auth.py             # TOTP login → request_token → access_token
│   ├── notifier.py         # TelegramNotifier, build_summary()
│   └── runner.py           # DailyRunner, RunOutcome
└── tests/                  # pytest
```

## 2. Configuration (`config.Settings`)

| Env var | Type / default | Meaning |
|---|---|---|
| `DRY_RUN` | bool / `true` | Paper mode: `PaperBroker`, no real orders/GTTs |
| `KITE_API_KEY`, `KITE_API_SECRET` | str | Kite Connect app credentials |
| `KITE_USER_ID`, `KITE_PASSWORD`, `KITE_TOTP_SECRET` | str | Zero-touch login (required when live) |
| `TOTAL_CAPITAL` | float / `100000` | Starting capital |
| `TOTAL_SLOTS` | int / `40` | Slots (slot = capital / slots) |
| `MAX_SLOTS_PER_ETF` | int / `6` | Hard cap per ETF |
| `AVERAGING_GAP_PCT` | float / `3.0` | LTP must be ≥ this % below the LIFO buy price |
| `TARGET_PROFIT_PCT` | float / `6.0` | GTT exit target |
| `BUY_LIMIT_BUFFER_PCT` | float / `0.1` | Limit = LTP × (1 + buffer) |
| `TICK_SIZE` | float / `0.05` | Price tick for rounding |
| `TOP_N_CANDIDATES` | int / `3` | Rank window for Priority 1 & 2 |
| `COMPOUND_PROFITS` | bool / `true` | Add realized P&L to capital |
| `WATCHLIST` | csv / 10 ETFs | Override symbols |
| `LTP_SOURCE` | `auto`\|`kite`\|`yfinance` | LTP provider strategy |
| `HIGH_52W_BASIS` | `close`\|`high` / `close` | Daily column for the 52W high (`close` resists bad Yahoo ticks) |
| `ORDER_FILL_TIMEOUT_SEC` | int / `90` | Poll time after placing the buy |
| `DB_PATH` | path / `data/etf_shop.db` (live), `data/etf_shop_paper.db` (paper) | SQLite file |
| `LOG_DIR` | path / `logs` | Rotating log dir |
| `NSE_HOLIDAYS_FILE` | path / none | Extra holidays, one `YYYY-MM-DD` per line |
| `TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID` | str | Notifications (optional) |
| `HTTPS_PROXY` | url / none | Proxy for Kite + login (static IP) |

`Settings.validate()` raises `ConfigError` (exit 2) for bad ranges, unknown enums, or missing
Kite credentials in live mode.

## 3. Database schema (SQLite, WAL)

```sql
CREATE TABLE lots (
  id            INTEGER PRIMARY KEY AUTOINCREMENT,
  symbol        TEXT    NOT NULL,
  status        TEXT    NOT NULL,          -- PENDING_BUY | OPEN | CLOSED | CANCELLED
  quantity      INTEGER NOT NULL,
  buy_price     REAL    NOT NULL,          -- limit price until filled, then avg fill price
  buy_order_id  TEXT,
  buy_date      TEXT    NOT NULL,          -- ISO date (IST)
  target_price  REAL,                      -- buy_price × 1.06 rounded up to tick
  gtt_id        TEXT,
  sell_order_id TEXT,                      -- direct-sell fallback / triggered GTT order
  sell_price    REAL,
  sell_date     TEXT,
  realized_pnl  REAL,
  is_paper      INTEGER NOT NULL DEFAULT 0,
  notes         TEXT,
  created_at    TEXT NOT NULL,
  updated_at    TEXT NOT NULL
);
CREATE INDEX idx_lots_mode_status ON lots(is_paper, status, symbol);

CREATE TABLE daily_runs (
  run_date   TEXT NOT NULL,
  mode       TEXT NOT NULL,                -- LIVE | PAPER
  status     TEXT NOT NULL,                -- STARTED | NO_BUY | ORDER_PENDING | ORDER_PLACED | FAILED
  decision   TEXT,                         -- JSON of strategy.Decision
  order_id   TEXT,
  lot_id     INTEGER,
  message    TEXT,
  attempts   INTEGER NOT NULL DEFAULT 1,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL,
  PRIMARY KEY (run_date, mode)
);

CREATE TABLE kv (key TEXT PRIMARY KEY, value TEXT NOT NULL, updated_at TEXT NOT NULL);

CREATE TABLE paper_orders (                -- PaperBroker's simulated exchange
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  kind TEXT NOT NULL,                      -- BUY | SELL | GTT
  symbol TEXT NOT NULL, quantity INTEGER NOT NULL,
  price REAL NOT NULL, trigger_price REAL,
  status TEXT NOT NULL,                    -- COMPLETE | ACTIVE | TRIGGERED
  tag TEXT, created_date TEXT NOT NULL, created_at TEXT NOT NULL, updated_at TEXT NOT NULL
);
```

Key `Database` methods:

| Method | Behaviour |
|---|---|
| `begin_run(d)` | `INSERT OR IGNORE` STARTED; on conflict `attempts += 1`; returns row |
| `buy_allowed(d)` | row status ∈ {STARTED, FAILED} |
| `claim_buy(d, decision_json) -> bool` | `UPDATE … SET status='ORDER_PENDING' WHERE status IN ('STARTED','FAILED')`; `rowcount == 1` is the lock |
| `update_run(d, **fields)` | partial update |
| `create_lot(...) -> id`, `update_lot(id, **fields)` | lot CRUD (filtered by `is_paper`) |
| `lots(statuses)`, `active_lots_by_symbol()` | ordered `buy_date, id` ascending (LIFO = last element) |
| `realized_pnl()` | `SUM(realized_pnl)` of CLOSED lots |
| `kv_get / kv_set` | access-token cache |
| `total_charges(statuses=None)` | `SUM(charges)` (optionally by status) |
| `save_latest_quotes / latest_quotes / latest_ltps` | per-`mode` upsert of the last ranking (dashboard only) |
| `save_portfolio_snapshot / portfolio_snapshots` | one row per `(snap_date, mode)` (equity curve) |

Connection setup: `connect(timeout=30)`, `PRAGMA busy_timeout=30000`, `journal_mode=WAL` (file
DBs), `CREATE TABLE IF NOT EXISTS …`, then additive `_migrate()` (e.g. `lots.charges`). `_exec`
returns a fully materialized result (rows, `rowcount`, `lastrowid`) built under the lock.

Dashboard formulas (`web/queries.py`, mirrored in `DailyRunner._write_snapshot`):

| Figure | Formula |
|---|---|
| unrealized P&L | Σ (ltp − buy) × qty over OPEN lots **with** a quote; unquoted lots are valued at cost and counted in `missing_ltp_count` |
| unrealized % | unrealized ÷ cost of the *quoted* OPEN lots |
| realized (gross) | Σ `realized_pnl` of CLOSED lots |
| realized (net) | gross − Σ charges of CLOSED lots |
| cash | capital + gross realized − **all** charges − invested (PENDING_BUY + OPEN cost) |
| total equity | capital + gross realized − all charges + unrealized |
| slots used | count of PENDING_BUY + OPEN (CANCELLED/CLOSED never count) |
| win rate | CLOSED lots with net P&L > 0 ÷ CLOSED lots |
| distance to target | (target − ltp) ÷ ltp; progress = (ltp − buy) ÷ (target − buy), clamped to 0–100 |

## 4. Domain algorithms

### 4.1 Tick rounding (`utils.round_to_tick(price, tick, mode)`)

```
p ← Decimal(repr(price)) quantized to 1e-6      # strips float noise (22.650000000000002)
n ← (p / tick) rounded: nearest=HALF_UP, up=CEILING, down=FLOOR
return float(n × tick)
```
* Buy limit: `round_to_tick(ltp × 1.001, tick, "up")`. Rounding up keeps the limit at or above
  the intended +0.1% buffer. On low-priced ETFs (for example ₹9 METALIETF), rounding to the
  nearest tick would land back on the LTP and lower the chance of a fill.
* GTT target: `round_to_tick(buy × 1.06, tick, "up")`, so the exit is never below +6%.

### 4.2 Ranking (`ranking.rank_etfs`)

```
for s in snapshots with ltp > 0 and high_52w > 0 (finite):
    high ← max(high_52w, ltp)               # a fresh high means 0% fall
    fall_pct ← (high − ltp) / high × 100
sort by fall_pct DESC, symbol ASC (deterministic tie-break); rank = 1..n
```

### 4.3 Decision (`strategy.decide`)

Inputs: `ranked`, `held: {symbol: [buy_price, …] chronological}`, `slots_used`, `slot_amount`,
`params`, `available_cash` (optional).

```
if not ranked                         → NONE "no market data"
if slots_used ≥ total_slots           → NONE "all slots used"
top ← ranked[:top_n]                  # default 3
# Priority 1: fresh ETF
for r in top (rank order): if len(held[r]) == 0 → pick r (P1)
# Priority 2: averaging (only reached when every ETF in top is held)
for r in top (rank order):
    if len(held[r]) ≥ max_slots_per_etf: skip ("cap")
    last ← held[r][-1]                # LIFO: most recent buy
    if r.ltp ≤ last × (1 − gap/100) + ε → pick r (P2)
none picked                           → NONE with per-ETF reasons
qty ← floor(slot_amount / ltp);  qty < 1 → NONE
limit ← round_to_tick(ltp × (1 + buffer/100), tick, up)
if available_cash is not None and qty × limit > available_cash → NONE "slot cash exhausted"
→ BUY(symbol, qty, limit, priority)
```

How "#1 ranked ETF with 0 held slots" is read: Priority 1 looks only within the top
`TOP_N_CANDIDATES`. Otherwise the condition "only if all top 3 are already held" for Priority 2
could never be reached, because Priority 1 would always pick rank 4 or lower.

### 4.4 Runner (`runner.DailyRunner.run`)

```
begin_run(today)
snapshots ← market_data.get_snapshots(watchlist)            # warnings collected
report ← Reconciler.run(today, ltps, market_open)
ranked ← rank_etfs(snapshots)
row ← get_run(today)
if row.status == ORDER_PENDING: recover via find_orders_by_tag(tag) → adopt or mark FAILED
if row.status ∉ {STARTED, FAILED}: skip ("already done")
if live and not in 09:15–15:25 window: skip (run stays STARTED → retryable)
capital ← TOTAL_CAPITAL + (realized_pnl if COMPOUND_PROFITS)
slot_amount ← capital / TOTAL_SLOTS
decision ← decide(...)
NONE → update_run(NO_BUY)
BUY  → broker.available_cash() check (insufficient → stays STARTED, warn)
     → claim_buy() (CAS) → place_buy_limit(tag) → create_lot(PENDING_BUY) → ORDER_PLACED
     → poll order_status until terminal or timeout → Reconciler.run() (fill → OPEN → GTT)
notify(build_summary(outcome))
```

### 4.5 Reconciler (`reconcile.Reconciler.run`)

Steps run in this order. Errors are caught per lot and added to `report.warnings`.

1. **Pending buys** (`PENDING_BUY`), using `order_status(buy_order_id)`:
   * COMPLETE, or CANCELLED/REJECTED with `filled_qty > 0`: set OPEN with
     `buy_price = avg_price`, `quantity = filled_qty`, `target = round_up(avg × 1.06)`.
   * CANCELLED/REJECTED with 0 filled: set CANCELLED (frees the slot).
   * Still OPEN or UNKNOWN on a later day: send a warning and leave it for the manual
     `mark-filled` / `mark-cancelled` commands.
2. **Exits** (`OPEN`):
   * If `sell_order_id` is set, check it with `order_status`. COMPLETE closes the lot.
     CANCELLED/REJECTED clears `sell_order_id` and `gtt_id`.
   * Otherwise, if `gtt_id` is set, use `gtt_result`:
     | GTTResult.state | Action |
     |---|---|
     | ACTIVE | none |
     | SELL_PENDING | store `sell_order_id` (checked next run) |
     | FILLED | close the lot: `pnl = (fill − buy) × qty` |
     | FAILED / GONE | clear `gtt_id`, warn (re-placed in step 3) |
3. **Ensure exit orders:** for each OPEN lot with no `gtt_id` and no `sell_order_id`:
   * If `ltp ≥ target × 0.9975`, place a direct CNC LIMIT sell at the target (only when the
     market is open; otherwise warn).
   * Otherwise call `place_gtt_sell(trigger = target, limit = target, last_price = ltp)`.
4. **Holdings cross-check** (live only): for each symbol, warn if
   `kite_qty < Σ qty of OPEN lots`.

## 5. Broker interface (`broker.Broker`)

```python
place_buy_limit(symbol, quantity, price, tag) -> str          # order_id   (never retried)
place_sell_limit(symbol, quantity, price, tag) -> str         # order_id   (never retried)
order_status(order_id) -> OrderResult(status, filled_qty, avg_price, message)
find_orders_by_tag(tag) -> list[PlacedOrder]
place_gtt_sell(symbol, quantity, trigger_price, limit_price, last_price) -> str   # gtt id
gtt_result(gtt_id) -> GTTResult(state, sell_order_id, fill_price, detail)
holdings_qty() -> dict[str, int] | None      # None = unknown/skip
available_cash() -> float | None             # None = unknown/skip
update_prices(ltps) -> None                  # PaperBroker uses it for GTT triggers
```

Normalised order statuses are `COMPLETE`, `OPEN` (any working state), `CANCELLED`,
`REJECTED`, and `UNKNOWN`.

**KiteBroker**
* Buy: `place_order(variety=regular, exchange=NSE, product=CNC, order_type=LIMIT, validity=DAY, tag=ETFSHOPyyyymmdd)`.
* GTT: `place_gtt(trigger_type=single, trigger_values=[target], last_price=ltp, orders=[{SELL, qty, LIMIT, CNC, price=target}])`.
* A `triggered` GTT is resolved through `orders[0].result.order_result.order_id`, then
  `order_history`. If that order is from an earlier day and can no longer be fetched, a
  `"success"` result is treated as filled at the GTT limit price, and the result's `detail`
  records this.
* Holdings = `quantity + t1_quantity` from `holdings()`, plus the net CNC quantity from
  `positions()`.
* Cash = `margins("equity")["net"]`.

**PaperBroker** (SQLite `paper_orders`)
* Buy and sell orders fill immediately at their limit price.
* A GTT is ACTIVE until the latest LTP passed to `update_prices` is at or above its trigger.
  It then becomes TRIGGERED and fills at the limit price.
* `holdings_qty` and `available_cash` return `None`, which skips those checks.

## 6. Market data (`market_data.MarketDataService`)

* **52W high:** `yf.download([sym.NS…], period="1y", interval="1d", group_by="ticker", auto_adjust=False)`,
  then the max of the `Close` column (default) or the `High` column.
* **LTP:** if `LTP_SOURCE ∈ {auto, kite}` and a Kite client exists, use
  `kite.quote(["NSE:SYM", …])`, which gives `last_price` and `ohlc.high`. In `auto` mode any
  error falls back to yfinance `period="5d", interval="1m"`, using the last Close and the max
  High for today.
* Final high = `max(52W high, today's high, ltp)`. Symbols missing either value are skipped,
  with a warning.

## 7. Authentication (`auth`)

```
GET  https://kite.zerodha.com/connect/login?v=3&api_key=K      → session cookies, sess_id URL
POST https://kite.zerodha.com/api/login  {user_id, password}  → data.request_id
POST https://kite.zerodha.com/api/twofa  {user_id, request_id, twofa_value=TOTP, twofa_type=totp}
GET  <connect URL>&skip_session=true  (manual redirects)      → Location contains request_token
KiteConnect.generate_session(request_token, api_secret)       → access_token
```
* If fewer than 3 s remain in the 30 s TOTP window, wait for the next code. An invalid TOTP is
  retried once.
* Tokens are cached in `kv["kite_access_token"] = {"date": today, "token": …}` and validated
  with `profile()`. A `TokenException` forces a fresh login.

## 8. Telegram message (HTML parse mode)

```
🛒 ETF Shop · Mon 30 Nov 2026 · PAPER
Top 5 · fall from 52W high
<pre>#  ETF          LTP   Fall%  Slots
1  PHARMABEES  21.30  12.35     2 …</pre>
Today
🟢 BUY 117 × ITBEES @ ₹21.35 (P1 new ETF) · order 2511…
🎯 GTT SELL 117 ITBEES @ ₹22.65 · id 98765
💰 EXIT ITBEES 117: ₹21.35 → ₹22.65 = +₹152.10
Portfolio
Slots 12/40 · slot ₹2,512.30 · realized P&L ₹4,321.50
⚠️ Warnings …
```
Messages are cut to fit Telegram's 4096-character limit. Send failures are logged and never
abort a run.

## 9. Error handling matrix

| Failure | Behaviour |
|---|---|
| Config invalid | exit 2, log, no Telegram (it may not be configured) |
| Holiday / weekend | log, exit 0 (use `--ignore-holiday` to override) |
| Login fails (live) | exit 1, Telegram alert; run row untouched → retry allowed |
| Login fails (paper) | warn, use yfinance LTP |
| yfinance empty for all symbols | `MarketDataError`, exit 1, alert |
| Kite quote permission error | `auto`: yfinance fallback + warning; `kite`: error |
| `place_order` raises | look up tagged orders; adopt if found, else run → FAILED (retryable), alert |
| Buy rejected by RMS later | lot → CANCELLED at reconcile; run stays ORDER_PLACED (no second buy that day) |
| GTT placement fails | warning; retried by next reconcile |
| GTT expired/deleted/order rejected | re-placed next reconcile, warning |
| Telegram fails | logged only |

## 10. CLI

```
python -m etf_bot run        [--ignore-holiday] [--ignore-market-hours]
python -m etf_bot reconcile  [--ignore-holiday]
python -m etf_bot rank                       # ranking + decision preview, no orders
python -m etf_bot login                      # test TOTP login
python -m etf_bot status                     # lots, slots, P&L, recent runs
python -m etf_bot mark-filled LOT_ID --price P --qty Q
python -m etf_bot mark-cancelled LOT_ID
python -m etf_bot web        [--host H] [--port P]   # read-only dashboard (UI_PASSWORD required)
```

## 11. Test plan (`pytest`)

| File | Covers |
|---|---|
| `test_utils.py` | tick rounding (nearest/up/down, float noise, invalid input), buy-limit/target helpers, INR formatting |
| `test_ranking.py` | sort order, LTP above high gives 0%, invalid data skipped, tie-break |
| `test_strategy.py` | P1 fresh pick, P1 limited to top-N, P2 3% gap (2.9% no, 3.0% yes), LIFO reference, 6-slot cap, 40-slot cap, qty floor, qty 0, cash limit |
| `test_db.py` | idempotent `begin_run`, CAS `claim_buy`, paper/live isolation, P&L sum |
| `test_reconcile.py` | buy fill → OPEN + GTT, cancel → slot freed, GTT trigger → CLOSED + P&L, GONE → re-placed, direct-sell fallback |
| `test_kite_broker.py` | Kite payload shapes, status normalisation, triggered-GTT resolution (mocked client) |
| `test_runner.py` | end-to-end paper run, second run same day places nothing, ORDER_PENDING crash recovery, order window |
| `test_calendar.py` | weekends, holidays, extra holiday file |
| `test_auth.py` | request_token extraction from redirect chain (no network) |
| `test_hardening.py` | legacy-DB migration (no data loss, idempotent, concurrent ALTER), WAL + busy timeout, WAL reads during a write lock, shared-connection threading, PAPER/LIVE isolation of quotes/snapshots/charges, runner fail-soft dashboard writes, secret-free `Settings` repr |
| `test_web.py` | auth redirects, timing-safe/non-ASCII login, body cap, lockout, cookie flags, token tamper/expiry, security headers, XSS escaping, secret redaction, CSV formula injection, mode isolation, P&L/cash/win-rate/target math edge cases, CLI bind fail-closed |
