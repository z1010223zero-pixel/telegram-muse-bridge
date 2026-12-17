"""Bounded, DNS-pinned WeChat iLink media upload and download support."""

from __future__ import annotations

import asyncio
import base64
import binascii
import hashlib
import os
import secrets
import socket
import stat
import tempfile
from contextlib import suppress
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Awaitable, Iterable, Mapping, TypeVar
from urllib.parse import urlencode, urlsplit, urlunsplit

import httpx
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

from .ilink_client import ILinkClient
from .models import ILinkError, MessageItem, SendResult, SendStatus
from .security import (
    Resolver,
    SecurityError,
    _fsync_directory,
    ensure_private_directory,
    validate_service_url,
)

DEFAULT_CDN_BASE_URL = "https://novac2c.cdn.weixin.qq.com/c2c"
ILINK_HOST = "ilinkai.weixin.qq.com"
DEFAULT_CDN_HOST = "novac2c.cdn.weixin.qq.com"
DEFAULT_MAX_BYTES = 20 * 1024 * 1024
_AES_BLOCK_BYTES = 16
_UPLOAD_MEDIA_TYPES = {"image": 1, "video": 2, "file": 3}
_T = TypeVar("_T")


class MediaError(Exception):
    """A sanitized media failure that never contains URLs, tokens, or bodies."""

    def __init__(self, message: str, *, kind: str = "media") -> None:
        super().__init__(message)
        self.kind = kind


@dataclass(frozen=True, slots=True)
class UploadedMedia:
    """CDN reference and sizes needed to construct an outbound media item."""

    filekey: str = field(repr=False)
    encrypt_query_param: str = field(repr=False)
    aeskey: str = field(repr=False)
    size: int
    encrypted_size: int

    @property
    def file_size(self) -> int:
        return self.size

    @property
    def file_size_ciphertext(self) -> int:
        return self.encrypted_size


def _check_abort(abort_signal: asyncio.Event | None) -> None:
    if abort_signal is not None and abort_signal.is_set():
        raise asyncio.CancelledError


def _pkcs7_pad(value: bytes) -> bytes:
    padding = _AES_BLOCK_BYTES - len(value) % _AES_BLOCK_BYTES
    return value + bytes([padding]) * padding


def _encrypt_aes_ecb(plaintext: bytes, key: bytes) -> bytes:
    encryptor = Cipher(algorithms.AES(key), modes.ECB()).encryptor()
    return encryptor.update(_pkcs7_pad(plaintext)) + encryptor.finalize()


def _decrypt_aes_ecb(ciphertext: bytes, key: bytes) -> bytes:
    if not ciphertext or len(ciphertext) % _AES_BLOCK_BYTES:
        raise MediaError("invalid encrypted media length")
    try:
        decryptor = Cipher(algorithms.AES(key), modes.ECB()).decryptor()
        plaintext = decryptor.update(ciphertext) + decryptor.finalize()
    except ValueError:
        raise MediaError("media decryption failed") from None
    if not plaintext:
        raise MediaError("invalid encrypted media padding")
    padding = plaintext[-1]
    if padding < 1 or padding > _AES_BLOCK_BYTES or plaintext[-padding:] != bytes([padding]) * padding:
        raise MediaError("invalid encrypted media padding")
    return plaintext[:-padding]


def _parse_base64_aes_key(value: Any) -> bytes:
    if not isinstance(value, str) or not value:
        raise MediaError("invalid media AES key")
    try:
        decoded = base64.b64decode(value.encode("ascii"), validate=True)
    except (UnicodeError, binascii.Error, ValueError):
        raise MediaError("invalid media AES key") from None
    if len(decoded) == _AES_BLOCK_BYTES:
        return decoded
    if len(decoded) == 32:
        try:
            text = decoded.decode("ascii")
        except UnicodeError:
            raise MediaError("invalid media AES key") from None
        if all(character in "0123456789abcdefABCDEF" for character in text):
            return bytes.fromhex(text)
    raise MediaError("invalid media AES key")


def _parse_hex_aes_key(value: Any) -> bytes:
    if (
        not isinstance(value, str)
        or len(value) != 32
        or not all(character in "0123456789abcdefABCDEF" for character in value)
    ):
        raise MediaError("invalid media AES key")
    return bytes.fromhex(value)


