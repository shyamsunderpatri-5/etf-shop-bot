# ETF Shop Bot (ETF ki Dukaan)

Automated swing-rotation bot for 10 liquid NSE ETFs, using Zerodha Kite Connect (Personal API)
and `yfinance`.

* Ranks the ETFs by % fall from their 52-week high.
* Places **at most one** CNC **LIMIT** buy per trading day, at about 14:45 IST.
* Uses 40 equal slots, with a cap of 6 slots per ETF and LIFO lot tracking.
* Every filled lot gets its own **GTT sell at +6%**. Exits free the slot, and the profit is
  recycled into capital.
* Logs in with TOTP, needs no manual steps, runs in paper mode by default, and sends a Telegram
  summary.

Design docs: [ARCHITECTURE.md](ARCHITECTURE.md) · [LLD.md](LLD.md)

> ⚠️ **This is real-money automation. Run it in `DRY_RUN=true` for a few weeks first.** Nothing
> here is investment advice. You alone are responsible for the orders it places.

---

## 1. Strategy recap

| Rule | Implementation |
|---|---|
| Watchlist | NIFTYBEES, JUNIORBEES, MID150BEES, BANKBEES, CPSEETF, ITBEES, PHARMABEES, AUTOBEES, METALIETF, GOLDBEES |
| Slot | `(TOTAL_CAPITAL + realized P&L) / 40`, about ₹2,500 at the start |
| Ranking | `(52W high − LTP) / 52W high`, deepest fall first |
| Priority 1 | Highest-ranked ETF **within the top 3** that has 0 slots held |
| Priority 2 | Only if all of the top 3 are held: the highest-ranked of them with < 6 slots **and** LTP ≥ 3.0% below its most recent (LIFO) buy price |
| Order | `qty = floor(slot / LTP)`. CNC LIMIT at `LTP × 1.001`, rounded **up** to the 0.05 tick |
| Exit | GTT single-leg CNC LIMIT SELL of that lot's qty at `buy × 1.06`, rounded **up** to the tick |

Rounding up keeps the buy limit at or above the +0.1% buffer. That helps on low-priced ETFs:
on METALIETF at ₹12, rounding to the nearest tick would land back on the LTP. Rounding up also
keeps every exit at +6% or more.

## 2. Setup

```bash
git clone <your repo> etf-shop-bot && cd etf-shop-bot
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env && chmod 600 .env
```

### 2.1 Kite Connect app
1. Go to <https://developers.kite.trade> and create a **Personal** app.
2. Set **Redirect URL** to `http://127.0.0.1/`. The bot reads the `request_token` from the
   redirect itself, so nothing needs to listen on that address.
3. Copy the API key and secret into `.env`.
4. **Static IP:** under SEBI's retail-algo framework, Zerodha requires order APIs to come from a
   whitelisted static IP. Register your server's IP in the Kite developer console. If your host
   has a dynamic IP, set `HTTPS_PROXY` to a static-IP proxy. It is applied to the Kite API and
   the login flow.

### 2.2 TOTP secret
1. In Kite, go to **My profile → Password & Security → Enable external 2FA TOTP**.
2. When the QR code appears, click **"Can't scan? Copy the key"**. Put that base32 string in
   `KITE_TOTP_SECRET`. Also add it to your authenticator app.
3. Test it with `python -m etf_bot login`.

