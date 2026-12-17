# Security Policy

## Security Model

`telegram-muse-bridge` handles personal AI assistant sessions, Telegram bot tokens, WeChat iLink credentials, and optional isolated Muse Web profiles. The codebase follows these hard security invariants:

- **Fail-closed authorization**: Unauthorized Telegram users/chats and non-owner WeChat senders are dropped by default; per-account ACLs prevent cross-account privilege leakage.
- **Zero public listening ports**: Both Telegram (`getUpdates`) and WeChat (iLink) use outbound HTTPS long-polling with redirects disabled and secret redaction on all logs/errors.
- **Process & credential isolation**: Optional Web Wake and Web Control workers (`muse_profile.py`, `muse_web_control.py`) run strictly as unprivileged per-account OS users (`muse-wake-<account>`, `0700` home) and never export cookies or tokens to the gateway.
- **Approval & media safety**: Native approval callbacks use opaque single-use tokens verified with atomic SQLite `BEGIN IMMEDIATE` CAS, block inline Allow for payment/checkout approvals, and enforce strict magic-byte, dimension, SHA-256, `O_NOFOLLOW`, and quota limits on all artifacts.

## Supported Versions

| Version | Supported |
| :--- | :---: |
| `3.3.x` (`main`) | Yes |
| `3.2.x` | Security fixes only |
| `< 3.2` | No |

## Reporting a Vulnerability

Please **do not** open a public GitHub issue for security vulnerabilities, credential leaks, or privilege-escalation findings.

1. Use GitHub's **Private Vulnerability Reporting** ("Security" tab → "Report a vulnerability") on this repository, or contact the maintainer privately with reproduction steps and impact.
2. Never include real bot tokens, cookies, SQLite databases, or sensitive approval payloads in reports or logs.
3. We aim to acknowledge reports within 72 hours and ship a verified fix with regression tests before public disclosure.
