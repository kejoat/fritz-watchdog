# Copilot Instructions (`fritz-watchdog`)

Read `CLAUDE.md` in the repository root for the full rules. Key rules for reviews and edits:

- **Public repository:** never commit secrets, `.env` files, private IP ranges, MAC addresses, usernames, device names, email addresses, or host-specific paths. Keep examples generic (`fritz.box`, `/mnt/POOL/...`).
- **Standard library only:** code must run on stock `python:3.13-alpine` without third-party runtime dependencies.
- **Metrics isolation:** `app/watchdog_metrics.py` must never block, delay, or crash the main watchdog loop.
- **Safety:** never run `ForceTermination`, `RequestConnection`, or `Reboot` against a real router without explicit confirmation. Use `--dry-run`, `--check-box`, or unit tests (`python -m unittest discover -s tests -v`).
- **Credentials:** never read, print, or log credential files; only `app/fritz_common.py` loads them.
- **Git workflow:** no direct commits to `main`. Use Conventional Commits in English (`feat/`, `fix/`, `docs/`, `test/`, `chore/`).