### 2.3 Telegram
1. Talk to [@BotFather](https://t.me/BotFather), run `/newbot`, and copy the token into
   `TELEGRAM_BOT_TOKEN`.
2. Send your bot any message. Then open `https://api.telegram.org/bot<TOKEN>/getUpdates` and
   copy `chat.id` into `TELEGRAM_CHAT_ID`.

### 2.4 Market-data caveat on the ₹0 Personal tier
The free Personal plan is documented as **not** including market-data APIs such as quote, LTP
and historical data. With `LTP_SOURCE=auto` (the default), the bot tries `kite.quote()` first.
If that is denied, it falls back to yfinance 1-minute prices and adds a warning to Telegram.
These prices can lag by a few minutes, which is fine for a once-a-day marketable limit order.
If you add the paid Connect market-data plan, Kite LTP is used automatically.

## 3. Usage

```bash
python -m etf_bot rank                 # ranking + decision preview, never orders
python -m etf_bot run                  # the daily job
python -m etf_bot reconcile            # sync late fills / GTT exits, place missing GTTs
python -m etf_bot status               # lots, slots, P&L, last runs
python -m etf_bot login                # test TOTP login
python -m etf_bot mark-filled 12 --price 34.05 --qty 73   # manual fix for an unresolved lot
python -m etf_bot mark-cancelled 12
python -m etf_bot web                  # read-only dashboard on http://127.0.0.1:8080
```

**Web dashboard.** Set `UI_PASSWORD` in `.env` first; without it the dashboard refuses to start.
It binds to `127.0.0.1` by default. On a cloud VM, don't open the port. Either tunnel it
(`ssh -L 8080:127.0.0.1:8080 vm`) or put an HTTPS reverse proxy in front and set
`UI_COOKIE_SECURE=true`. `--host 0.0.0.0` needs a password of at least 12 characters. The other
settings (`WEB_HOST`, `WEB_PORT`, `UI_SESSION_SECRET`) are described in `.env.example`.

Flags: `--env-file PATH`, `-v`. On `run`: `--ignore-holiday`, `--ignore-market-hours`.
On `reconcile`: `--ignore-holiday`.

**Paper mode** (`DRY_RUN=true`) runs everything except real orders and GTTs. It uses its own DB
(`data/etf_shop_paper.db`). Simulated buys fill at the limit price. Simulated GTTs trigger when a
later run sees LTP ≥ target. If Kite credentials are absent, it uses yfinance prices only.

**Going live:**
1. Set `DRY_RUN=false`.
2. Fund the account.
3. Run `python -m etf_bot rank` to sanity-check the ranking.
4. Let cron take over.

If you already hold some of these ETFs outside the bot, the bot does **not** count them as slots.
The holdings cross-check only warns when Kite holds *fewer* units than the bot expects.

## 4. Scheduling (Linux crontab)

The cron lines below assume the server clock is in IST:

```bash
sudo timedatectl set-timezone Asia/Kolkata
crontab -e
```

```cron
# ETF Shop: daily buy at 14:45 IST, end-of-day reconcile at 15:35 IST (Mon–Fri)
45 14 * * 1-5  cd /opt/etf-shop-bot && .venv/bin/python -m etf_bot run       >> logs/cron.log 2>&1
35 15 * * 1-5  cd /opt/etf-shop-bot && .venv/bin/python -m etf_bot reconcile >> logs/cron.log 2>&1
```

If the server must stay on UTC, use `15 9 * * 1-5` (09:15 UTC = 14:45 IST) and
`5 10 * * 1-5`. You can also prefix the file with `CRON_TZ=Asia/Kolkata` if your cron supports
it (cronie does; Debian's default cron does not).

The bot itself skips NSE holidays. Cron only filters weekends. The 15:35 reconcile catches buys
that filled after the 90 s polling window and places their GTTs. It also books any GTT exits from
the day.

*(Windows: use Task Scheduler with
`python -m etf_bot run` and "Start in" set to the project folder.)*

## 5. Safety and idempotency

* **One buy per day.** The `daily_runs` row moves to `ORDER_PENDING` through an atomic SQLite
  compare-and-set. Running `run` again, or two cron jobs overlapping, cannot buy twice.
* **Crash-safe.** Each buy carries the tag `ETFSHOP<yyyymmdd>`. If the process dies after
  sending an order, the next run finds that order by tag and adopts it instead of buying again.
* **Retryable failures.** Insufficient funds, missing market data, or a run outside the
  09:15–15:25 window leave the day retryable. Just run `run` again.
* **Writes are never retried blindly.** Only read calls (order history, holdings, GTT status)
  are retried with backoff.
* **GTTs are self-healing.** Expired, deleted or rejected GTTs are re-placed at the next run. If
  the price is already at the target, a direct LIMIT sell is placed instead.
* **NSE holidays.** The 2025–2026 lists are built in. NSE publishes the next year each December.
  Add it to `etf_bot/market_calendar.py` or to `NSE_HOLIDAYS_FILE`. The bot logs a warning when
  the current year is missing.
* **52W high basis.** The default is daily **close** (`HIGH_52W_BASIS=close`), because Yahoo's
  intraday highs for NSE ETFs contain bad ticks. For example, the CPSEETF data shows a High of
  112 on a day that closed at 99.36. Set it to `high` to use intraday highs.
* **P&L is gross** (before brokerage, STT, stamp duty and DP charges).

## 6. Tests

```bash
pytest
```

144 tests cover tick rounding, ranking, Priority 1/2 selection, the 3% averaging gap (2.9%
rejected, 3.0% accepted), LIFO reference price, the 6-slot and 40-slot caps, quantity floor,
idempotency (same-day re-run, CAS lock across connections, crash recovery), reconciliation
(fills, partial fills, rejections, GTT exits, re-placement, direct-sell fallback), Kite payload
shapes, market-data fallback, config parsing, holiday calendar, login redirect parsing, and
Telegram formatting. No test touches the network.

## 7. Project layout

```
etf_bot/
  cli.py            commands, logging, wiring
  runner.py         daily orchestration
  strategy.py       pure buy-decision engine
  ranking.py        pure ranking
  reconcile.py      fills / GTT / exits / holdings sync
  broker.py         KiteBroker (live) + PaperBroker (DRY_RUN)
  market_data.py    yfinance 52W high + Kite/yfinance LTP
  auth.py           TOTP login + token cache
  db.py             SQLite repository
  notifier.py       Telegram
  market_calendar.py, config.py, constants.py, utils.py
tests/              pytest suite
```
