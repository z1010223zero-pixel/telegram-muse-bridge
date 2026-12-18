from __future__ import annotations

import ipaddress
import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit

DEFAULT_ILINK_API_BASE = "https://ilinkai.weixin.qq.com"
DEFAULT_LONG_POLL_TIMEOUT_SEC = 35
DEFAULT_BURST_WINDOW_SEC = 3
DEFAULT_INBOX_MAX_BYTES = 20 * 1024 * 1024
DEFAULT_INBOX_ACCOUNT_QUOTA_BYTES = 200 * 1024 * 1024
DEFAULT_INBOX_GLOBAL_QUOTA_BYTES = 1024 * 1024 * 1024
DEFAULT_INBOX_RETENTION_SEC = 86400
DEFAULT_TOKEN_STALE_GRACE_SEC = 3600
DEFAULT_EXPIRY_ALERT_REPEAT_SEC = 3600
DEFAULT_POLL_FAIL_ALERT_SEC = 600
DEFAULT_ALERT_WEBHOOK_TIMEOUT_SEC = 10.0
WAKE_PROFILE_RE = re.compile(r"muse-wake-[a-z0-9-]+")
SHA256_RE = re.compile(r"[0-9a-f]{64}")


@dataclass(frozen=True)
class WeChatAccountConfig:
    name: str
    muse_account: str
    socket_path: str
    systemd_unit: str
    allowed_user_ids: frozenset[str] = field(default_factory=frozenset)
    use_side_chat: bool = True
    notify_on_wake: bool = True
    idle_timeout_sec: int = 600
    wake_timeout_sec: int = 600
    web_wake_cookie_file: str | None = None
    web_wake_profile: str | None = None
    web_wake_vm_sha256: str = ""
    web_wake_after_sec: int = 15
    start_cmd: list[str] | None = None
    stop_cmd: list[str] | None = None
    is_active_cmd: list[str] | None = None
    notify_native_approvals: bool | None = None
    enable_native_approvals: bool | None = None
    enable_browser_screenshots: bool | None = None
    enable_cloud_media_forwarding: bool | None = None

    def get_start_cmd(self) -> list[str]:
        return self.start_cmd or ["systemctl", "start", self.systemd_unit]

    def get_stop_cmd(self) -> list[str]:
        return self.stop_cmd or ["systemctl", "stop", self.systemd_unit]

    def get_is_active_cmd(self) -> list[str]:
        return self.is_active_cmd or ["systemctl", "is-active", "--quiet", self.systemd_unit]


@dataclass(frozen=True)
class WeChatGatewayConfig:
    turn_db: str
    state_file: str
    credential_dir: str
    inbox_dir: str
    ilink_api_base: str = DEFAULT_ILINK_API_BASE
    allow_fake_ip_dns: bool = False
    long_poll_timeout_sec: int = DEFAULT_LONG_POLL_TIMEOUT_SEC
    burst_window_sec: float = DEFAULT_BURST_WINDOW_SEC
    burst_idle_reset: bool = True
    enable_typing_indicator: bool = True
    emit_status_messages: bool = False
    token_stale_grace_sec: int = DEFAULT_TOKEN_STALE_GRACE_SEC
    expiry_alert_repeat_sec: int = DEFAULT_EXPIRY_ALERT_REPEAT_SEC
    poll_fail_alert_sec: int = DEFAULT_POLL_FAIL_ALERT_SEC
    alert_webhook_url: str | None = None
    alert_webhook_timeout_sec: float = DEFAULT_ALERT_WEBHOOK_TIMEOUT_SEC
    inbox_max_bytes: int = DEFAULT_INBOX_MAX_BYTES
    inbox_account_quota_bytes: int = DEFAULT_INBOX_ACCOUNT_QUOTA_BYTES
    inbox_global_quota_bytes: int = DEFAULT_INBOX_GLOBAL_QUOTA_BYTES
    inbox_retention_sec: int = DEFAULT_INBOX_RETENTION_SEC
    inbox_group: str | None = None
    notify_native_approvals: bool = False
    enable_native_approvals: bool = False
    enable_browser_screenshots: bool = False
    enable_cloud_media_forwarding: bool = False
    web_control_python: str | None = None
    accounts: tuple[WeChatAccountConfig, ...] = ()


