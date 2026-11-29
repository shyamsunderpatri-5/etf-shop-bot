# Conventions
- Every module starts with `from __future__ import annotations`; modern hints (`list[str]`, `X | None`).
- Logging: `log = logging.getLogger(__name__)` per module (cli uses `"etf_bot"`). No print.
- Value objects are `@dataclass(frozen=True)` (Settings, StrategyParams, Decision, ETFSnapshot, RankedETF, broker results); mutable state records are plain `@dataclass` (Lot, RunOutcome, ReconcileReport).
- Domain errors subclass builtins: `ConfigError(ValueError)`, `LoginError(RuntimeError)`, `MarketDataError(RuntimeError)`.
- Config parsing via private helpers `_bool/_num/_str` over a `Mapping` env; numbers accept `_` and `,`. New settings: add field with default to `Settings` + parsing + `.env.example` entry.
- Short module docstrings; terse code, no heavy docstring convention.
- Tests: no network ever. Use fakes in `tests/conftest.py` (`FakeMarketData`, `FakeNotifier`, `ranked()` helper) and fixtures `cfg` (dry_run, timeout 0), `db` (`Database(":memory:", paper=True)`), `market_time` (IST Monday 14:45), `snapshots`. Broker fakes/PaperBroker used instead of Kite.
