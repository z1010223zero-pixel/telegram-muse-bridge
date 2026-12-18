"""Shared Web Control / Web Wake account selection policy.

Pure Python standard library only. Provides a single source of truth for
determining which Telegram and WeChat accounts require the privileged
Web Control / Web Wake worker environment (Playwright + ``muse-wake-*``),
strictly excluding read-only ``notify_native_approvals`` observers.
"""

from __future__ import annotations

from typing import Any, Sequence


def effective_flag(account_val: bool | None, global_val: bool) -> bool:
    """Resolve a per-account tri-state boolean flag against its global default."""
    return bool(account_val) if account_val is not None else bool(global_val)


def tg_web_control_accounts(cfg: Any) -> list[Any]:
    """Return Telegram accounts that require Web Control worker capabilities.

    Includes accounts with ``enable_native_approvals``, ``enable_browser_screenshots``,
    or ``enable_live_browser_preview`` effectively enabled. Read-only
    ``notify_native_approvals`` does not require a Web Control worker.
    """
    accounts = getattr(cfg, "accounts", None) or ()
    global_native = bool(getattr(cfg, "enable_native_approvals", False))
    global_screen = bool(getattr(cfg, "enable_browser_screenshots", False))
    global_preview = bool(getattr(cfg, "enable_live_browser_preview", False))
    global_media = bool(getattr(cfg, "enable_cloud_media_forwarding", False))
    return [
        acct
        for acct in accounts
        if effective_flag(getattr(acct, "enable_native_approvals", None), global_native)
        or effective_flag(getattr(acct, "enable_browser_screenshots", None), global_screen)
        or effective_flag(getattr(acct, "enable_live_browser_preview", None), global_preview)
        or effective_flag(getattr(acct, "enable_cloud_media_forwarding", None), global_media)
    ]


def wechat_web_control_accounts(wcfg: Any) -> list[Any]:
    """Return WeChat accounts that require Web Control / Web Wake worker capabilities.

    Includes accounts with ``enable_native_approvals`` or
    ``enable_browser_screenshots`` effectively enabled, or with a non-empty
    ``web_wake_profile`` configured. Strictly excludes read-only
    ``notify_native_approvals`` observers.
    """
    accounts = getattr(wcfg, "accounts", None) or ()
    global_native = bool(getattr(wcfg, "enable_native_approvals", False))
    global_screen = bool(getattr(wcfg, "enable_browser_screenshots", False))
    global_media = bool(getattr(wcfg, "enable_cloud_media_forwarding", False))
    return [
        acct
        for acct in accounts
        if effective_flag(getattr(acct, "enable_native_approvals", None), global_native)
        or effective_flag(getattr(acct, "enable_browser_screenshots", None), global_screen)
        or effective_flag(getattr(acct, "enable_cloud_media_forwarding", None), global_media)
        or bool(str(getattr(acct, "web_wake_profile", None) or "").strip())
    ]


def required_web_wake_profiles(accounts: Sequence[Any]) -> list[str]:
    """Return deduplicated, order-preserving non-empty ``web_wake_profile`` names."""
    profiles: list[str] = []
    seen: set[str] = set()
    for acct in accounts:
        raw = getattr(acct, "web_wake_profile", None)
        if raw is None:
            continue
        prof = str(raw).strip()
        if not prof or prof in seen:
            continue
        seen.add(prof)
        profiles.append(prof)
    return profiles
