# etf-shop-bot core

Unattended NSE ETF swing-rotation bot (Zerodha Kite Connect + yfinance). One CNC LIMIT buy/day max (~14:45 IST), per-lot +6% GTT exit, 40 slots, max 6/ETF, LIFO lots. Human docs: README.md (strategy table, CLI), ARCHITECTURE.md (state machines, guardrails), LLD.md.

## Source map (`etf_bot/`)
- `cli.py` argparse commands (rank/run/reconcile/status/login/mark-filled/mark-cancelled), logging, dependency wiring, exit codes (0 ok/skip, 1 fail, 2 config error).
- `runner.py` `DailyRunner.run()`: reconcile -> rank -> decide -> claim_buy -> place -> poll fill -> GTT -> notify.
- `strategy.py` / `ranking.py` / `utils.round_to_tick`: pure, I/O-free domain logic.
- `reconcile.py` `Reconciler`: fills, partial fills, GTT exits, GTT re-placement, direct-sell fallback, holdings cross-check.
- `broker.py` `Broker` ABC -> `KiteBroker` (live), `PaperBroker` (DRY_RUN, SQLite-backed).
- `market_data.py` 52W high (yfinance) + LTP (Kite quote, yfinance fallback). `auth.py` TOTP login + daily token cache. `db.py` SQLite repo (`Lot`, `PaperOrder`, `daily_runs`, kv). `notifier.py` Telegram. `market_calendar.py` hardcoded NSE holidays 2025-2026. `config.py` frozen `Settings` from env (secret fields `repr=False`). `constants.py`.
- `web/` read-only FastAPI dashboard (`python -m etf_bot web`): `app.py` auth/routes/CSV, `queries.py` view-model math + `redact()`, `templates/` (no JS, strict CSP). Security model + formulas: ARCHITECTURE.md §9 "Web dashboard", LLD.md §3.

## Invariants (do not break)
- Paper and live share every code path above the Broker; only the Broker implementation differs. Never branch business logic on dry_run outside broker/market-data wiring.
- Idempotency: buy only allowed from run status STARTED/FAILED via atomic conditional UPDATE to ORDER_PENDING (`claim_buy`). Buy orders tagged `ETFSHOP<yyyymmdd>`; crash recovery adopts the tagged order.
- Never retry write calls (orders/GTTs); only read calls retry with backoff.
- Never MARKET orders. Buy limit = LTP*(1+buffer) and exit = buy*1.06, both rounded UP to tick.
- Slot busy while lot PENDING_BUY or OPEN. Slot size = (capital + realized P&L)/total_slots when COMPOUND_PROFITS.
- Per-lot reconcile errors are isolated (warn, continue).
- Paper DB separate (`data/etf_shop_paper.db`) + `is_paper` column.
- NSE holiday list must be extended yearly in `market_calendar.py`.
- Web never imports broker / never writes trading state. Fail closed: no UI_PASSWORD = no start; non-loopback bind needs >=12 chars; default host 127.0.0.1.
- Runner dashboard writes (`_save_quotes`, `_save_snapshot`) are try/except fail-soft: must never abort a run.
- `Database._exec` materializes rows under the lock (shared conn across web threads); migrations additive + tolerate concurrent ALTER.
- `lots.charges` exists but nothing populates it yet (net == gross until a charges model is added). Net realized = gross - CLOSED charges; cash/equity subtract ALL charges.

## Further memories
- Stack, deps, Python version: `mem:tech_stack`
- CLI/test commands and Windows shell notes: `mem:suggested_commands`
- Code style, dataclass/logging/test-fake patterns: `mem:conventions`
- What to run before declaring a task done: `mem:task_completion`
