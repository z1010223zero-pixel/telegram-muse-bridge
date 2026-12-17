## Summary

- What does this PR change and why?

## Security & Compatibility Checklist

- [ ] No real tokens, cookies, credentials, or sensitive payloads committed
- [ ] New remote-control or network capabilities are fail-closed / default-off
- [ ] SQLite ledger changes are additive and backward-compatible
- [ ] Docs (`README.md` / `README_ZH.md` / `CHANGELOG.md`) updated if user-facing

## Verification

- [ ] `compileall` passed
- [ ] `gadget-gateway/tests` passed
- [ ] `wechat-bridge/tests` passed
- [ ] `tests` (legacy bridge), `test_turn_driver.py`, and `test_socket_io.py` passed