def _validate_account_identifier(raw: object, field_name: str) -> str:
    if not isinstance(raw, str):
        raise ValueError(f"{field_name} must be a non-empty string")
    value = raw.strip()
    if not value or value != raw:
        raise ValueError(f"{field_name} must be non-empty without leading or trailing whitespace")
    if (
        len(value) > 128
        or value.startswith(".")
        or ".." in value
        or any(character in value for character in ("/", "\\", "\x00", ":"))
        or any(ord(character) < 32 or ord(character) == 127 for character in value)
    ):
        raise ValueError(f"{field_name} is not path-safe")
    return value


def _required_path(raw: object, field_name: str) -> str:
    value = str(raw or "").strip()
    if not value:
        raise ValueError(f"{field_name} is required")
    path = Path(value).expanduser()
    if not path.is_absolute() and not value.startswith("/"):
        raise ValueError(f"{field_name} must be an absolute path")
    return str(path) if path.is_absolute() else value


def _load_validate_service_url():
    if __package__:
        from .security import validate_service_url
        return validate_service_url
    import _direct  # noqa: F401
    from wechat_bridge.security import validate_service_url
    return validate_service_url


def validate_alert_webhook_url(
    raw: object,
    *,
    allow_fake_ip_dns: bool = False,
    resolver: object = None,
    resolve_dns: bool = True,
) -> str | None:
    """Validate optional alert webhook URL with HTTPS + SSRF checks.

    When ``resolve_dns=False`` (used at config-load / offline healthcheck time),
    performs strict static validation (HTTPS, port 443, no credentials/fragment,
    no localhost/.local/.internal, no literal private/loopback/link-local IPs)
    without live DNS resolution so offline healthchecks and cold boots cannot
    fail on transient DNS outages. Delivery-time calls keep ``resolve_dns=True``
    for full DNS SSRF checks and IP pinning.
    """
    if raw is None or raw == "":
        return None
    if not isinstance(raw, str):
        raise ValueError("alert_webhook_url must be a string or null")
    value = raw.strip()
    if not value:
        return None
    try:
        parsed = urlsplit(value)
    except ValueError as exc:
        raise ValueError("alert_webhook_url is invalid") from exc
    host = (parsed.hostname or "").strip().lower()
    if not host:
        raise ValueError("alert_webhook_url must include a hostname")
    if not resolve_dns and resolver is None:
        if (
            parsed.scheme.lower() != "https"
            or parsed.username is not None
            or parsed.password is not None
            or parsed.fragment
            or parsed.port not in (None, 443)
        ):
            raise ValueError(
                "alert_webhook_url must be HTTPS on port 443 without credentials or fragment"
            )
        bare_host = host.rstrip(".")
        if (
            not bare_host
            or bare_host == "localhost"
            or bare_host.endswith((".localhost", ".local", ".internal", ".arpa"))
        ):
            raise ValueError("alert_webhook_url host is not allowed")
        try:
            literal_ip = ipaddress.ip_address(bare_host)
        except ValueError:
            literal_ip = None
        if literal_ip is not None and not literal_ip.is_global:
            raise ValueError("alert_webhook_url must not target a non-public IP address")
        return value
    validate_service_url = _load_validate_service_url()
    return validate_service_url(
        value,
        allowed_hosts=(host,),
        resolver=resolver,
        allow_query=True,
        allow_fake_ip_dns=allow_fake_ip_dns,
    )


def _bounded_float(raw: object, default: float, minimum: float, maximum: float, name: str) -> float:
    if raw is None:
        return float(default)
    if isinstance(raw, bool):
        raise ValueError(f"{name} must be numeric")
    try:
        value = float(raw)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{name} must be numeric") from exc
    if not minimum <= value <= maximum:
        raise ValueError(f"{name} must be between {minimum} and {maximum}")
    return value


def _validate_api_base(raw: object) -> str:
    value = str(raw or DEFAULT_ILINK_API_BASE).strip().rstrip("/")
    parsed = urlsplit(value)
    if (
        parsed.scheme != "https"
        or not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
        or parsed.query
        or parsed.fragment
        or parsed.port not in (None, 443)
    ):
        raise ValueError("ilink_api_base must be HTTPS without credentials, query, fragment, or non-443 port")
    return value


