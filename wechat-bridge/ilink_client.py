"""Async iLink Bot API client (official protocol baseline 2.4.10)."""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import secrets
from contextlib import suppress
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable, Iterable, Mapping, TypeVar
from urllib.parse import urlsplit, urlunsplit

import httpx

from .models import (
    Credentials,
    GetUpdatesResult,
    ILinkError,
    ILinkMessage,
    QRCode,
    QRStatus,
    QRStatusValue,
    SendResult,
    SendStatus,
)
from .security import (
    DEFAULT_ALLOWED_HOSTS,
    DEFAULT_QR_IMAGE_ALLOWED_HOSTS,
    CredentialStore,
    Resolver,
    SecurityError,
    resolve_public_addresses,
    validate_redirect_host,
    validate_service_url,
)

LOG = logging.getLogger(__name__)
DEFAULT_BASE_URL = "https://ilinkai.weixin.qq.com"
PROTOCOL_VERSION = "2.4.10"
ILINK_APP_ID = "bot"
ILINK_APP_CLIENT_VERSION = (2 << 16) | (4 << 8) | 10
DEFAULT_LONG_POLL_TIMEOUT_MS = 35_000
MIN_LONG_POLL_TIMEOUT_MS = 1_000
DEFAULT_MAX_RESPONSE_BYTES = 1024 * 1024
T = TypeVar("T")


def _wire_int(value: Any) -> int | None:
    if value is None or value == "":
        return None
    if isinstance(value, bool):
        raise ValueError("boolean is not an integer")
    return int(value)


def _lossless_json(payload: bytes) -> Any:
    # Keep every JSON integer as text so uint64 IDs never pass through float.
    return json.loads(payload.decode("utf-8"), parse_int=str)


_PROTO3_SEND_OK_KEYS = frozenset({"message_id", "errmsg"})


def _normalize_positive_message_id(raw: Any) -> str | None:
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, (str, int)):
        text = str(raw).strip()
        if text and text.isascii() and text.isdigit() and int(text) > 0:
            return text
    return None


def parse_sendmessage_response(value: Mapping[str, Any], client_id: str) -> SendResult:
    """Interpret an HTTP 200 JSON object from ``POST /ilink/bot/sendmessage``."""
    try:
        ret = _wire_int(value.get("ret"))
        errcode = _wire_int(value.get("errcode"))
    except (TypeError, ValueError):
        return SendResult(
            SendStatus.UNCERTAIN,
            client_id,
            reason="server omitted delivery status",
        )
    if ret is None and errcode is None:
        # Proto3 JSON serialization omits default zero fields (ret=0, errcode=0,
        # errmsg=""), so live Tencent iLink HTTP 200 confirmations arrive as `{}`
        # or `{"message_id": <uint64>}` (parsed losslessly as a decimal string).
        if value == {}:
            return SendResult(
                SendStatus.DELIVERED,
                client_id,
                ret=0,
                errcode=0,
            )
        errmsg = value.get("errmsg")
        errmsg_empty = errmsg is None or errmsg == ""
        unknown_keys = set(value.keys()) - _PROTO3_SEND_OK_KEYS
        message_id = _normalize_positive_message_id(value.get("message_id"))
        if not unknown_keys and errmsg_empty and message_id is not None:
            return SendResult(
                SendStatus.DELIVERED,
                client_id,
                message_id=message_id,
                ret=0,
                errcode=0,
            )
        LOG.warning(
            "iLink sendmessage omitted delivery status; response_keys=%s",
            sorted(str(key) for key in value.keys())[:16],
        )
        return SendResult(
            SendStatus.UNCERTAIN,
            client_id,
            reason="server omitted delivery status",
        )
    if (ret is not None and ret != 0) or (errcode is not None and errcode != 0):
        code = errcode if errcode not in (None, 0) else ret
        status = (
            SendStatus.PENDING_REFRESH
            if code == -2
            else SendStatus.SESSION_EXPIRED
            if code == -14
            else SendStatus.REJECTED
        )
        return SendResult(status, client_id, ret=ret, errcode=errcode)
    message_id = value.get("message_id")
    if message_id is not None and not isinstance(message_id, str):
        message_id = str(message_id)
    return SendResult(
        SendStatus.DELIVERED,
        client_id,
        message_id=message_id,
        ret=ret,
        errcode=errcode,
    )


