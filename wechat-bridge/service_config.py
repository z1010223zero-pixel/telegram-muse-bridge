from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit

DEFAULT_ILINK_API_BASE = "https://ilinkai.weixin.qq.com"
DEFAULT_LONG_POLL_TIMEOUT_SEC = 35
DEFAULT_BURST_WINDOW_SEC = 3
DEFAULT_INBOX_MAX_BYTES = 20 * 1024 * 1024
DEFAULT_INBOX_RETENTION_SEC = 86400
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
    long_poll_timeout_sec: int = DEFAULT_LONG_POLL_TIMEOUT_SEC
    burst_window_sec: float = DEFAULT_BURST_WINDOW_SEC
    inbox_max_bytes: int = DEFAULT_INBOX_MAX_BYTES
    inbox_retention_sec: int = DEFAULT_INBOX_RETENTION_SEC
    accounts: tuple[WeChatAccountConfig, ...] = ()


def _required_path(raw: object, field_name: str) -> str:
    value = str(raw or "").strip()
    if not value:
        raise ValueError(f"{field_name} is required")
    path = Path(value).expanduser()
    if not path.is_absolute() and not value.startswith("/"):
        raise ValueError(f"{field_name} must be an absolute path")
    return str(path) if path.is_absolute() else value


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
    for index, item in enumerate(items):
        if not isinstance(item, dict):
            raise ValueError(f"accounts[{index}] must be an object")
        name = str(item.get("name") or "").strip()
        muse_account = str(item.get("muse_account") or "").strip()
        if not name or name in names:
            raise ValueError(f"accounts[{index}].name must be non-empty and unique")
        if (
            len(name) > 128
            or name in {".", ".."}
            or any(character in name for character in ("/", "\\", "\x00", ":"))
        ):
            raise ValueError(f"accounts[{index}].name is not path-safe")
        if not muse_account or muse_account in muse_accounts:
            raise ValueError(f"accounts[{index}].muse_account must be non-empty and unique")
        names.add(name)
        muse_accounts.add(muse_account)

        profile = str(item.get("web_wake_profile") or "").strip() or None
        binding = str(item.get("web_wake_vm_sha256") or "").strip()
        cookie = str(item.get("web_wake_cookie_file") or "").strip() or None
        if profile and (not WAKE_PROFILE_RE.fullmatch(profile) or not SHA256_RE.fullmatch(binding)):
            raise ValueError(f"accounts[{index}] has an invalid Web Wake profile binding")
        if profile and cookie:
            raise ValueError(f"accounts[{index}] cannot use both Web Wake profile and cookie file")
        if cookie:
            cookie = _required_path(cookie, f"accounts[{index}].web_wake_cookie_file")

        allowed_raw = item.get("allowed_user_ids", [])
        if not isinstance(allowed_raw, list):
            raise ValueError(f"accounts[{index}].allowed_user_ids must be a list")
        allowed = frozenset(str(value).strip() for value in allowed_raw if str(value).strip())
        if any(len(value) > 128 for value in allowed):
            raise ValueError(f"accounts[{index}].allowed_user_ids contains an invalid ID")

        use_side_chat = bool(item.get("use_side_chat", True))
        if not use_side_chat:
            raise ValueError(f"accounts[{index}] must use an isolated side chat")

        accounts.append(
            WeChatAccountConfig(
                name=name,
                muse_account=muse_account,
                socket_path=_required_path(item.get("socket_path"), f"accounts[{index}].socket_path"),
                systemd_unit=str(item.get("systemd_unit") or "").strip(),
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

    return WeChatGatewayConfig(
        turn_db=_required_path(raw.get("turn_db"), "turn_db"),
        state_file=_required_path(raw.get("state_file"), "state_file"),
        credential_dir=_required_path(raw.get("credential_dir"), "credential_dir"),
        inbox_dir=_required_path(raw.get("inbox_dir"), "inbox_dir"),
        ilink_api_base=_validate_api_base(raw.get("ilink_api_base")),
        long_poll_timeout_sec=_bounded_int(
            raw.get("long_poll_timeout_sec"), DEFAULT_LONG_POLL_TIMEOUT_SEC, 1, 60, "long_poll_timeout_sec"
        ),
        burst_window_sec=burst_window,
        inbox_max_bytes=_bounded_int(raw.get("inbox_max_bytes"), DEFAULT_INBOX_MAX_BYTES, 1, 1024 * 1024 * 1024, "inbox_max_bytes"),
        inbox_retention_sec=_bounded_int(raw.get("inbox_retention_sec"), DEFAULT_INBOX_RETENTION_SEC, 60, 30 * 86400, "inbox_retention_sec"),
        accounts=tuple(accounts),
    )
