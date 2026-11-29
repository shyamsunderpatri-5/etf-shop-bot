# Task completion
- Run `python -m pytest`; all must pass (baseline 209 tests, 2026-11-29). Add tests for new behaviour, offline only.
- No linter/formatter/type-checker configured; just keep existing style (`mem:conventions`).
- If config keys changed: update `Settings`, `.env.example`, README.
- If strategy/state-machine behaviour changed: update README/ARCHITECTURE.md/LLD.md.
- Optional smoke test: `python -m etf_bot rank` (needs network/.env; never `run` live).

- Web tests: starlette 0.36 TestClient breaks with httpx>=0.28; tests/test_web.py has an ASGITransport fallback shim.