@dataclass(frozen=True, slots=True)
class ILinkClientConfig:
    base_url: str = DEFAULT_BASE_URL
    app_id: str = ILINK_APP_ID
    channel_version: str = PROTOCOL_VERSION
    client_version: int = ILINK_APP_CLIENT_VERSION
    bot_agent: str = "telegram-muse-bridge/1.0"
    request_timeout_seconds: float = 15.0
    long_poll_timeout_ms: int = DEFAULT_LONG_POLL_TIMEOUT_MS
    max_connections: int = 10
    max_response_bytes: int = DEFAULT_MAX_RESPONSE_BYTES
    allowed_hosts: frozenset[str] = DEFAULT_ALLOWED_HOSTS
    resolver: Resolver | None = field(default=None, repr=False)
    allow_fake_ip_dns: bool = False

    def __post_init__(self) -> None:
        if self.request_timeout_seconds <= 0:
            raise ValueError("request timeout must be positive")
        if self.max_connections < 1 or self.max_response_bytes < 1:
            raise ValueError("invalid resource limit")
        if self.long_poll_timeout_ms < MIN_LONG_POLL_TIMEOUT_MS:
            raise ValueError("long-poll timeout is too small")


class ILinkClient:
    def __init__(
        self,
        config: ILinkClientConfig | None = None,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
        credential_store: CredentialStore | None = None,
        redacting_secrets: tuple[str, ...] = (),
    ) -> None:
        self.config = config or ILinkClientConfig()
        self.credential_store = credential_store
        self._redacting_secrets = redacting_secrets
        self._next_long_poll_timeout_ms = self.config.long_poll_timeout_ms
        self._owns_client = True
        self._pin_dns = transport is None
        self._client = httpx.AsyncClient(
            transport=transport,
            verify=True,
            follow_redirects=False,
            trust_env=False,
            timeout=httpx.Timeout(self.config.request_timeout_seconds),
            limits=httpx.Limits(
                max_connections=self.config.max_connections,
                max_keepalive_connections=self.config.max_connections,
            ),
            headers={"User-Agent": "telegram-muse-bridge-ilink/1.0"},
        )

    @classmethod
    def with_client(
        cls,
        client: httpx.AsyncClient,
        config: ILinkClientConfig | None = None,
        **kwargs: Any,
    ) -> "ILinkClient":
        instance = cls.__new__(cls)
        instance.config = config or ILinkClientConfig()
        instance.credential_store = kwargs.get("credential_store")
        instance._redacting_secrets = kwargs.get("redacting_secrets", ())
        instance._next_long_poll_timeout_ms = instance.config.long_poll_timeout_ms
        instance._client = client
        instance._owns_client = False
        instance._pin_dns = False
        return instance

    async def __aenter__(self) -> "ILinkClient":
        return self

    async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        if self._owns_client:
            await self._client.aclose()

    def _validate_url(
        self,
        url: str,
        *,
        allow_query: bool = False,
        allowed_hosts: Iterable[str] | None = None,
    ) -> str:
        try:
            return validate_service_url(
                url,
                allowed_hosts=self.config.allowed_hosts if allowed_hosts is None else allowed_hosts,
                resolver=self.config.resolver,
                allow_query=allow_query,
                allow_fake_ip_dns=self.config.allow_fake_ip_dns,
            )
        except SecurityError:
            raise ILinkError("security", "unsafe iLink service URL") from None

    def _pinned_target(
        self, url: str, headers: Mapping[str, str],
    ) -> tuple[str, dict[str, str], dict[str, Any]]:
        if not self._pin_dns:
            return url, dict(headers), {}
        parsed = urlsplit(url)
        host = parsed.hostname
        if host is None:
            raise ILinkError("security", "unsafe iLink service URL")
        try:
            address = resolve_public_addresses(
                host,
                parsed.port or 443,
                resolver=self.config.resolver,
                allow_fake_ip_dns=self.config.allow_fake_ip_dns,
            )[0]
        except SecurityError:
            raise ILinkError("security", "unsafe iLink DNS answer") from None
        pinned_host = f"[{address}]" if ":" in address else address
        pinned_url = urlunsplit(
            (parsed.scheme, pinned_host, parsed.path, parsed.query, "")
        )
        pinned_headers = dict(headers)
        pinned_headers["Host"] = host
        return pinned_url, pinned_headers, {"sni_hostname": host}

    def _validated_pinned_target(
        self, base_url: str, endpoint: str, headers: Mapping[str, str],
    ) -> tuple[str, dict[str, str], dict[str, Any]]:
        # Validate base_url and capture its exact DNS answer in a single lookup
        # so the subsequent connection cannot rebind to a private address.
        captured: list[list[tuple[Any, ...]]] = []

        def capturing_resolver(host: str, port: int) -> list[tuple[Any, ...]]:
            if self.config.resolver is not None:
                answers = list(self.config.resolver(host, port))
            else:
                import socket
                answers = list(socket.getaddrinfo(host, port, type=socket.SOCK_STREAM))
            captured.append(answers)
            return answers

        try:
            validate_service_url(
                base_url,
                allowed_hosts=self.config.allowed_hosts,
                resolver=capturing_resolver,
                allow_query=False,
                allow_fake_ip_dns=self.config.allow_fake_ip_dns,
            )
        except SecurityError:
            raise ILinkError("security", "unsafe iLink service URL") from None

        url = f"{base_url.rstrip('/')}/{endpoint}"
        if not self._pin_dns:
            return url, dict(headers), {}
        parsed = urlsplit(url)
        host = parsed.hostname
        if host is None or not captured or not captured[0]:
            raise ILinkError("security", "unsafe iLink DNS answer")
        address = str(captured[0][0][4][0]).split("%", 1)[0]
        pinned_host = f"[{address}]" if ":" in address else address
        pinned_url = urlunsplit(
            (parsed.scheme, pinned_host, parsed.path, parsed.query, "")
        )
        pinned_headers = dict(headers)
        pinned_headers["Host"] = host
        return pinned_url, pinned_headers, {"sni_hostname": host}

    def _headers(self, credentials: Credentials | None) -> dict[str, str]:
        uin = base64.b64encode(str(secrets.randbelow(2**32)).encode("ascii")).decode("ascii")
        headers = {
            "Accept": "application/json",
            "Content-Type": "application/json",
            "AuthorizationType": "ilink_bot_token",
            "iLink-App-Id": self.config.app_id,
            "iLink-App-ClientVersion": str(self.config.client_version),
            "X-WECHAT-UIN": uin,
        }
        if credentials is not None:
            headers["Authorization"] = f"Bearer {credentials.token}"
        return headers

    async def _perform(
        self,
        *,
        method: str,
        url: str,
        headers: Mapping[str, str],
        params: Mapping[str, str] | None,
        json_body: Mapping[str, Any] | None,
        extensions: Mapping[str, Any] | None = None,
    ) -> bytes:
        async with self._client.stream(
            method,
            url,
            headers=headers,
            params=params,
            json=json_body,
            extensions=extensions,
            follow_redirects=False,
        ) as response:
            if 300 <= response.status_code < 400:
                raise ILinkError(
                    "http",
                    f"iLink HTTP {response.status_code} redirect rejected",
                    status_code=response.status_code,
                    retryable=False,
                )
            declared = response.headers.get("content-length")
            if declared is not None:
                try:
                    if int(declared) > self.config.max_response_bytes:
                        raise ILinkError("response_too_large", "response exceeds size limit")
                except ValueError as exc:
                    raise ILinkError("protocol", "invalid content-length") from exc
            chunks: list[bytes] = []
            total = 0
            async for chunk in response.aiter_bytes():
                total += len(chunk)
                if total > self.config.max_response_bytes:
                    raise ILinkError("response_too_large", "response exceeds size limit")
                chunks.append(chunk)
            if not 200 <= response.status_code < 300:
                # Never include a response body: it can contain credentials.
                raise ILinkError(
                    "http",
                    f"iLink HTTP {response.status_code}",
                    status_code=response.status_code,
                    retryable=response.status_code >= 500 or response.status_code == 408,
                )
            return b"".join(chunks)

    async def _with_abort(
        self,
        awaitable: Awaitable[T],
        *,
        timeout: float,
        abort_signal: asyncio.Event | None,
    ) -> T:
        operation = asyncio.ensure_future(awaitable)
        abort_waiter = (
            asyncio.create_task(abort_signal.wait()) if abort_signal is not None else None
        )
        wait_set = {operation}
        if abort_waiter is not None:
            wait_set.add(abort_waiter)
        try:
            done, _ = await asyncio.wait(
                wait_set,
                timeout=timeout,
                return_when=asyncio.FIRST_COMPLETED,
            )
            if abort_waiter is not None and abort_waiter in done:
                raise asyncio.CancelledError
            if operation not in done:
                raise ILinkError("timeout", "iLink request timed out", retryable=True)
            return operation.result()
        finally:
            for task in wait_set:
                if not task.done():
                    task.cancel()
            for task in wait_set:
                with suppress(asyncio.CancelledError, Exception):
                    await task

    async def _sleep(self, seconds: float, abort_signal: asyncio.Event | None) -> None:
        if abort_signal is None:
            await asyncio.sleep(seconds)
            return
        waiter = asyncio.create_task(abort_signal.wait())
        try:
            done, _ = await asyncio.wait({waiter}, timeout=seconds)
            if waiter in done:
                raise asyncio.CancelledError
        finally:
            waiter.cancel()
            with suppress(asyncio.CancelledError):
                await waiter

    async def _request(
        self,
        method: str,
        *,
        base_url: str,
        endpoint: str,
        credentials: Credentials | None = None,
        params: Mapping[str, str] | None = None,
        json_body: Mapping[str, Any] | None = None,
        timeout: float | None = None,
        abort_signal: asyncio.Event | None = None,
    ) -> dict[str, Any]:
        if abort_signal is not None and abort_signal.is_set():
            raise asyncio.CancelledError
        if endpoint.startswith("/") or ".." in endpoint.split("/"):
            raise ILinkError("protocol", "invalid API endpoint")
        pinned_url, headers, extensions = self._validated_pinned_target(
            base_url, endpoint, self._headers(credentials)
        )
        try:
            payload = await self._with_abort(
                self._perform(
                    method=method,
                    url=pinned_url,
                    headers=headers,
                    params=params,
                    json_body=json_body,
                    extensions=extensions,
                ),
                timeout=timeout or self.config.request_timeout_seconds,
                abort_signal=abort_signal,
            )
        except ILinkError:
            raise
        except httpx.TimeoutException:
            raise ILinkError("timeout", "iLink request timed out", retryable=True) from None
        except httpx.RequestError:
            raise ILinkError("transport", "iLink transport request failed", retryable=True) from None
        except (UnicodeError, json.JSONDecodeError, ValueError) as exc:
            raise ILinkError("protocol", "invalid iLink JSON response", retryable=True) from exc
        if not payload.strip():
            raise ILinkError("protocol", "empty iLink response", retryable=True)
        try:
            value = _lossless_json(payload)
        except (UnicodeError, json.JSONDecodeError) as exc:
            raise ILinkError("protocol", "invalid iLink JSON response", retryable=True) from exc
        if not isinstance(value, dict):
            raise ILinkError("protocol", "iLink response must be an object", retryable=True)
        try:
            ret = _wire_int(value.get("ret"))
            errcode = _wire_int(value.get("errcode"))
        except (TypeError, ValueError) as exc:
            raise ILinkError("protocol", "invalid iLink error code") from exc
        if (ret is not None and ret != 0) or (errcode is not None and errcode != 0):
            code = errcode if errcode not in (None, 0) else ret
            kind = "session_expired" if code == -14 else "api_error"
            raise ILinkError(
                kind,
                f"iLink API error ({code})",
                ret=ret,
                errcode=errcode,
                retryable=kind != "session_expired" and code is None,
            )
        return value

    def _base_info(self) -> dict[str, str]:
        return {
            "channel_version": self.config.channel_version,
            "bot_agent": self.config.bot_agent,
        }

    def _credentials(self) -> Credentials:
        if self.credential_store is None:
            raise ILinkError("credentials", "no credential store configured")
        credentials = self.credential_store.load()
        if credentials is None:
            raise ILinkError("credentials", "credentials are not configured")
        return credentials

    async def get_updates(
        self,
        get_updates_buf: str = "",
        *,
        abort_signal: asyncio.Event | None = None,
        retries: int = 3,
        backoff_seconds: float = 0.5,
    ) -> GetUpdatesResult:
        """Long-poll once with bounded retries; never persist the next cursor."""

        if not isinstance(get_updates_buf, str):
            raise ValueError("get_updates_buf must be a string")
        if retries < 0:
            raise ValueError("retries must be non-negative")
        credentials = self._credentials()
        for attempt in range(retries + 1):
            timeout_ms = self._next_long_poll_timeout_ms
            try:
                value = await self._request(
                    "POST",
                    base_url=credentials.baseurl,
                    endpoint="ilink/bot/getupdates",
                    credentials=credentials,
                    json_body={
                        "get_updates_buf": get_updates_buf,
                        "base_info": self._base_info(),
                    },
                    timeout=timeout_ms / 1000.0,
                    abort_signal=abort_signal,
                )
            except ILinkError as exc:
                if exc.kind == "session_expired":
                    raise
                if exc.kind == "timeout":
                    return GetUpdatesResult((), get_updates_buf, timeout_ms, timed_out=True)
                if not exc.retryable or attempt >= retries:
                    raise
                LOG.warning("getUpdates transient error; retrying")
                await self._sleep(backoff_seconds * (2**attempt), abort_signal)
                continue
            try:
                raw_msgs = value.get("msgs") or []
                if not isinstance(raw_msgs, list):
                    raise ValueError("msgs must be an array")
                msgs = tuple(
                    ILinkMessage.from_dict(item)
                    for item in raw_msgs
                    if isinstance(item, Mapping)
                )
                if len(msgs) != len(raw_msgs):
                    raise ValueError("invalid message entry")
                next_buf = value.get("get_updates_buf", get_updates_buf)
                if not isinstance(next_buf, str):
                    raise ValueError("invalid get_updates_buf")
                suggested = _wire_int(value.get("longpolling_timeout_ms"))
            except (TypeError, ValueError) as exc:
                raise ILinkError("protocol", "invalid getUpdates payload") from exc
            if suggested is not None:
                self._next_long_poll_timeout_ms = max(
                    MIN_LONG_POLL_TIMEOUT_MS,
                    min(DEFAULT_LONG_POLL_TIMEOUT_MS, suggested),
                )
            return GetUpdatesResult(msgs, next_buf, self._next_long_poll_timeout_ms)
        raise AssertionError("unreachable")

    async def get_typing_ticket(
        self,
        user_id: str,
        context_token: str | None = None,
        *,
        abort_signal: asyncio.Event | None = None,
    ) -> str | None:
        credentials = self._credentials()
        value = await self._request(
            "POST",
            base_url=credentials.baseurl,
            endpoint="ilink/bot/getconfig",
            credentials=credentials,
            json_body={
                "ilink_user_id": user_id,
                "context_token": context_token,
                "base_info": self._base_info(),
            },
            abort_signal=abort_signal,
        )
        ticket = value.get("typing_ticket")
        return ticket if isinstance(ticket, str) and ticket else None

    async def start_typing(
        self,
        user_id: str,
        typing_ticket: str,
        *,
        abort_signal: asyncio.Event | None = None,
    ) -> bool:
        return await self._typing(user_id, typing_ticket, 1, abort_signal)

    async def stop_typing(
        self,
        user_id: str,
        typing_ticket: str,
        *,
        abort_signal: asyncio.Event | None = None,
    ) -> bool:
        return await self._typing(user_id, typing_ticket, 2, abort_signal)

    async def _typing(
        self,
        user_id: str,
        typing_ticket: str,
        status: int,
        abort_signal: asyncio.Event | None,
    ) -> bool:
        try:
            credentials = self._credentials()
            await self._request(
                "POST",
                base_url=credentials.baseurl,
                endpoint="ilink/bot/sendtyping",
                credentials=credentials,
                json_body={
                    "ilink_user_id": user_id,
                    "typing_ticket": typing_ticket,
                    "status": status,
                    "base_info": self._base_info(),
                },
                abort_signal=abort_signal,
            )
            return True
        except asyncio.CancelledError:
            raise
        except (ILinkError, ValueError):
            LOG.warning("typing indicator failed (ignored)")
            return False

    async def send_text(
        self,
        to_user_id: str,
        text: str,
        *,
        context_token: str,
        client_id: str | None = None,
        run_id: str | None = None,
        typing_ticket: str | None = None,
        abort_signal: asyncio.Event | None = None,
    ) -> SendResult:
        if not isinstance(to_user_id, str) or not to_user_id.strip():
            raise ValueError("to_user_id is required")
        if not isinstance(text, str):
            raise ValueError("text must be a string")
        if not isinstance(context_token, str) or not context_token:
            raise ValueError("context_token is required")
        client_id = client_id or f"wechat-{secrets.token_hex(16)}"
        if typing_ticket:
            await self.start_typing(to_user_id, typing_ticket, abort_signal=abort_signal)
        try:
            try:
                credentials = self._credentials()
                value = await self._request(
                    "POST",
                    base_url=credentials.baseurl,
                    endpoint="ilink/bot/sendmessage",
                    credentials=credentials,
                    json_body={
                        "msg": {
                            "from_user_id": "",
                            "to_user_id": to_user_id,
                            "client_id": client_id,
                            "message_type": 2,
                            "message_state": 2,
                            "item_list": [{"type": 1, "text_item": {"text": text}}],
                            "context_token": context_token,
                            "run_id": run_id,
                        },
                        "base_info": self._base_info(),
                    },
                    abort_signal=abort_signal,
                )
                return parse_sendmessage_response(value, client_id)
            except ILinkError as exc:
                code = exc.code
                if code == -14:
                    status = SendStatus.SESSION_EXPIRED
                elif code == -2:
                    status = SendStatus.PENDING_REFRESH
                elif exc.kind == "api_error" or (
                    exc.status_code is not None
                    and 400 <= exc.status_code < 500
                    and exc.status_code not in (408, 429)
                ):
                    status = SendStatus.REJECTED
                else:
                    status = SendStatus.UNCERTAIN
                return SendResult(
                    status,
                    client_id,
                    ret=exc.ret,
                    errcode=exc.errcode,
                    reason=exc.kind,
                )
        finally:
            if typing_ticket:
                await self.stop_typing(to_user_id, typing_ticket, abort_signal=abort_signal)


