# Tech stack
- Python 3.10+ required (dev machine: 3.12.8). Package `etf_bot`, run as `python -m etf_bot`.
- Deps (`requirements.txt`): kiteconnect>=5.0.1,<6 (pinned major), yfinance, pandas>=2, pyotp, requests, python-dotenv. pytest>=8.
- No build system/pyproject, no linter/formatter/type-checker configured.
- Storage: SQLite (WAL). Config: `.env` (template `.env.example`), git-ignored; `data/`, `logs/`, `*.db` ignored.
- Prod target is Linux cron in IST; Windows works via Task Scheduler.