def sniff_image_mime(content: bytes) -> tuple[str, str] | None:
    """Detect real image MIME type and safe file extension from magic bytes."""
    if len(content) >= 3 and content[:3] == b"\xff\xd8\xff":
        return ("image/jpeg", ".jpg")
    if len(content) >= 8 and content[:8] == b"\x89PNG\r\n\x1a\n":
        return ("image/png", ".png")
    if len(content) >= 12 and content[:4] == b"RIFF" and content[8:12] == b"WEBP":
        return ("image/webp", ".webp")
    if len(content) >= 6 and content[:6] in (b"GIF87a", b"GIF89a"):
        return ("image/gif", ".gif")
    return None


def _sniff_file_extension(content: bytes) -> str:
    img = sniff_image_mime(content)
    if img is not None:
        return img[1]
    if len(content) >= 5 and content[:5] == b"%PDF-":
        return ".pdf"
    return ".bin"


def _safe_basename(value: str) -> str:
    # Treat both separator styles as separators even when running on POSIX.
    name = str(value).replace("\\", "/").rsplit("/", 1)[-1]
    name = "".join(character for character in name if ord(character) >= 32)
    name = "".join(character for character in name if character not in '<>:"/\\|?*').strip()
    if name in ("", ".", ".."):
        return "file.bin"
    encoded = name.encode("utf-8")[:240]
    return encoded.decode("utf-8", errors="ignore") or "file.bin"


def _wire_int(value: Any) -> int | None:
    if value is None or value == "":
        return None
    if isinstance(value, bool):
        raise ValueError("boolean is not an integer")
    return int(value)


def _normalize_allowed_roots(
    roots: Iterable[str | os.PathLike[str]] | None,
) -> tuple[Path, ...]:
    if not roots:
        return ()
    normalized: list[Path] = []
    for raw in roots:
        text = os.fspath(raw)
        if not text or "\x00" in str(text):
            raise MediaError("invalid allowed upload root", kind="security")
        resolved = Path(os.path.realpath(text))
        if resolved not in normalized:
            normalized.append(resolved)
    return tuple(normalized)


def validate_upload_path(
    path: str | os.PathLike[str],
    allowed_roots: Iterable[str | os.PathLike[str]],
) -> tuple[Path, Path, Path]:
    """Verify upload path is a non-symlink regular file strictly within allowed_roots.

    Returns ``(matched_real_root, relative_path, real_candidate)``.
    """
    roots = _normalize_allowed_roots(allowed_roots)
    if not roots:
        raise MediaError("no allowed upload roots configured", kind="security")
    try:
        raw_str = os.fspath(path)
    except TypeError:
        raise MediaError("invalid upload path", kind="security") from None
    if not isinstance(raw_str, str) or not raw_str.strip() or "\x00" in raw_str:
        raise MediaError("invalid upload path", kind="security")

    candidate = Path(os.path.abspath(raw_str))
    # Reject symlinks in the target or any existing ancestor component.
    for component in (candidate, *candidate.parents):
        try:
            mode = component.lstat().st_mode
        except FileNotFoundError:
            continue
        except OSError:
            raise MediaError("unable to inspect upload path", kind="security") from None
        if stat.S_ISLNK(mode):
            raise MediaError("upload path must be a regular non-symlink file", kind="security")

    real_candidate = Path(os.path.realpath(candidate))
    matched_root: Path | None = None
    relative: Path | None = None
    for root in roots:
        try:
            rel = real_candidate.relative_to(root)
        except ValueError:
            continue
        if rel == Path(".") or not rel.parts:
            continue
        matched_root = root
        relative = rel
        break
    if matched_root is None or relative is None:
        raise MediaError("upload path is outside allowed upload roots", kind="security")

    try:
        file_stat = candidate.lstat()
    except OSError:
        raise MediaError("unable to read upload file") from None
    if not stat.S_ISREG(file_stat.st_mode):
        raise MediaError("upload path must be a regular non-symlink file", kind="security")
    return matched_root, relative, real_candidate