class QRLoginSession:
    """Explicit login state machine; callers decide how to display QR/PIN UI."""

    def __init__(
        self,
        client: ILinkClient,
        *,
        session_key: str = "default",
    ) -> None:
        self.client = client
        self.session_key = session_key
        self.qrcode: QRCode | None = None
        self.status: QRStatusValue | None = None
        self.current_base_url = client.config.base_url
        self.pending_verify_code: str | None = None
        self._finished = False

    async def start(self, local_token_list: list[str] | None = None) -> QRCode:
        tokens = local_token_list
        if tokens is None:
            existing = self.client.credential_store.load() if self.client.credential_store else None
            tokens = [existing.token] if existing is not None else []
        if not isinstance(tokens, list) or not all(isinstance(item, str) for item in tokens):
            raise ValueError("local_token_list must be a list of strings")
        value = await self.client._request(
            "POST",
            base_url=self.current_base_url,
            endpoint="ilink/bot/get_bot_qrcode?bot_type=3",
            json_body={"local_token_list": tokens[-10:]},
        )
        qrcode = value.get("qrcode")
        image = value.get("qrcode_img_content")
        if not isinstance(qrcode, str) or not qrcode or not isinstance(image, str) or not image:
            raise ILinkError("protocol", "QR response is incomplete")
        # The image URL is for display, not fetched by this client, but it is
        # still server-controlled and must obey the same public HTTPS policy.
        self.client._validate_url(image, allow_query=True, allowed_hosts=self.client.config.allowed_hosts | DEFAULT_QR_IMAGE_ALLOWED_HOSTS)
        self.qrcode = QRCode(qrcode, image)
        self.status = QRStatusValue.WAIT
        self._finished = False
        return self.qrcode

    async def poll(
        self,
        verify_code: str | None = None,
        *,
        abort_signal: asyncio.Event | None = None,
    ) -> QRStatus:
        if self.qrcode is None or self._finished:
            raise ILinkError("login_state", "login session is not active")
        if verify_code is not None:
            self.pending_verify_code = self._validate_pin(verify_code)
        params = {"qrcode": self.qrcode.qrcode}
        if self.pending_verify_code is not None:
            params["verify_code"] = self.pending_verify_code
        try:
            value = await self.client._request(
                "GET",
                base_url=self.current_base_url,
                endpoint="ilink/bot/get_qrcode_status",
                params=params,
                timeout=(DEFAULT_LONG_POLL_TIMEOUT_MS / 1000.0) + 5.0,
                abort_signal=abort_signal,
            )
        except ILinkError as exc:
            if exc.kind == "timeout" and (abort_signal is None or not abort_signal.is_set()):
                return QRStatus(self.status)
            raise
        raw_status = value.get("status")
        try:
            status = QRStatusValue(raw_status)
        except (TypeError, ValueError) as exc:
            raise ILinkError("protocol", "unknown QR status") from exc
        self.status = status
        if status == QRStatusValue.SCANED:
            self.pending_verify_code = None
            return QRStatus(status)
        if status == QRStatusValue.NEED_VERIFYCODE:
            return QRStatus(status)
        if status == QRStatusValue.VERIFY_CODE_BLOCKED:
            self.pending_verify_code = None
            self._finished = True
            return QRStatus(status)
        if status == QRStatusValue.EXPIRED:
            self._finished = True
            return QRStatus(status)
        if status == QRStatusValue.BINDED_REDIRECT:
            self._finished = True
            return QRStatus(status, already_bound=True)
        if status == QRStatusValue.SCANED_BUT_REDIRECT:
            host = value.get("redirect_host")
            try:
                redirected = validate_redirect_host(
                    host,
                    allowed_hosts=self.client.config.allowed_hosts,
                    resolver=self.client.config.resolver,
                    allow_fake_ip_dns=self.client.config.allow_fake_ip_dns,
                )
            except (SecurityError, TypeError) as exc:
                self._finished = True
                raise ILinkError("security", "unsafe QR redirect host") from exc
            self.current_base_url = redirected
            return QRStatus(status, redirect_baseurl=redirected)
        if status == QRStatusValue.CONFIRMED:
            token = value.get("bot_token")
            raw_bot_id = value.get("ilink_bot_id")
            raw_user_id = value.get("ilink_user_id")
            if not isinstance(token, str) or not token.strip():
                self._finished = True
                raise ILinkError("protocol", "confirmed QR response is incomplete")
            if any(
                isinstance(item, bool) or not isinstance(item, (str, int))
                for item in (raw_bot_id, raw_user_id)
            ):
                self._finished = True
                raise ILinkError("protocol", "confirmed QR response is incomplete")
            bot_id = str(raw_bot_id).strip()
            user_id = str(raw_user_id).strip()
            if not bot_id or not user_id:
                self._finished = True
                raise ILinkError("protocol", "confirmed QR response is incomplete")
            baseurl = value.get("baseurl") or self.current_base_url
            if not isinstance(baseurl, str):
                self._finished = True
                raise ILinkError("security", "invalid confirmed base URL")
            self.client._validate_url(baseurl)
            credentials = Credentials(token, bot_id, user_id, baseurl)
            if self.client.credential_store is not None:
                self.client.credential_store.save(credentials)
            self.current_base_url = baseurl
            self._finished = True
            return QRStatus(status, credentials=credentials)
        return QRStatus(status)

    @staticmethod
    def _validate_pin(pin: str) -> str:
        if not isinstance(pin, str) or not pin.isdigit() or not 1 <= len(pin) <= 12:
            raise ValueError("verify code must contain 1-12 digits")
        return pin

    async def wait(
        self,
        *,
        timeout_seconds: float = 480,
        on_verify_code: Callable[[], Awaitable[str]] | None = None,
        abort_signal: asyncio.Event | None = None,
        poll_interval_seconds: float = 1.0,
    ) -> QRStatus:
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout_seconds
        while loop.time() < deadline:
            result = await self.poll(abort_signal=abort_signal)
            if result.status == QRStatusValue.NEED_VERIFYCODE:
                if on_verify_code is None:
                    return result
                pin = await on_verify_code()
                self.pending_verify_code = self._validate_pin(pin)
                continue
            if result.status in (
                QRStatusValue.WAIT,
                QRStatusValue.SCANED,
                QRStatusValue.SCANED_BUT_REDIRECT,
            ):
                await self.client._sleep(
                    min(poll_interval_seconds, max(0, deadline - loop.time())),
                    abort_signal,
                )
                continue
            return result
        raise TimeoutError("QR login timed out")