def _optional_command(raw: object, field_name: str) -> list[str] | None:
    if raw is None:
        return None
    if not isinstance(raw, list) or not raw or any(not isinstance(part, str) or not part for part in raw):
        raise ValueError(f"{field_name} must be a non-empty list of strings")
    return list(raw)


def _bounded_int(raw: object, default: int, minimum: int, maximum: int, name: str) -> int:
    try:
        value = int(raw if raw is not None else default)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{name} must be an integer") from exc
    if not minimum <= value <= maximum:
        raise ValueError(f"{name} must be between {minimum} and {maximum}")
    return value


def _optional_group_name(raw: object) -> str | None:
    if raw is None or raw == "":
        return None
    if not isinstance(raw, str) or not raw.strip() or any(c.isspace() or c in "/:\0" for c in raw):
        raise ValueError("inbox_group must be a valid POSIX group name")
    return raw.strip()


def load_wechat_config(path: str | Path) -> WeChatGatewayConfig:
    raw = json.loads(Path(path).read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise ValueError("WeChat config must be a JSON object")
    items = raw.get("accounts")
    if not isinstance(items, list) or not items:
        raise ValueError("At least one WeChat account is required")

    accounts: list[WeChatAccountConfig] = []
    names: set[str] = set()
    muse_accounts: set[str] = set()
    socket_paths: dict[str, bool] = {}
    systemd_units: dict[str, bool] = {}
    profiles: set[str] = set()
    cookie_files: set[str] = set()
    for index, item in enumerate(items):
        if not isinstance(item, dict):
            raise ValueError(f"accounts[{index}] must be an object")
        name = _validate_account_identifier(item.get("name"), f"accounts[{index}].name")
        muse_account = _validate_account_identifier(
            item.get("muse_account"), f"accounts[{index}].muse_account"
        )
        if name in names:
            raise ValueError(f"accounts[{index}].name must be unique")
        if muse_account in muse_accounts:
            raise ValueError(f"accounts[{index}].muse_account must be unique")
        names.add(name)
        muse_accounts.add(muse_account)

        socket_path = _required_path(item.get("socket_path"), f"accounts[{index}].socket_path")
        norm_socket = str(Path(socket_path))
        allow_shared_socket = bool(item.get("allow_shared_socket", False))
        if norm_socket in socket_paths and not (allow_shared_socket and socket_paths[norm_socket]):
            raise ValueError(f"accounts[{index}].socket_path conflicts with another account")
        socket_paths[norm_socket] = allow_shared_socket

        systemd_unit = str(item.get("systemd_unit") or "").strip()
        if not systemd_unit:
            raise ValueError(f"accounts[{index}].systemd_unit is required")
        allow_shared_unit = bool(item.get("allow_shared_unit", False))
        if systemd_unit in systemd_units and not (allow_shared_unit and systemd_units[systemd_unit]):
            raise ValueError(f"accounts[{index}].systemd_unit conflicts with another account")
        systemd_units[systemd_unit] = allow_shared_unit

        profile = str(item.get("web_wake_profile") or "").strip() or None
        binding = str(item.get("web_wake_vm_sha256") or "").strip()
        cookie = str(item.get("web_wake_cookie_file") or "").strip() or None
        if profile and (not WAKE_PROFILE_RE.fullmatch(profile) or not SHA256_RE.fullmatch(binding)):
            raise ValueError(f"accounts[{index}] has an invalid Web Wake profile binding")
        if profile and cookie:
            raise ValueError(f"accounts[{index}] cannot use both Web Wake profile and cookie file")
        if profile:
            if profile in profiles:
                raise ValueError(f"accounts[{index}].web_wake_profile conflicts with another account")
            profiles.add(profile)
        if cookie:
            cookie = _required_path(cookie, f"accounts[{index}].web_wake_cookie_file")
            if cookie in cookie_files:
                raise ValueError(f"accounts[{index}].web_wake_cookie_file conflicts with another account")
            cookie_files.add(cookie)

        allowed_raw = item.get("allowed_user_ids", [])
        if not isinstance(allowed_raw, list):
            raise ValueError(f"accounts[{index}].allowed_user_ids must be a list")
        allowed = frozenset(str(value).strip() for value in allowed_raw if str(value).strip())
        if any(len(value) > 128 for value in allowed):
            raise ValueError(f"accounts[{index}].allowed_user_ids contains an invalid ID")

        use_side_chat = bool(item.get("use_side_chat", True))
        if not use_side_chat:
            raise ValueError(f"accounts[{index}] must use an isolated side chat")

        item_notify_native = item.get("notify_native_approvals")
        if item_notify_native is not None and not isinstance(item_notify_native, bool):
            raise ValueError(f"accounts[{index}].notify_native_approvals must be a boolean")
        item_enable_native = item.get("enable_native_approvals")
        if item_enable_native is not None and not isinstance(item_enable_native, bool):
            raise ValueError(f"accounts[{index}].enable_native_approvals must be a boolean")
        item_enable_screen = item.get("enable_browser_screenshots")
        if item_enable_screen is not None and not isinstance(item_enable_screen, bool):
            raise ValueError(f"accounts[{index}].enable_browser_screenshots must be a boolean")
        item_enable_cloud_media = item.get("enable_cloud_media_forwarding")
        if item_enable_cloud_media is not None and not isinstance(item_enable_cloud_media, bool):
            raise ValueError(f"accounts[{index}].enable_cloud_media_forwarding must be a boolean")

        accounts.append(
            WeChatAccountConfig(
                name=name,
                muse_account=muse_account,
                socket_path=socket_path,
                systemd_unit=systemd_unit,
                allowed_user_ids=allowed,
                use_side_chat=use_side_chat,
                notify_on_wake=bool(item.get("notify_on_wake", True)),
                idle_timeout_sec=_bounded_int(item.get("idle_timeout_sec"), 600, 30, 86400, "idle_timeout_sec"),
                wake_timeout_sec=_bounded_int(item.get("wake_timeout_sec"), 600, 10, 1800, "wake_timeout_sec"),
                web_wake_cookie_file=cookie,
                web_wake_profile=profile,
                web_wake_vm_sha256=binding,
                web_wake_after_sec=_bounded_int(item.get("web_wake_after_sec"), 15, 0, 300, "web_wake_after_sec"),
                start_cmd=_optional_command(item.get("start_cmd"), f"accounts[{index}].start_cmd"),
                stop_cmd=_optional_command(item.get("stop_cmd"), f"accounts[{index}].stop_cmd"),
                is_active_cmd=_optional_command(item.get("is_active_cmd"), f"accounts[{index}].is_active_cmd"),
                notify_native_approvals=item_notify_native,
                enable_native_approvals=item_enable_native,
                enable_browser_screenshots=item_enable_screen,
                enable_cloud_media_forwarding=item_enable_cloud_media,
            )
        )

    if not all(account.systemd_unit for account in accounts):
        raise ValueError("Every WeChat account requires systemd_unit")

    try:
        burst_window = float(raw.get("burst_window_sec", DEFAULT_BURST_WINDOW_SEC))
    except (TypeError, ValueError) as exc:
        raise ValueError("burst_window_sec must be numeric") from exc
    if not 0 <= burst_window <= 30:
        raise ValueError("burst_window_sec must be between 0 and 30")
    allow_fake_ip_dns = raw.get("allow_fake_ip_dns", False)
    if not isinstance(allow_fake_ip_dns, bool):
        raise ValueError("allow_fake_ip_dns must be a boolean")
    notify_native_approvals = raw.get("notify_native_approvals", False)
    if not isinstance(notify_native_approvals, bool):
        raise ValueError("notify_native_approvals must be a boolean")
    enable_native_approvals = raw.get("enable_native_approvals", False)
    if not isinstance(enable_native_approvals, bool):
        raise ValueError("enable_native_approvals must be a boolean")
    enable_browser_screenshots = raw.get("enable_browser_screenshots", False)
    if not isinstance(enable_browser_screenshots, bool):
        raise ValueError("enable_browser_screenshots must be a boolean")
    enable_cloud_media_forwarding = raw.get("enable_cloud_media_forwarding", False)
    if not isinstance(enable_cloud_media_forwarding, bool):
        raise ValueError("enable_cloud_media_forwarding must be a boolean")
    web_control_python = str(raw.get("web_control_python") or "").strip() or None
    burst_idle_reset = raw.get("burst_idle_reset", True)
    if not isinstance(burst_idle_reset, bool):
        raise ValueError("burst_idle_reset must be a boolean")
    enable_typing_indicator = raw.get("enable_typing_indicator", True)
    if not isinstance(enable_typing_indicator, bool):
        raise ValueError("enable_typing_indicator must be a boolean")
    emit_status_messages = raw.get("emit_status_messages", False)
    if not isinstance(emit_status_messages, bool):
        raise ValueError("emit_status_messages must be a boolean")

    return WeChatGatewayConfig(
        turn_db=_required_path(raw.get("turn_db"), "turn_db"),
        state_file=_required_path(raw.get("state_file"), "state_file"),
        credential_dir=_required_path(raw.get("credential_dir"), "credential_dir"),
        inbox_dir=_required_path(raw.get("inbox_dir"), "inbox_dir"),
        ilink_api_base=_validate_api_base(raw.get("ilink_api_base")),
        allow_fake_ip_dns=allow_fake_ip_dns,
        long_poll_timeout_sec=_bounded_int(
            raw.get("long_poll_timeout_sec"), DEFAULT_LONG_POLL_TIMEOUT_SEC, 1, 60, "long_poll_timeout_sec"
        ),
        burst_window_sec=burst_window,
        burst_idle_reset=burst_idle_reset,
        enable_typing_indicator=enable_typing_indicator,
        emit_status_messages=emit_status_messages,
        token_stale_grace_sec=_bounded_int(
            raw.get("token_stale_grace_sec"),
            DEFAULT_TOKEN_STALE_GRACE_SEC,
            0,
            86400,
            "token_stale_grace_sec",
        ),
        expiry_alert_repeat_sec=_bounded_int(
            raw.get("expiry_alert_repeat_sec"),
            DEFAULT_EXPIRY_ALERT_REPEAT_SEC,
            60,
            86400,
            "expiry_alert_repeat_sec",
        ),
        poll_fail_alert_sec=_bounded_int(
            raw.get("poll_fail_alert_sec"),
            DEFAULT_POLL_FAIL_ALERT_SEC,
            30,
            86400,
            "poll_fail_alert_sec",
        ),
        alert_webhook_url=validate_alert_webhook_url(
            raw.get("alert_webhook_url"),
            allow_fake_ip_dns=allow_fake_ip_dns,
            resolve_dns=False,
        ),
        alert_webhook_timeout_sec=_bounded_float(
            raw.get("alert_webhook_timeout_sec"),
            DEFAULT_ALERT_WEBHOOK_TIMEOUT_SEC,
            1.0,
            60.0,
            "alert_webhook_timeout_sec",
        ),
        inbox_max_bytes=_bounded_int(raw.get("inbox_max_bytes"), DEFAULT_INBOX_MAX_BYTES, 1, 1024 * 1024 * 1024, "inbox_max_bytes"),
        inbox_account_quota_bytes=_bounded_int(
            raw.get("inbox_account_quota_bytes"),
            DEFAULT_INBOX_ACCOUNT_QUOTA_BYTES,
            1,
            100 * 1024 * 1024 * 1024,
            "inbox_account_quota_bytes",
        ),
        inbox_global_quota_bytes=_bounded_int(
            raw.get("inbox_global_quota_bytes"),
            DEFAULT_INBOX_GLOBAL_QUOTA_BYTES,
            1,
            500 * 1024 * 1024 * 1024,
            "inbox_global_quota_bytes",
        ),
        inbox_retention_sec=_bounded_int(raw.get("inbox_retention_sec"), DEFAULT_INBOX_RETENTION_SEC, 60, 30 * 86400, "inbox_retention_sec"),
        inbox_group=_optional_group_name(raw.get("inbox_group")),
        notify_native_approvals=notify_native_approvals,
        enable_native_approvals=enable_native_approvals,
        enable_browser_screenshots=enable_browser_screenshots,
        enable_cloud_media_forwarding=enable_cloud_media_forwarding,
        web_control_python=web_control_python,
        accounts=tuple(accounts),
    )