def _open_confined_regular_file(root: Path, relative: Path) -> int:
    """Open ``root / relative`` step-by-step with O_NOFOLLOW to prevent symlink TOCTOU."""
    if os.name == "nt":
        flags = os.O_RDONLY | getattr(os, "O_BINARY", 0)
        return os.open(root / relative, flags)

    dir_flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
    file_flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    dir_fd = os.open(root, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
    try:
        for part in relative.parts[:-1]:
            next_fd = os.open(part, dir_flags, dir_fd=dir_fd)
            os.close(dir_fd)
            dir_fd = next_fd
        return os.open(relative.parts[-1], file_flags, dir_fd=dir_fd)
    finally:
        os.close(dir_fd)


def _directory_regular_bytes(root: Path, *, recursive: bool = False) -> int:
    """Sum regular-file sizes under ``root`` without following symlinks."""
    if not root.exists() or root.is_symlink():
        return 0
    total = 0
    stack = [root]
    while stack:
        current = stack.pop()
        try:
            with os.scandir(current) as entries:
                for entry in entries:
                    try:
                        if entry.is_symlink():
                            continue
                        st = entry.stat(follow_symlinks=False)
                        if stat.S_ISREG(st.st_mode):
                            total += st.st_size
                        elif recursive and stat.S_ISDIR(st.st_mode):
                            stack.append(Path(entry.path))
                    except OSError:
                        continue
        except OSError:
            continue
    return total


class WeChatMediaManager:
    """Upload local files and download inbound image/file/video items."""

    def __init__(
        self,
        client: ILinkClient,
        cdn_base_url: str = DEFAULT_CDN_BASE_URL,
        *,
        allowed_hosts: Iterable[str] | None = None,
        max_bytes: int = DEFAULT_MAX_BYTES,
        resolver: Resolver | None = None,
        allowed_upload_roots: Iterable[str | os.PathLike[str]] = (),
        account_quota_bytes: int | None = None,
        global_quota_bytes: int | None = None,
        quota_root: str | os.PathLike[str] | None = None,
        inbox_group: str | None = None,
        download_retries: int = 3,
        download_backoff_sec: float = 0.5,
    ) -> None:
        if not isinstance(cdn_base_url, str) or not cdn_base_url:
            raise MediaError("invalid CDN base URL")
        if "#" in cdn_base_url:
            raise MediaError("invalid CDN base URL")
        try:
            parsed_base = urlsplit(cdn_base_url)
            base_host = parsed_base.hostname
            parsed_base.port
        except ValueError:
            raise MediaError("invalid CDN base URL") from None
        if parsed_base.query or not base_host:
            raise MediaError("invalid CDN base URL")
        if isinstance(max_bytes, bool) or not isinstance(max_bytes, int) or max_bytes < 1:
            raise MediaError("invalid media size limit")
        if allowed_hosts is None:
            allowed_hosts = {ILINK_HOST, DEFAULT_CDN_HOST}
        self.client = client
        self.cdn_base_url = cdn_base_url.rstrip("/")
        self.allowed_hosts = frozenset(
            str(host).rstrip(".").lower() for host in allowed_hosts if str(host).strip()
        )
        if account_quota_bytes is not None and (
            isinstance(account_quota_bytes, bool)
            or not isinstance(account_quota_bytes, int)
            or account_quota_bytes < 1
        ):
            raise MediaError("invalid account media quota")
        if global_quota_bytes is not None and (
            isinstance(global_quota_bytes, bool)
            or not isinstance(global_quota_bytes, int)
            or global_quota_bytes < 1
        ):
            raise MediaError("invalid global media quota")
        self.max_bytes = max_bytes
        self.resolver = resolver if resolver is not None else client.config.resolver
        self.allowed_upload_roots = _normalize_allowed_roots(allowed_upload_roots)
        self.account_quota_bytes = account_quota_bytes
        self.global_quota_bytes = global_quota_bytes
        self.quota_root = Path(quota_root) if quota_root is not None else None
        self.inbox_group = inbox_group
        self.download_retries = max(0, int(download_retries))
        self.download_backoff_sec = max(0.0, float(download_backoff_sec))
        self._inbox_gid: int | None = None
        if inbox_group is not None and os.name == "posix":
            import grp
            try:
                self._inbox_gid = grp.getgrnam(inbox_group).gr_gid
            except KeyError as exc:
                raise MediaError(f"unknown inbox group: {inbox_group}", kind="security") from exc

    def _resolve(self, host: str, port: int) -> Iterable[tuple[Any, ...]]:
        if self.resolver is not None:
            return self.resolver(host, port)
        return socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)

    def _validated_pinned_target(
        self, url: str, headers: Mapping[str, str]
    ) -> tuple[str, dict[str, str], dict[str, Any]]:
        # Capture the exact DNS answers used by validation so the connection is
        # pinned to that answer rather than performing a second, rebindable lookup.
        captured: list[list[tuple[Any, ...]]] = []

        def capturing_resolver(host: str, port: int) -> list[tuple[Any, ...]]:
            answers = list(self._resolve(host, port))
            captured.append(answers)
            return answers

        try:
            if "#" in url:
                raise SecurityError("fragments are not allowed")
            validate_service_url(
                url,
                allowed_hosts=self.allowed_hosts,
                resolver=capturing_resolver,
                allow_query=True,
                allow_fake_ip_dns=self.client.config.allow_fake_ip_dns,
            )
            parsed = urlsplit(url)
            host = parsed.hostname
            if host is None or not captured or not captured[0]:
                raise SecurityError("service host has no addresses")
            address = str(captured[0][0][4][0]).split("%", 1)[0]
        except (SecurityError, TypeError, ValueError, IndexError):
            raise MediaError("unsafe CDN URL", kind="security") from None

        pinned_host = f"[{address}]" if ":" in address else address
        pinned_url = urlunsplit(
            (parsed.scheme.lower(), pinned_host, parsed.path, parsed.query, "")
        )
        pinned_headers = dict(headers)
        pinned_headers["Host"] = host
        return pinned_url, pinned_headers, {"sni_hostname": host}

    async def _with_abort(
        self,
        awaitable: Awaitable[_T],
        abort_signal: asyncio.Event | None,
    ) -> _T:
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
                timeout=self.client.config.request_timeout_seconds,
                return_when=asyncio.FIRST_COMPLETED,
            )
            if abort_waiter is not None and abort_waiter in done:
                raise asyncio.CancelledError
            if operation not in done:
                raise MediaError("CDN request timed out", kind="timeout")
            return operation.result()
        finally:
            for task in wait_set:
                if not task.done():
                    task.cancel()
            for task in wait_set:
                with suppress(asyncio.CancelledError, Exception):
                    await task

    async def _cdn_request(
        self,
        method: str,
        url: str,
        *,
        content: bytes | None = None,
        extra_headers: Mapping[str, str] | None = None,
        allow_partial: bool = False,
        abort_signal: asyncio.Event | None = None,
    ) -> tuple[bytes, httpx.Headers, int]:
        _check_abort(abort_signal)
        headers = {"Accept": "application/octet-stream"}
        if content is not None:
            headers["Content-Type"] = "application/octet-stream"
        if extra_headers:
            headers.update(extra_headers)
        pinned_url, pinned_headers, extensions = self._validated_pinned_target(url, headers)
        try:
            async def operation() -> tuple[bytes, httpx.Headers, int]:
                async with self.client._client.stream(
                    method,
                    pinned_url,
                    headers=pinned_headers,
                    content=content,
                    extensions=extensions,
                    follow_redirects=False,
                ) as response:
                    if 300 <= response.status_code < 400:
                        raise MediaError("CDN redirects are not allowed", kind="redirect")
                    allowed_codes = (200, 206) if allow_partial else (200,)
                    if response.status_code not in allowed_codes:
                        raise MediaError(f"CDN HTTP {response.status_code}", kind="http")
                    declared = response.headers.get("content-length")
                    if declared is not None:
                        if not declared.isdigit() or int(declared) > self.max_bytes:
                            raise MediaError(
                                "CDN response exceeds size limit", kind="response_too_large"
                            )
                    chunks: list[bytes] = []
                    total = 0
                    async for chunk in response.aiter_bytes():
                        total += len(chunk)
                        if total > self.max_bytes:
                            raise MediaError(
                                "CDN response exceeds size limit", kind="response_too_large"
                            )
                        chunks.append(chunk)
                    return b"".join(chunks), response.headers, response.status_code

            return await self._with_abort(operation(), abort_signal)
        except MediaError:
            raise
        except asyncio.CancelledError:
            raise
        except httpx.TimeoutException:
            raise MediaError("CDN request timed out", kind="timeout") from None
        except (httpx.HTTPError, OSError, ValueError):
            raise MediaError("CDN transport request failed", kind="transport") from None

    @staticmethod
    def _parse_expected_total(
        headers: httpx.Headers, status_code: int, offset: int
    ) -> int | None:
        content_range = headers.get("content-range")
        if content_range and "/" in content_range:
            total_part = content_range.rsplit("/", 1)[1].strip()
            if total_part.isdigit():
                return int(total_part)
        content_length = headers.get("content-length")
        if content_length and content_length.isdigit():
            length = int(content_length)
            return length + (offset if status_code == 206 else 0)
        return None

    async def _cdn_download_resumable(
        self,
        url: str,
        *,
        abort_signal: asyncio.Event | None = None,
    ) -> bytes:
        """Download CDN bytes with HTTP Range (206) resume on partial/transient failures."""
        buf = bytearray()
        expected_total: int | None = None
        last_error: MediaError | None = None
        attempts = self.download_retries + 1
        for attempt in range(attempts):
            _check_abort(abort_signal)
            offset = len(buf)
            extra = {"Range": f"bytes={offset}-"} if offset > 0 else None
            try:
                chunk, headers, status_code = await self._cdn_request(
                    "GET",
                    url,
                    extra_headers=extra,
                    allow_partial=True,
                    abort_signal=abort_signal,
                )
            except MediaError as exc:
                # Non-retryable security, redirect, size, or 4xx HTTP errors fail immediately.
                if exc.kind in ("security", "redirect", "response_too_large"):
                    raise
                if exc.kind == "http" and not any(
                    f"HTTP {code}" in str(exc) for code in (500, 502, 503, 504)
                ):
                    raise
                last_error = exc
                if attempt + 1 >= attempts:
                    raise
                delay = self.download_backoff_sec * (2**attempt)
                if delay > 0:
                    await asyncio.sleep(delay)
                continue

            total = self._parse_expected_total(headers, status_code, offset)
            if total is not None:
                if total > self.max_bytes:
                    raise MediaError(
                        "CDN response exceeds size limit", kind="response_too_large"
                    )
                expected_total = total

            if status_code == 206 and offset > 0:
                cr = (headers.get("content-range") or "").strip()
                # Strictly verify Content-Range start byte matches our requested offset
                # before appending; fail closed on missing or malformed headers.
                parsed_start: int | None = None
                if cr.lower().startswith("bytes ") and "-" in cr:
                    try:
                        parsed_start = int(cr.split(None, 1)[1].split("-", 1)[0].strip())
                    except (ValueError, IndexError):
                        parsed_start = None
                if parsed_start != offset:
                    buf = bytearray()
                    last_error = MediaError(
                        "CDN Content-Range missing, malformed, or offset mismatch",
                        kind="transport",
                    )
                    continue
                buf.extend(chunk)
            else:
                # Status 200 (or server ignored Range): replace buffer with fresh payload.
                buf = bytearray(chunk)

            if len(buf) > self.max_bytes:
                raise MediaError(
                    "CDN response exceeds size limit", kind="response_too_large"
                )

            if expected_total is not None and len(buf) >= expected_total:
                return bytes(buf)
            if expected_total is None and status_code == 200:
                return bytes(buf)

            # Partial transfer (206 with more bytes remaining, or short 200 read): resume.
            last_error = MediaError("CDN download incomplete", kind="transport")
            if attempt + 1 >= attempts:
                raise last_error
            if not chunk and self.download_backoff_sec > 0:
                await asyncio.sleep(self.download_backoff_sec * (2**attempt))

        if last_error is not None:
            raise last_error
        return bytes(buf)

    async def _read_upload_file(self, path: str | os.PathLike[str]) -> tuple[bytes, str]:
        try:
            matched_root, relative, real_candidate = validate_upload_path(
                path, self.allowed_upload_roots
            )
            descriptor = _open_confined_regular_file(matched_root, relative)
            with os.fdopen(descriptor, "rb") as handle:
                if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
                    raise MediaError(
                        "upload path must be a regular non-symlink file", kind="security"
                    )
                plaintext = handle.read(self.max_bytes + 1)
        except MediaError:
            raise
        except (OSError, TypeError, ValueError):
            raise MediaError("unable to read upload file") from None
        if len(plaintext) > self.max_bytes:
            raise MediaError("upload file exceeds size limit", kind="file_too_large")
        return plaintext, _safe_basename(real_candidate.name)

    def _build_cdn_url(self, endpoint: str, **parameters: str) -> str:
        query = urlencode(parameters)
        return f"{self.cdn_base_url}/{endpoint}?{query}"

    async def upload_file(
        self,
        to_user_id: str,
        path: str | os.PathLike[str],
        *,
        media_type: str = "file",
        abort_signal: asyncio.Event | None = None,
    ) -> UploadedMedia:
        _check_abort(abort_signal)
        if not isinstance(to_user_id, str) or not to_user_id.strip():
            raise MediaError("to_user_id is required")
        if not isinstance(media_type, str) or media_type not in _UPLOAD_MEDIA_TYPES:
            raise MediaError("unsupported upload media type")
        plaintext, _ = await self._read_upload_file(path)
        _check_abort(abort_signal)

        filekey = secrets.token_hex(16)
        aeskey = secrets.token_bytes(16)
        rawsize = len(plaintext)
        filesize = rawsize + (_AES_BLOCK_BYTES - rawsize % _AES_BLOCK_BYTES)
        try:
            rawfilemd5 = hashlib.md5(plaintext, usedforsecurity=False).hexdigest()
        except TypeError:  # Python builds without the usedforsecurity keyword.
            rawfilemd5 = hashlib.md5(plaintext).hexdigest()
        payload = {
            "filekey": filekey,
            "media_type": _UPLOAD_MEDIA_TYPES[media_type],
            "to_user_id": to_user_id,
            "rawsize": rawsize,
            "rawfilemd5": rawfilemd5,
            "filesize": filesize,
            "no_need_thumb": True,
            "aeskey": aeskey.hex(),
            "base_info": self.client._base_info(),
        }
        try:
            credentials = self.client._credentials()
            value = await self.client._request(
                "POST",
                base_url=credentials.baseurl,
                endpoint="ilink/bot/getuploadurl",
                credentials=credentials,
                json_body=payload,
                abort_signal=abort_signal,
            )
        except asyncio.CancelledError:
            raise
        except ILinkError as exc:
            raise MediaError("iLink upload URL request failed", kind=exc.kind) from None
        _check_abort(abort_signal)

        full_url = value.get("upload_full_url")
        upload_param = value.get("upload_param")
        if isinstance(full_url, str) and full_url.strip():
            upload_url = full_url.strip()
        elif isinstance(upload_param, str) and upload_param:
            upload_url = self._build_cdn_url(
                "upload", encrypted_query_param=upload_param, filekey=filekey
            )
        else:
            raise MediaError("iLink upload response has no CDN URL")

        ciphertext = _encrypt_aes_ecb(plaintext, aeskey)
        _, response_headers, _ = await self._cdn_request(
            "POST", upload_url, content=ciphertext, abort_signal=abort_signal
        )
        encrypt_query_param = response_headers.get("x-encrypted-param")
        if not isinstance(encrypt_query_param, str) or not encrypt_query_param:
            raise MediaError("CDN upload response is missing x-encrypted-param")
        _check_abort(abort_signal)
        return UploadedMedia(
            filekey=filekey,
            encrypt_query_param=encrypt_query_param,
            aeskey=aeskey.hex(),
            size=rawsize,
            encrypted_size=filesize,
        )

    async def _send_media_item(
        self,
        to_user_id: str,
        media_item: dict[str, Any],
        text: str = "",
        *,
        context_token: str,
        client_id: str | None = None,
        abort_signal: asyncio.Event | None = None,
    ) -> SendResult:
        client_id = client_id or f"wechat-{secrets.token_hex(16)}"
        items: list[dict[str, Any]] = []
        if text:
            items.append({"type": 1, "text_item": {"text": text}})
        items.append(media_item)
        try:
            credentials = self.client._credentials()
            value = await self.client._request(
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
                        "item_list": items,
                        "context_token": context_token,
                    },
                    "base_info": self.client._base_info(),
                },
                abort_signal=abort_signal,
            )
        except asyncio.CancelledError:
            raise
        except ILinkError as exc:
            code = exc.code
            if code == -14:
                status = SendStatus.SESSION_EXPIRED
            elif code == -2:
                status = SendStatus.PENDING_REFRESH
            elif exc.kind == "api_error" or (
                exc.status_code is not None and 400 <= exc.status_code < 500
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
            # Proto3 JSON serialization omits default zero fields (ret=0, errcode=0),
            # so Tencent iLink HTTP 200 `{}` confirms media delivery.
            if value == {}:
                return SendResult(
                    SendStatus.DELIVERED,
                    client_id,
                    ret=0,
                    errcode=0,
                )
            return SendResult(
                SendStatus.UNCERTAIN,
                client_id,
                reason="server omitted delivery status",
            )
        if ret not in (None, 0) or errcode not in (None, 0):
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

    async def send_file(
        self,
        to_user_id: str,
        path: str | os.PathLike[str],
        text: str = "",
        *,
        context_token: str,
        client_id: str | None = None,
        abort_signal: asyncio.Event | None = None,
    ) -> SendResult:
        if not isinstance(to_user_id, str) or not to_user_id.strip():
            raise MediaError("to_user_id is required")
        if not isinstance(text, str):
            raise MediaError("text must be a string")
        if not isinstance(context_token, str) or not context_token:
            raise MediaError("context_token is required")
        uploaded = await self.upload_file(
            to_user_id, path, media_type="file", abort_signal=abort_signal
        )
        _check_abort(abort_signal)
        file_name = _safe_basename(Path(os.fspath(path)).name)
        media_item = {
            "type": 4,
            "file_item": {
                "media": {
                    "encrypt_query_param": uploaded.encrypt_query_param,
                    "aes_key": base64.b64encode(bytes.fromhex(uploaded.aeskey)).decode("ascii"),
                    "encrypt_type": 1,
                },
                "file_name": file_name,
                "len": str(uploaded.size),
            },
        }
        return await self._send_media_item(
            to_user_id,
            media_item,
            text,
            context_token=context_token,
            client_id=client_id,
            abort_signal=abort_signal,
        )

    async def send_image(
        self,
        to_user_id: str,
        path: str | os.PathLike[str],
        text: str = "",
        *,
        context_token: str,
        client_id: str | None = None,
        abort_signal: asyncio.Event | None = None,
    ) -> SendResult:
        if not isinstance(to_user_id, str) or not to_user_id.strip():
            raise MediaError("to_user_id is required")
        if not isinstance(text, str):
            raise MediaError("text must be a string")
        if not isinstance(context_token, str) or not context_token:
            raise MediaError("context_token is required")
        uploaded = await self.upload_file(
            to_user_id, path, media_type="image", abort_signal=abort_signal
        )
        _check_abort(abort_signal)
        media_item = {
            "type": 2,
            "image_item": {
                "media": {
                    "encrypt_query_param": uploaded.encrypt_query_param,
                    "aes_key": base64.b64encode(uploaded.aeskey.encode("ascii")).decode("ascii"),
                    "encrypt_type": 1,
                },
                "mid_size": uploaded.encrypted_size,
            },
        }
        return await self._send_media_item(
            to_user_id,
            media_item,
            text,
            context_token=context_token,
            client_id=client_id,
            abort_signal=abort_signal,
        )

    async def send_video(
        self,
        to_user_id: str,
        path: str | os.PathLike[str],
        text: str = "",
        *,
        context_token: str,
        client_id: str | None = None,
        abort_signal: asyncio.Event | None = None,
    ) -> SendResult:
        if not isinstance(to_user_id, str) or not to_user_id.strip():
            raise MediaError("to_user_id is required")
        if not isinstance(text, str):
            raise MediaError("text must be a string")
        if not isinstance(context_token, str) or not context_token:
            raise MediaError("context_token is required")
        uploaded = await self.upload_file(
            to_user_id, path, media_type="video", abort_signal=abort_signal
        )
        _check_abort(abort_signal)
        media_item = {
            "type": 5,
            "video_item": {
                "media": {
                    "encrypt_query_param": uploaded.encrypt_query_param,
                    "aes_key": base64.b64encode(uploaded.aeskey.encode("ascii")).decode("ascii"),
                    "encrypt_type": 1,
                },
                "video_size": uploaded.encrypted_size,
            },
        }
        return await self._send_media_item(
            to_user_id,
            media_item,
            text,
            context_token=context_token,
            client_id=client_id,
            abort_signal=abort_signal,
        )

    @staticmethod
    def _media_parts(item: MessageItem) -> tuple[int, Mapping[str, Any], Mapping[str, Any]]:
        if not isinstance(item, MessageItem):
            raise MediaError("invalid media item")
        if item.type == 3:
            raise MediaError("voice media download is not supported")
        if item.type not in (2, 4, 5):
            raise MediaError("unsupported media item type")
        reference = item.media_reference
        if not isinstance(reference, Mapping):
            raise MediaError("media item has no CDN reference")
        media = reference.get("media")
        if media is None:
            media = {}
        if not isinstance(media, Mapping):
            raise MediaError("invalid media CDN reference")
        return item.type, reference, media

    def _download_url(self, media: Mapping[str, Any]) -> str:
        full_url = media.get("full_url")
        if full_url is not None and not isinstance(full_url, str):
            raise MediaError("invalid media download URL")
        if isinstance(full_url, str) and full_url.strip():
            return full_url.strip()
        parameter = media.get("encrypt_query_param")
        if not isinstance(parameter, str) or not parameter:
            raise MediaError("media item has no CDN download reference")
        return self._build_cdn_url("download", encrypted_query_param=parameter)

    def _enforce_quotas(self, directory: Path, incoming_bytes: int) -> None:
        if self.account_quota_bytes is not None:
            account_used = _directory_regular_bytes(directory, recursive=False)
            if account_used + incoming_bytes > self.account_quota_bytes:
                raise MediaError("account media disk quota exceeded", kind="quota_exceeded")
        if self.global_quota_bytes is not None:
            global_root = self.quota_root if self.quota_root is not None else directory.parent
            global_used = _directory_regular_bytes(global_root, recursive=True)
            if global_used + incoming_bytes > self.global_quota_bytes:
                raise MediaError("global media disk quota exceeded", kind="quota_exceeded")

    def _write_private_atomic(self, directory: Path, content: bytes) -> Path:
        try:
            if directory.is_symlink() or directory.parent.is_symlink():
                raise MediaError("unsafe media destination directory", kind="security")
            private_directory = ensure_private_directory(directory)
            if private_directory.is_symlink():
                raise MediaError("unsafe media destination directory", kind="security")
            dir_mode = 0o750 if self._inbox_gid is not None else 0o700
            file_mode = 0o640 if self._inbox_gid is not None else 0o600
            if self._inbox_gid is not None and os.name == "posix":
                for d in (private_directory.parent, private_directory):
                    if d.exists() and not d.is_symlink():
                        try:
                            os.chown(d, -1, self._inbox_gid)
                            os.chmod(d, dir_mode)
                        except OSError:
                            pass
            self._enforce_quotas(private_directory, len(content))
            ext = _sniff_file_extension(content)
            destination = private_directory / f"{secrets.token_hex(16)}{ext}"
            descriptor, temporary = tempfile.mkstemp(prefix=".wechat-media-", dir=private_directory)
            try:
                os.fchmod(descriptor, file_mode)
                with os.fdopen(descriptor, "wb") as handle:
                    descriptor = -1
                    handle.write(content)
                    handle.flush()
                    os.fsync(handle.fileno())
                if destination.is_symlink():
                    raise MediaError("unsafe media destination file", kind="security")
                os.replace(temporary, destination)
                try:
                    if self._inbox_gid is not None and os.name == "posix":
                        os.chown(destination, -1, self._inbox_gid)
                    destination.chmod(file_mode)
                except OSError:
                    pass
                _fsync_directory(private_directory)
                return destination
            finally:
                if descriptor >= 0:
                    os.close(descriptor)
                with suppress(FileNotFoundError):
                    os.unlink(temporary)
        except MediaError:
            raise
        except OSError:
            raise MediaError("unable to save downloaded media") from None

    async def download_item(
        self,
        item: MessageItem,
        destination_dir: Path,
        *,
        abort_signal: asyncio.Event | None = None,
    ) -> Path:
        _check_abort(abort_signal)
        item_type, reference, media = self._media_parts(item)
        url = self._download_url(media)

        if item_type == 2 and "aeskey" in reference and reference.get("aeskey") is not None:
            key: bytes | None = _parse_hex_aes_key(reference.get("aeskey"))
        elif media.get("aes_key") is not None:
            key = _parse_base64_aes_key(media.get("aes_key"))
        else:
            key = None
        if key is None and item_type != 2:
            raise MediaError("media encryption key is required")

        encrypted = await self._cdn_download_resumable(url, abort_signal=abort_signal)
        _check_abort(abort_signal)
        plaintext = encrypted if key is None else _decrypt_aes_ecb(encrypted, key)
        if len(plaintext) > self.max_bytes:
            raise MediaError("downloaded media exceeds size limit", kind="response_too_large")
        _check_abort(abort_signal)
        return self._write_private_atomic(Path(destination_dir), plaintext)
