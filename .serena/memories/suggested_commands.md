# Commands
- Install: `pip install -r requirements.txt` (no .venv exists in the repo on this machine; global Python used).
- Tests: `python -m pytest` (pytest.ini: testpaths=tests, -q). Fully offline, ~16s.
- CLI: `python -m etf_bot rank|run|reconcile|status|login`, `mark-filled <lot_id> --price P --qty Q`, `mark-cancelled <lot_id>`. Global flags `--env-file PATH`, `-v`; `run --ignore-holiday --ignore-market-hours`; `reconcile --ignore-holiday`.
- `rank` is safe (never orders). `run` with DRY_RUN=false places real orders: never run it without explicit user consent.

## Windows notes
- Primary shell is PowerShell 5.1: no `&&`; use `;` or `if ($?) {}`. Bash tool (Git Bash) also available.
- README uses unix venv activation; on Windows it is `.venv\Scripts\activate`. `chmod 600` has no effect.
