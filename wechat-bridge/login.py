"""Offline-testable WeChat QR/PIN login command.

Run from the repository root with ``python -m wechat_bridge.login`` after
installing the bridge package (or with the repository test bootstrap's package
layout).  This module never logs credentials, PINs, cookies, or QR image query
strings.
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import binascii
import getpass
import json
import math
import os
import re
import sys
import tempfile
from contextlib import suppress
from pathlib import Path
from typing import Awaitable, Callable, Sequence

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import _direct  # noqa: F401
    __package__ = "wechat_bridge"

from .ilink_client import ILinkClient, ILinkClientConfig, QRLoginSession
from .models import Credentials, ILinkError, QRStatus, QRStatusValue
from .security import CredentialStore, SecurityError, redact_text, safe_url_for_log
from .service_config import WeChatAccountConfig, WeChatGatewayConfig, load_wechat_config

DEFAULT_TIMEOUT_SECONDS = 300.0
DEFAULT_POLL_INTERVAL_SECONDS = 1.0
MAX_PIN_ATTEMPTS = 3

EXIT_FAILURE = 2
EXIT_SECURITY = 4
EXIT_API = 5
EXIT_TIMEOUT = 124
EXIT_ABORTED = 130

PinCallback = Callable[[str], Awaitable[str]]
Output = Callable[[str], None]


class LoginError(Exception):
    """A sanitized, user-facing login failure with a process exit code."""

    def __init__(self, kind: str, message: str, exit_code: int = EXIT_FAILURE) -> None:
        super().__init__(message)
        self.kind = kind
        self.message = message
        self.exit_code = exit_code


def select_account(
    config: WeChatGatewayConfig, name: str
) -> WeChatAccountConfig:
    """Select exactly one account and reject path-like account names."""

    if (
        not isinstance(name, str)
        or not name
        or name != name.strip()
        or len(name) > 128
        or name.startswith(".")
        or ".." in name
        or any(character in name for character in ("/", "\\", "\x00", ":"))
        or any(ord(character) < 32 or ord(character) == 127 for character in name)
    ):
        raise LoginError("account", "账号名称无效。")
    matches = [account for account in config.accounts if account.name == name]
    if len(matches) != 1:
        raise LoginError("account", "配置中未找到唯一的指定微信账号。")
    return matches[0]


def credential_directory(
    credential_dir: str | Path, account: WeChatAccountConfig
) -> Path:
    """Return the isolated credential directory for a validated account."""

    # Re-validate here so callers cannot bypass select_account and traverse out
    # of credential_dir with a manually constructed account.
    if (
        not account.name
        or account.name != account.name.strip()
        or len(account.name) > 128
        or account.name.startswith(".")
        or ".." in account.name
        or any(character in account.name for character in ("/", "\\", "\x00", ":"))
        or any(ord(character) < 32 or ord(character) == 127 for character in account.name)
    ):
        raise LoginError("account", "账号名称无效。")
    return Path(credential_dir) / account.name


def _safe_line(value: str, *, limit: int = 512) -> str:
    """Redact secret assignments and escape terminal control characters."""

    cleaned = redact_text(str(value))
    cleaned = "".join(
        character if character.isprintable() else f"\\x{ord(character):02x}"
        for character in cleaned
    )
    if len(cleaned) > limit:
        cleaned = cleaned[:limit] + "…"
    return cleaned


def _write_qr_output(raw_content: str, target: str | Path) -> Path:
    """Atomically write QR image bytes or QR URL to a 0600 private file."""
    path = Path(target).expanduser()
    if path.is_symlink():
        raise LoginError("security", "二维码输出路径不能是符号链接。", EXIT_SECURITY)
    parent = path.parent
    parent.mkdir(parents=True, exist_ok=True)
    if parent.is_symlink():
        raise LoginError("security", "二维码输出目录不能是符号链接。", EXIT_SECURITY)
    payload: bytes
    if raw_content.startswith("data:image/") and "," in raw_content:
        _, b64_part = raw_content.split(",", 1)
        try:
            payload = base64.b64decode(b64_part.encode("ascii"), validate=True)
        except (ValueError, UnicodeError, binascii.Error) as exc:
            raise LoginError("protocol", "服务端返回了无效的二维码图片数据。", EXIT_API) from exc
    else:
        payload = (raw_content.strip() + "\n").encode("utf-8")
    fd, tmp = tempfile.mkstemp(prefix=".wechat-qr-", dir=parent)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "wb") as handle:
            fd = -1
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        if path.is_symlink():
            raise LoginError("security", "二维码输出路径不能是符号链接。", EXIT_SECURITY)
        os.replace(tmp, path)
    finally:
        if fd >= 0:
            os.close(fd)
        with suppress(FileNotFoundError):
            os.unlink(tmp)
    return path


def _render_terminal_qr(content: str) -> str | None:
    """Best-effort terminal Unicode QR rendering when `qrcode` is installed."""
    if not content or content.startswith("data:image/"):
        return None
    try:
        import qrcode  # type: ignore[import-not-found]
    except ImportError:
        return None
    qr_obj = qrcode.QRCode(border=2)
    qr_obj.add_data(content)
    qr_obj.make(fit=True)
    matrix = qr_obj.get_matrix()
    lines: list[str] = []
    for row_idx in range(0, len(matrix), 2):
        top = matrix[row_idx]
        bottom = matrix[row_idx + 1] if row_idx + 1 < len(matrix) else [False] * len(top)
        chars = []
        for t_cell, b_cell in zip(top, bottom):
            if t_cell and b_cell:
                chars.append("█")
            elif t_cell:
                chars.append("▀")
            elif b_cell:
                chars.append("▄")
            else:
                chars.append(" ")
        lines.append("".join(chars))
    return "\n".join(lines)


def _display_qr(
    qr: object,
    output: Output,
    *,
    show_qr_url: bool = False,
    qr_output_path: str | Path | None = None,
    render_ascii_qr: bool = False,
) -> None:
    raw_content = str(getattr(qr, "qrcode_img_content", "") or "")
    image_url = safe_url_for_log(raw_content)
    identifier = _safe_line(getattr(qr, "qrcode", ""), limit=256)
    output("请使用微信扫描以下二维码图片链接：")
    if show_qr_url and raw_content.startswith(("http://", "https://")):
        # Explicitly opted-in interactive display; keep printable-only escaping.
        cleaned = "".join(
            ch if ch.isprintable() else f"\\x{ord(ch):02x}" for ch in raw_content.strip()
        )
        output(cleaned)
    else:
        output(_safe_line(image_url))
    if qr_output_path is not None:
        saved = _write_qr_output(raw_content, qr_output_path)
        output(f"二维码已写入私密文件（0600）：{_safe_line(str(saved))}")
    if render_ascii_qr:
        rendered = _render_terminal_qr(raw_content)
        if rendered:
            output(rendered)
    output(f"二维码标识：{identifier}")
    output("等待扫码……")


async def _run_step(
    operation: Awaitable[object],
    *,
    deadline: float,
    abort_signal: asyncio.Event | None,
) -> object:
    """Await one operation within the shared deadline and abort signal."""

    loop = asyncio.get_running_loop()
    task = asyncio.ensure_future(operation)
    abort_waiter = (
        asyncio.create_task(abort_signal.wait()) if abort_signal is not None else None
    )
    waiters = {task}
    if abort_waiter is not None:
        waiters.add(abort_waiter)
    try:
        done, _ = await asyncio.wait(
            waiters,
            timeout=max(0.0, deadline - loop.time()),
            return_when=asyncio.FIRST_COMPLETED,
        )
        if abort_waiter is not None and abort_waiter in done:
            raise LoginError("aborted", "登录已取消。", EXIT_ABORTED)
        if abort_signal is not None and abort_signal.is_set():
            raise LoginError("aborted", "登录已取消。", EXIT_ABORTED)
        if task in done:
            return task.result()
        raise LoginError("timeout", "登录超时，请重新发起扫码。", EXIT_TIMEOUT)
    finally:
        for waiter in waiters:
            if not waiter.done():
                waiter.cancel()
        await asyncio.gather(*waiters, return_exceptions=True)


async def _sleep_between_polls(
    seconds: float, *, deadline: float, abort_signal: asyncio.Event | None
) -> None:
    remaining = max(0.0, deadline - asyncio.get_running_loop().time())
    await _run_step(
        asyncio.sleep(min(seconds, remaining)),
        deadline=deadline,
        abort_signal=abort_signal,
    )


async def _terminal_pin_prompt(prompt: str) -> str:
    if not sys.stdin.isatty():
        raise LoginError(
            "pin_input",
            "PIN 输入需要交互式终端；请勿通过管道或重定向提交 PIN。",
            EXIT_SECURITY,
        )
    try:
        return getpass.getpass(prompt)
    except (EOFError, KeyboardInterrupt) as exc:
        raise LoginError("aborted", "登录已取消。", EXIT_ABORTED) from exc


def _sanitize_error(exc: Exception) -> LoginError:
    if isinstance(exc, LoginError):
        return exc
    if isinstance(exc, SecurityError):
        return LoginError("security", "安全校验失败，登录已终止。", EXIT_SECURITY)
    if isinstance(exc, ILinkError):
        if exc.kind == "security":
            return LoginError("security", "安全校验失败，登录已终止。", EXIT_SECURITY)
        if exc.kind == "timeout":
            return LoginError("timeout", "iLink 请求超时，请重试。", EXIT_TIMEOUT)
        if exc.kind == "protocol":
            return LoginError("protocol", "服务端返回了无效的登录响应。", EXIT_API)
        return LoginError("api", "iLink 接口请求失败，请稍后重试。", EXIT_API)
    if isinstance(exc, TimeoutError):
        return LoginError("timeout", "登录超时，请重新发起扫码。", EXIT_TIMEOUT)
    if isinstance(exc, (OSError, ValueError, json.JSONDecodeError)):
        return LoginError("local", "本地配置或凭据无效，请检查后重试。")
    return LoginError("unexpected", "登录失败，请稍后重试。", EXIT_FAILURE)


async def run_login(
    config_path: str | Path,
    account_name: str,
    *,
    timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
    abort_signal: asyncio.Event | None = None,
    output: Output = print,
    pin_callback: PinCallback | None = None,
    client_factory: Callable[..., ILinkClient] = ILinkClient,
    session_factory: Callable[..., QRLoginSession] = QRLoginSession,
    poll_interval_seconds: float = DEFAULT_POLL_INTERVAL_SECONDS,
    show_qr_url: bool = False,
    qr_output_path: str | Path | None = None,
    render_ascii_qr: bool = False,
    max_qr_refreshes: int = 0,
) -> Credentials:
    """Perform QR/PIN login and return the account's saved credentials.

    ``client_factory`` and ``session_factory`` are injection points for offline
    tests.  All network operations share one monotonic deadline; a redirect
    keeps the same QRLoginSession so its validated base URL is retained.
    """

    if (
        isinstance(timeout_seconds, bool)
        or not isinstance(timeout_seconds, (int, float))
        or not math.isfinite(timeout_seconds)
        or timeout_seconds <= 0
    ):
        raise LoginError("timeout", "登录超时必须为正数。")
    if (
        isinstance(poll_interval_seconds, bool)
        or not isinstance(poll_interval_seconds, (int, float))
        or not math.isfinite(poll_interval_seconds)
        or poll_interval_seconds < 0
    ):
        raise LoginError("poll_interval", "轮询间隔必须为非负数。")

    if isinstance(max_qr_refreshes, bool) or not isinstance(max_qr_refreshes, int) or max_qr_refreshes < 0:
        raise LoginError("max_qr_refreshes", "二维码最大刷新次数必须为非负整数。")

    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout_seconds
    if abort_signal is not None and abort_signal.is_set():
        raise LoginError("aborted", "登录已取消。", EXIT_ABORTED)

    try:
        config = load_wechat_config(config_path)
        account = select_account(config, account_name)
        store = CredentialStore(credential_directory(config.credential_dir, account))
        existing = store.load()
        local_tokens = [existing.token] if existing is not None else []
        client = client_factory(
            config=ILinkClientConfig(
                base_url=config.ilink_api_base,
                allow_fake_ip_dns=config.allow_fake_ip_dns,
            ),
            credential_store=store,
        )
        session = None
        try:
            session = session_factory(client, session_key=account.name)
            output(f"正在为账号 {_safe_line(account.name, limit=128)} 发起微信登录……")
            qr = await _run_step(
                session.start(local_token_list=local_tokens),
                deadline=deadline,
                abort_signal=abort_signal,
            )
            _display_qr(
                qr,
                output,
                show_qr_url=show_qr_url,
                qr_output_path=qr_output_path,
                render_ascii_qr=render_ascii_qr,
            )
            last_status: QRStatusValue | None = None
            pin_attempts = 0
            qr_refreshes = 0
            verify_code: str | None = None
            while True:
                if loop.time() >= deadline:
                    raise LoginError(
                        "timeout", "登录超时，请重新发起扫码。", EXIT_TIMEOUT
                    )
                result: QRStatus = await _run_step(
                    session.poll(verify_code, abort_signal=abort_signal),
                    deadline=deadline,
                    abort_signal=abort_signal,
                )
                verify_code = None
                status = result.status
                if status == QRStatusValue.CONFIRMED:
                    credentials = result.credentials
                    if credentials is None:
                        raise LoginError(
                            "protocol",
                            "服务端确认了登录，但未返回完整凭据。",
                            EXIT_API,
                        )
                    # QRLoginSession also saves; repeating this idempotent save
                    # keeps the CLI contract intact for alternate sessions.
                    store.save(credentials)
                    output("登录成功，凭据已保存到该账号的独立目录。")
                    return credentials
                if status == QRStatusValue.BINDED_REDIRECT:
                    if result.already_bound and existing is not None:
                        output("该微信账号已绑定，继续使用本地已有凭据。")
                        return existing
                    raise LoginError(
                        "already_bound",
                        "服务端显示账号已绑定，但本地没有可用凭据；请使用原登录环境恢复凭据。",
                    )
                if status == QRStatusValue.EXPIRED:
                    if qr_refreshes < max_qr_refreshes and loop.time() < deadline:
                        qr_refreshes += 1
                        output(f"二维码已过期，正在自动刷新（第 {qr_refreshes}/{max_qr_refreshes} 次）……")
                        qr = await _run_step(
                            session.start(local_token_list=local_tokens),
                            deadline=deadline,
                            abort_signal=abort_signal,
                        )
                        _display_qr(
                            qr,
                            output,
                            show_qr_url=show_qr_url,
                            qr_output_path=qr_output_path,
                            render_ascii_qr=render_ascii_qr,
                        )
                        last_status = None
                        continue
                    raise LoginError("expired", "二维码已过期，请重新发起登录。")
                if status == QRStatusValue.VERIFY_CODE_BLOCKED:
                    raise LoginError(
                        "verify_code_blocked", "PIN 验证已被阻止，请稍后重新登录。"
                    )
                if status == QRStatusValue.NEED_VERIFYCODE:
                    pin_attempts += 1
                    if pin_attempts > MAX_PIN_ATTEMPTS:
                        raise LoginError(
                            "verify_code_blocked",
                            "PIN 验证尝试次数过多，请重新发起登录。",
                        )
                    callback = pin_callback or _terminal_pin_prompt
                    pin = await _run_step(
                        callback("请输入微信登录 PIN（1-12 位数字，不会回显）："),
                        deadline=deadline,
                        abort_signal=abort_signal,
                    )
                    if not isinstance(pin, str) or not re.fullmatch(r"[0-9]{1,12}", pin):
                        raise LoginError("pin", "PIN 必须为 1-12 位数字。")
                    verify_code = pin
                messages = {
                    QRStatusValue.WAIT: "等待扫码……",
                    QRStatusValue.SCANED: "已扫码，请在微信中确认登录。",
                    QRStatusValue.SCANED_BUT_REDIRECT: "已扫码，正在跟随安全跳转……",
                    QRStatusValue.NEED_VERIFYCODE: "需要 PIN 验证。",
                }
                message = messages.get(status)
                if message is not None and status != last_status:
                    output(message)
                last_status = status
                if status == QRStatusValue.NEED_VERIFYCODE:
                    continue
                await _sleep_between_polls(
                    poll_interval_seconds,
                    deadline=deadline,
                    abort_signal=abort_signal,
                )
        finally:
            close = getattr(client, "aclose", None)
            if close is not None:
                with suppress(Exception):
                    await close()
    except LoginError:
        raise
    except asyncio.CancelledError as exc:
        if abort_signal is not None and abort_signal.is_set():
            raise LoginError("aborted", "登录已取消。", EXIT_ABORTED) from exc
        raise
    except Exception as exc:
        raise _sanitize_error(exc) from None


def _positive_timeout(value: str) -> float:
    try:
        parsed = float(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("超时必须为数字") from exc
    if not math.isfinite(parsed) or parsed <= 0:
        raise argparse.ArgumentTypeError("超时必须为正数")
    return parsed


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="微信 iLink 二维码 / PIN 登录")
    parser.add_argument("--config", required=True, help="微信网关 JSON 配置路径")
    parser.add_argument("--account", required=True, help="配置中的账号名称")
    parser.add_argument(
        "--timeout-seconds",
        type=_positive_timeout,
        default=DEFAULT_TIMEOUT_SECONDS,
        help="整个登录流程的超时秒数（默认：%(default)s）",
    )
    parser.add_argument(
        "--show-qr-url",
        action="store_true",
        help="打印完整可扫码二维码 URL（仅建议在交互式本地终端开启）",
    )
    parser.add_argument(
        "--qr-out",
        default=None,
        help="将二维码图片或完整链接写入指定 0600 私密文件",
    )
    parser.add_argument(
        "--qr-ascii",
        action="store_true",
        help="在终端直接渲染 Unicode 二维码（需已安装 qrcode 包）",
    )
    parser.add_argument(
        "--max-qr-refreshes",
        type=int,
        default=0,
        help="二维码过期时自动刷新次数（保持原超时截止时间，默认：0）",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    extra_kwargs: dict[str, object] = {}
    if args.show_qr_url:
        extra_kwargs["show_qr_url"] = True
    if args.qr_out is not None:
        extra_kwargs["qr_output_path"] = args.qr_out
    if args.qr_ascii:
        extra_kwargs["render_ascii_qr"] = True
    if args.max_qr_refreshes:
        extra_kwargs["max_qr_refreshes"] = args.max_qr_refreshes
    try:
        asyncio.run(
            run_login(
                args.config,
                args.account,
                timeout_seconds=args.timeout_seconds,
                **extra_kwargs,
            )
        )
    except LoginError as exc:
        print(f"错误：{exc.message}", file=sys.stderr)
        return exc.exit_code
    except KeyboardInterrupt:
        print("登录已取消。", file=sys.stderr)
        return EXIT_ABORTED
    except (OSError, ValueError, json.JSONDecodeError):
        print("错误：配置加载失败，请检查配置路径和内容。", file=sys.stderr)
        return EXIT_FAILURE
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
