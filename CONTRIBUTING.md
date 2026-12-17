# Contributing to Telegram & WeChat Muse Bridge

Thank you for your interest in contributing! Bug fixes, documentation improvements, tests, and well-scoped feature PRs are very welcome.

## Development Setup

```bash
git clone https://github.com/z1010223zero-pixel/telegram-muse-bridge.git
cd telegram-muse-bridge
python3 -m venv .venv
.venv/bin/pip install -r wechat-bridge/requirements.txt
```

> Note: `gadget-gateway/` core runtime stays **Python 3.10+ stdlib-only** so Mode 2 Telegram deployments require zero third-party `pip` packages.

## Running the Test Suite

Run all 5 CI checks before opening a PR:

```bash
python3 -m compileall -q telegram-bridge gadget-gateway custom-connectors tests wechat-bridge
PYTHONPATH=gadget-gateway python3 -m unittest discover -s gadget-gateway/tests -v
PYTHONPATH=gadget-gateway python3 -m unittest discover -s wechat-bridge/tests -v
PYTHONPATH=gadget-gateway python3 -m unittest discover -s tests -v
PYTHONPATH=gadget-gateway python3 gadget-gateway/tests/test_turn_driver.py
PYTHONPATH=gadget-gateway python3 gadget-gateway/tests/test_socket_io.py
```

## Pull Request Guidelines

- Keep changes focused and add offline unit tests for new behavior or bug fixes.
- Respect all security boundaries in [`SECURITY.md`](SECURITY.md) (no secret logging, no cookie export, fail-closed defaults for new remote-control capabilities).
- Never commit real credentials, tokens, cookies, chat transcripts, or production SQLite databases.
- Update `README.md` / `README_ZH.md` / `CHANGELOG.md` when adding user-facing commands or config flags.
