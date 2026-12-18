"""Optional speech-to-text (STT) module for gadget-gateway.

Pure Python standard library only (zero third-party dependencies).
Default disabled and fail-closed:
- Disabled config returns ``None`` without touching disk, network, or subprocesses.
- Never stores or logs plaintext API keys, raw audio bytes, or HTTP response bodies.
- ``openai_compatible`` enforces HTTPS-only, rejects all HTTP redirects, blocks
  private/loopback/non-public IPs (both literal and DNS-resolved) unless
  ``allow_private_endpoint=True``, and pins the TCP connection to the validated IP.
- ``local_cmd`` executes an explicit argv list via ``asyncio.create_subprocess_exec``
  (never ``shell=True``), substituting ``{file}`` only as a single argv element,
  with bounded runtime and bounded stdout/stderr capture.
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import http.client
import ipaddress
import json
import logging
import math
import mimetypes
import os
import re
import secrets
import socket
import ssl
import stat
import time
import weakref
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping
from urllib.parse import urlsplit

log = logging.getLogger(__name__)

DEFAULT_OPENAI_STT_ENDPOINT = "https://api.openai.com/v1/audio/transcriptions"
DEFAULT_API_KEY_ENV = "OPENAI_API_KEY"
DEFAULT_STT_MODEL = "whisper-1"
DEFAULT_TIMEOUT_SEC = 30.0
DEFAULT_MAX_AUDIO_BYTES = 20 * 1024 * 1024  # 20 MiB
DEFAULT_MAX_TRANSCRIPT_CHARS = 4000

MAX_ALLOWED_TIMEOUT_SEC = 600.0
MAX_ALLOWED_AUDIO_BYTES = 100 * 1024 * 1024  # 100 MiB hard ceiling
MAX_ALLOWED_TRANSCRIPT_CHARS = 32_000
MAX_HTTP_RESPONSE_BYTES = 1 * 1024 * 1024  # 1 MiB
MAX_SUBPROCESS_STDERR_BYTES = 8 * 1024

VALID_PROVIDERS = frozenset({"openai_compatible", "local_cmd"})
FILE_PLACEHOLDER = "{file}"

_FORBIDDEN_CONFIG_KEYS = frozenset(
    {"api_key", "apikey", "token", "secret", "bearer_token", "authorization"}
)
_ENV_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,127}$")
_HOST_LABEL_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$")
_LANGUAGE_RE = re.compile(r"^[A-Za-z0-9_-]{1,32}$")
_SAFE_FILENAME_RE = re.compile(r"[^A-Za-z0-9._-]+")
_PRIVATE_HOST_SUFFIXES = (".localhost", ".local", ".internal", ".home.arpa")

_AUDIO_MIME_BY_EXT = {
    ".ogg": "audio/ogg",
    ".oga": "audio/ogg",
    ".opus": "audio/ogg",
    ".mp3": "audio/mpeg",
    ".mpeg": "audio/mpeg",
    ".mpga": "audio/mpeg",
    ".wav": "audio/wav",
    ".m4a": "audio/mp4",
    ".mp4": "audio/mp4",
    ".webm": "audio/webm",
    ".flac": "audio/flac",
}

Resolver = Callable[[str, int], Iterable[tuple[Any, ...]]]


class STTConfigError(ValueError):
    """Raised when an STT configuration is invalid or violates security policy."""


class STTSecurityError(ValueError):
    """Raised when an STT endpoint or audio input violates security checks."""


class _STTProviderError(RuntimeError):
    """Internal error carrying ONLY a sanitized machine-readable reason code."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


@dataclass(frozen=True)
class ValidatedEndpoint:
    """Validated HTTPS endpoint ready for IP-pinned connection."""

    scheme: str
    host: str
    port: int
    request_target: str
    resolved_ips: tuple[str, ...]
    host_header: str


@dataclass(frozen=True)
class STTConfig:
    """Opt-in speech-to-text configuration (disabled by default)."""

    enabled: bool = False
    provider: str = ""
    endpoint: str = DEFAULT_OPENAI_STT_ENDPOINT
    api_key_env: str = DEFAULT_API_KEY_ENV
    model: str = DEFAULT_STT_MODEL
    language: str | None = None
    command: tuple[str, ...] = ()
    timeout_sec: float = DEFAULT_TIMEOUT_SEC
    max_bytes: int = DEFAULT_MAX_AUDIO_BYTES
    max_transcript_chars: int = DEFAULT_MAX_TRANSCRIPT_CHARS
    allow_private_endpoint: bool = False

    def __post_init__(self) -> None:
        if isinstance(self.command, list):
            object.__setattr__(self, "command", tuple(self.command))

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any] | None) -> STTConfig:
        """Parse an optional ``stt`` JSON object (default disabled, fail-closed).

        Always rejects plaintext API key fields regardless of ``enabled``.
        When ``enabled`` is ``True``, validates all provider settings via
        :func:`validate_stt_config`.
        """
        if raw is None:
            return cls()
        if not isinstance(raw, Mapping):
            raise STTConfigError("stt config must be a JSON object")

        for key in raw:
            if str(key).strip().lower() in _FORBIDDEN_CONFIG_KEYS:
                raise STTConfigError(
                    "plaintext API keys are not allowed in stt config; use api_key_env"
                )

        enabled_raw = raw.get("enabled", False)
        if not isinstance(enabled_raw, bool):
            raise STTConfigError("stt.enabled must be a boolean")

        allow_private_raw = raw.get("allow_private_endpoint", False)
        if not isinstance(allow_private_raw, bool):
            raise STTConfigError("stt.allow_private_endpoint must be a boolean")

        provider_raw = raw.get("provider", "")
        if provider_raw is None:
            provider = ""
        elif isinstance(provider_raw, str):
            provider = provider_raw.strip().lower()
        else:
            raise STTConfigError("stt.provider must be a string")

        endpoint_raw = raw.get("endpoint", DEFAULT_OPENAI_STT_ENDPOINT)
        if not isinstance(endpoint_raw, str):
            raise STTConfigError("stt.endpoint must be a string")
        endpoint = endpoint_raw.strip()

        if "api_key_env" in raw:
            api_key_env_raw = raw.get("api_key_env")
            if api_key_env_raw is None:
                api_key_env = ""
            elif isinstance(api_key_env_raw, str):
                api_key_env = api_key_env_raw.strip()
            else:
                raise STTConfigError("stt.api_key_env must be a string")
        else:
            api_key_env = DEFAULT_API_KEY_ENV

        model_raw = raw.get("model", DEFAULT_STT_MODEL)
        if not isinstance(model_raw, str):
            raise STTConfigError("stt.model must be a string")
        model = model_raw.strip()

        language_raw = raw.get("language", None)
        if language_raw is None:
            language: str | None = None
        elif isinstance(language_raw, str):
            language = language_raw.strip() or None
        else:
            raise STTConfigError("stt.language must be a string or null")

        command_raw = raw.get("command", ())
        if command_raw is None:
            command: tuple[str, ...] = ()
        elif isinstance(command_raw, (list, tuple)):
            if not all(isinstance(item, str) for item in command_raw):
                raise STTConfigError("stt.command items must all be strings")
            command = tuple(command_raw)
        else:
            raise STTConfigError(
                "stt.command must be a list of argv strings, not a shell string"
            )

        timeout_raw = raw.get("timeout_sec", DEFAULT_TIMEOUT_SEC)
        if isinstance(timeout_raw, bool) or not isinstance(timeout_raw, (int, float)):
            raise STTConfigError("stt.timeout_sec must be a positive number")
        timeout_sec = float(timeout_raw)

        max_bytes_raw = raw.get("max_bytes", DEFAULT_MAX_AUDIO_BYTES)
        if isinstance(max_bytes_raw, bool) or not isinstance(max_bytes_raw, int):
            raise STTConfigError("stt.max_bytes must be a positive integer")

        max_chars_raw = raw.get("max_transcript_chars", DEFAULT_MAX_TRANSCRIPT_CHARS)
        if isinstance(max_chars_raw, bool) or not isinstance(max_chars_raw, int):
            raise STTConfigError("stt.max_transcript_chars must be a positive integer")

        cfg = cls(
            enabled=enabled_raw,
            provider=provider,
            endpoint=endpoint,
            api_key_env=api_key_env,
            model=model,
            language=language,
            command=command,
            timeout_sec=timeout_sec,
            max_bytes=max_bytes_raw,
            max_transcript_chars=max_chars_raw,
            allow_private_endpoint=allow_private_raw,
        )
        if cfg.enabled:
            validate_stt_config(cfg)
        return cfg


def _default_resolver(host: str, port: int) -> Iterable[tuple[Any, ...]]:
    return socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)


def _create_ssl_context() -> ssl.SSLContext:
    return ssl.create_default_context()


def _is_public_ip(addr: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    """Return True iff ``addr`` is a globally routable public IP address."""
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
        addr = addr.ipv4_mapped
    return bool(
        addr.is_global
        and not addr.is_private
        and not addr.is_loopback
        and not addr.is_link_local
        and not addr.is_multicast
        and not addr.is_reserved
        and not addr.is_unspecified
    )


def _parse_ip_literal(raw: str) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    if "%" in raw:
        return None
    try:
        return ipaddress.ip_address(raw)
    except ValueError:
        return None


def safe_endpoint_for_log(endpoint: str) -> str:
    """Return scheme/host/port/path only, stripping query, fragment, and userinfo."""
    try:
        parsed = urlsplit(str(endpoint))
        host = parsed.hostname or "<invalid>"
        port = f":{parsed.port}" if parsed.port not in (None, 443) else ""
        path = parsed.path or "/"
        scheme = parsed.scheme.lower() or "<none>"
        return f"{scheme}://{host}{port}{path}"
    except ValueError:
        return "<invalid-endpoint>"


def validate_stt_endpoint(
    endpoint: str,
    *,
    allow_private_endpoint: bool = False,
    resolve_dns: bool = True,
    resolver: Resolver | None = None,
) -> ValidatedEndpoint:
    """Validate an ``openai_compatible`` STT endpoint URL and (optionally) DNS answers.

    Enforces:
    - HTTPS scheme only (never ``http://`` or other schemes).
    - No userinfo, fragments, or control characters.
    - No private/loopback/link-local/reserved/multicast/unspecified IPs (literal or
      DNS-resolved) unless ``allow_private_endpoint=True``.
    """
    if not isinstance(endpoint, str):
        raise STTSecurityError("endpoint must be a string")
    value = endpoint.strip()
    if (
        not value
        or len(value) > 2048
        or any(ord(ch) < 32 or ord(ch) == 127 for ch in value)
    ):
        raise STTSecurityError("invalid STT endpoint URL")

    try:
        parsed = urlsplit(value)
        port = parsed.port if parsed.port is not None else 443
    except ValueError as exc:
        raise STTSecurityError("invalid STT endpoint URL") from exc

    if parsed.scheme.lower() != "https":
        raise STTSecurityError("STT endpoint must use HTTPS")
    if parsed.username is not None or parsed.password is not None:
        raise STTSecurityError("STT endpoint must not contain userinfo")
    if parsed.fragment:
        raise STTSecurityError("STT endpoint must not contain a fragment")
    if not (1 <= port <= 65535):
        raise STTSecurityError("STT endpoint port out of range")

    host = parsed.hostname
    if not host:
        raise STTSecurityError("STT endpoint has no host")
    if host.endswith("."):
        raise STTSecurityError("trailing-dot hostnames are not allowed")
    host = host.lower()

    if "%" in host:
        raise STTSecurityError("IPv6 zone identifiers are not allowed")

    literal = _parse_ip_literal(host)
    if literal is not None:
        if not allow_private_endpoint and not _is_public_ip(literal):
            raise STTSecurityError("private or non-public STT endpoint IP is not allowed")
        resolved_ips: tuple[str, ...] = (str(literal),)
        host_header = (
            f"[{literal.compressed}]"
            if isinstance(literal, ipaddress.IPv6Address)
            else str(literal)
        )
    else:
        if len(host) > 253 or not all(
            _HOST_LABEL_RE.fullmatch(label) for label in host.split(".")
        ):
            raise STTSecurityError("invalid STT endpoint hostname")
        # Block non-standard numeric IP forms like 2130706433 or 127.1.
        if not any(ch.isalpha() for ch in host):
            raise STTSecurityError("numeric-only non-IP hostnames are not allowed")
        if not allow_private_endpoint and (
            host == "localhost" or host.endswith(_PRIVATE_HOST_SUFFIXES)
        ):
            raise STTSecurityError("local/private STT endpoint hostnames are not allowed")

        if resolve_dns:
            resolve = resolver or _default_resolver
            try:
                answers = list(resolve(host, port))
            except (OSError, TypeError, ValueError) as exc:
                raise STTSecurityError("STT endpoint host could not be resolved") from exc
            if not answers:
                raise STTSecurityError("STT endpoint host resolved to no addresses")
            ips: list[str] = []
            for answer in answers:
                try:
                    raw_ip = str(answer[4][0]).split("%", 1)[0]
                    addr = ipaddress.ip_address(raw_ip)
                except (IndexError, TypeError, ValueError) as exc:
                    raise STTSecurityError("invalid DNS answer for STT endpoint") from exc
                if not allow_private_endpoint and not _is_public_ip(addr):
                    raise STTSecurityError(
                        "STT endpoint resolves to a private or non-public IP"
                    )
                ip_text = str(addr)
                if ip_text not in ips:
                    ips.append(ip_text)
            resolved_ips = tuple(ips)
        else:
            resolved_ips = ()
        host_header = host

    if port != 443:
        host_header = f"{host_header}:{port}"

    path = parsed.path or "/"
    request_target = f"{path}?{parsed.query}" if parsed.query else path
    return ValidatedEndpoint(
        scheme="https",
        host=host,
        port=port,
        request_target=request_target,
        resolved_ips=resolved_ips,
        host_header=host_header,
    )


def validate_stt_config(cfg: STTConfig) -> None:
    """Statically validate an ``STTConfig`` (offline, no DNS lookup).

    Raises :class:`STTConfigError` when an enabled configuration is unsafe or invalid.
    """
    if not isinstance(cfg, STTConfig):
        raise STTConfigError("cfg must be an STTConfig instance")
    if not isinstance(cfg.enabled, bool):
        raise STTConfigError("stt.enabled must be a boolean")
    if not cfg.enabled:
        return

    if not isinstance(cfg.allow_private_endpoint, bool):
        raise STTConfigError("stt.allow_private_endpoint must be a boolean")
    if (
        isinstance(cfg.timeout_sec, bool)
        or not isinstance(cfg.timeout_sec, (int, float))
        or not math.isfinite(float(cfg.timeout_sec))
        or not (0 < float(cfg.timeout_sec) <= MAX_ALLOWED_TIMEOUT_SEC)
    ):
        raise STTConfigError(
            f"stt.timeout_sec must be between 0 and {MAX_ALLOWED_TIMEOUT_SEC:g}"
        )
    if (
        isinstance(cfg.max_bytes, bool)
        or not isinstance(cfg.max_bytes, int)
        or not (0 < cfg.max_bytes <= MAX_ALLOWED_AUDIO_BYTES)
    ):
        raise STTConfigError(
            f"stt.max_bytes must be an integer between 1 and {MAX_ALLOWED_AUDIO_BYTES}"
        )
    if (
        isinstance(cfg.max_transcript_chars, bool)
        or not isinstance(cfg.max_transcript_chars, int)
        or not (0 < cfg.max_transcript_chars <= MAX_ALLOWED_TRANSCRIPT_CHARS)
    ):
        raise STTConfigError(
            "stt.max_transcript_chars must be an integer between 1 and "
            f"{MAX_ALLOWED_TRANSCRIPT_CHARS}"
        )

    provider = str(cfg.provider or "").strip().lower()
    if provider not in VALID_PROVIDERS:
        raise STTConfigError(
            f"unsupported stt.provider {cfg.provider!r}; expected one of "
            f"{', '.join(sorted(VALID_PROVIDERS))}"
        )

    if provider == "openai_compatible":
        try:
            validate_stt_endpoint(
                cfg.endpoint,
                allow_private_endpoint=cfg.allow_private_endpoint,
                resolve_dns=False,
            )
        except STTSecurityError as exc:
            raise STTConfigError(str(exc)) from exc

        api_key_env = str(cfg.api_key_env or "").strip()
        if api_key_env:
            if not _ENV_NAME_RE.fullmatch(api_key_env):
                raise STTConfigError(
                    "stt.api_key_env must be a valid environment variable name"
                )
        elif not cfg.allow_private_endpoint:
            raise STTConfigError(
                "stt.api_key_env is required for public openai_compatible endpoints"
            )

        model = str(cfg.model or "").strip()
        if not model or len(model) > 128 or any(ord(ch) < 32 or ord(ch) == 127 for ch in model):
            raise STTConfigError("stt.model must be a non-empty printable string")

        if cfg.language is not None:
            lang = str(cfg.language).strip()
            if lang and not _LANGUAGE_RE.fullmatch(lang):
                raise STTConfigError("stt.language must be a valid language tag")

    elif provider == "local_cmd":
        if not isinstance(cfg.command, tuple) or not cfg.command:
            raise STTConfigError("stt.command must be a non-empty argv list")
        if any(not isinstance(arg, str) or not arg or "\x00" in arg for arg in cfg.command):
            raise STTConfigError("stt.command elements must be non-empty strings without NUL")
        if FILE_PLACEHOLDER in cfg.command[0]:
            raise STTConfigError("stt.command[0] must be the executable, not {file}")
        if not any(arg == FILE_PLACEHOLDER for arg in cfg.command):
            raise STTConfigError("stt.command must include {file} as a standalone argv element")
        if any(FILE_PLACEHOLDER in arg and arg != FILE_PLACEHOLDER for arg in cfg.command):
            raise STTConfigError(
                "stt.command must pass {file} as a single standalone argv element"
            )


class _PinnedHTTPSConnection(http.client.HTTPSConnection):
    """HTTPSConnection pinned to a pre-validated IP with SNI/hostname verification."""

    def __init__(
        self,
        host: str,
        port: int,
        resolved_ip: str,
        *,
        timeout: float,
        context: ssl.SSLContext,
    ) -> None:
        super().__init__(host, port=port, timeout=timeout, context=context)
        self._resolved_ip = resolved_ip
        self._sni_host = host

    def connect(self) -> None:
        raw_sock = socket.create_connection((self._resolved_ip, self.port), self.timeout)
        try:
            self.sock = self._context.wrap_socket(raw_sock, server_hostname=self._sni_host)
        except BaseException:
            raw_sock.close()
            raise


def _make_https_connection(
    host: str,
    port: int,
    resolved_ip: str,
    *,
    timeout: float,
    context: ssl.SSLContext,
) -> http.client.HTTPSConnection:
    return _PinnedHTTPSConnection(
        host,
        port,
        resolved_ip,
        timeout=timeout,
        context=context,
    )


def _sanitize_upload_filename(name: str) -> str:
    base = Path(str(name or "")).name
    cleaned = _SAFE_FILENAME_RE.sub("_", base).strip("._")
    if not cleaned:
        return "audio.ogg"
    return cleaned[:96]


def _guess_audio_mime(path: Path) -> str:
    ext = path.suffix.lower()
    if ext in _AUDIO_MIME_BY_EXT:
        return _AUDIO_MIME_BY_EXT[ext]
    guessed, _ = mimetypes.guess_type(path.name)
    if guessed and (guessed.startswith("audio/") or guessed.startswith("video/")):
        return guessed
    return "application/octet-stream"


def _encode_multipart_form(
    *,
    audio_bytes: bytes,
    filename: str,
    mime_type: str,
    model: str,
    language: str | None = None,
) -> tuple[bytes, str]:
    """Encode an OpenAI-compatible ``multipart/form-data`` audio transcription payload."""
    boundary = f"----MuseSTTBoundary{secrets.token_hex(16)}"
    b_boundary = boundary.encode("ascii")
    safe_name = _sanitize_upload_filename(filename)
    safe_mime = mime_type if all(32 <= ord(c) < 127 for c in mime_type) else "application/octet-stream"

    parts: list[bytes] = []

    def add_field(name: str, value: str) -> None:
        parts.append(
            b"--"
            + b_boundary
            + b"\r\n"
            + f'Content-Disposition: form-data; name="{name}"\r\n\r\n'.encode("utf-8")
            + value.encode("utf-8")
            + b"\r\n"
        )

    add_field("model", model)
    add_field("response_format", "json")
    if language:
        add_field("language", language)

    parts.append(
        b"--"
        + b_boundary
        + b"\r\n"
        + f'Content-Disposition: form-data; name="file"; filename="{safe_name}"\r\n'.encode(
            "ascii"
        )
        + f"Content-Type: {safe_mime}\r\n\r\n".encode("ascii")
        + audio_bytes
        + b"\r\n"
        + b"--"
        + b_boundary
        + b"--\r\n"
    )
    return b"".join(parts), f"multipart/form-data; boundary={boundary}"


def _read_audio_file_safely(path: Path, max_bytes: int) -> bytes:
    """Open and read a regular audio file without following symlinks or blocking on FIFOs."""
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        fd = os.open(os.fspath(path), flags)
    except OSError as exc:
        raise STTSecurityError("audio_open_failed") from exc

    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise STTSecurityError("audio_not_regular_file")
        if st.st_size <= 0:
            raise STTSecurityError("audio_empty")
        if st.st_size > max_bytes:
            raise STTSecurityError("audio_too_large")
        with os.fdopen(fd, "rb") as fh:
            fd = -1  # Ownership transferred to fh
            data = fh.read(max_bytes + 1)
    finally:
        if fd >= 0:
            os.close(fd)

    if not data:
        raise STTSecurityError("audio_empty")
    if len(data) > max_bytes:
        raise STTSecurityError("audio_too_large")
    return data


def _validate_local_audio_path(path: Path, max_bytes: int) -> Path:
    """Validate a local regular audio file for ``local_cmd`` without following symlinks."""
    try:
        st = path.lstat()
    except OSError as exc:
        raise STTSecurityError("audio_stat_failed") from exc
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
        raise STTSecurityError("audio_not_regular_file")
    if st.st_size <= 0:
        raise STTSecurityError("audio_empty")
    if st.st_size > max_bytes:
        raise STTSecurityError("audio_too_large")
    resolved = path.resolve(strict=True)
    # Re-verify resolved target still points to the same regular inode.
    st_resolved = resolved.lstat()
    if (
        not stat.S_ISREG(st_resolved.st_mode)
        or st_resolved.st_ino != st.st_ino
        or st_resolved.st_dev != st.st_dev
    ):
        raise STTSecurityError("audio_path_changed")
    return resolved


def sanitize_transcript(raw: str | None, max_chars: int = DEFAULT_MAX_TRANSCRIPT_CHARS) -> str | None:
    """Normalize control characters, trim whitespace, and cap transcript length."""
    if not isinstance(raw, str):
        return None
    normalized = raw.replace("\r\n", "\n").replace("\r", "\n")
    cleaned_chars: list[str] = []
    for ch in normalized:
        code = ord(ch)
        if ch in ("\n", "\t"):
            cleaned_chars.append(ch)
        elif code < 32 or 127 <= code <= 159:
            continue
        else:
            cleaned_chars.append(ch)
    cleaned = "".join(cleaned_chars).strip()
    if not cleaned:
        return None
    if len(cleaned) > max_chars:
        cleaned = cleaned[:max_chars].rstrip()
    return cleaned or None


def _read_api_key(cfg: STTConfig) -> str | None:
    env_name = cfg.api_key_env.strip()
    if not env_name:
        if cfg.allow_private_endpoint:
            return None
        raise _STTProviderError("missing_api_key_env")
    value = os.environ.get(env_name, "").strip()
    if not value:
        raise _STTProviderError("missing_api_key")
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in value):
        raise _STTProviderError("invalid_api_key")
    return value


def _parse_openai_response(raw: bytes, content_type: str) -> str:
    text_body = raw.decode("utf-8", errors="replace")
    ct_main = content_type.split(";", 1)[0].strip().lower()
    if ct_main == "text/plain":
        return text_body
    try:
        payload = json.loads(text_body)
    except (ValueError, RecursionError) as exc:
        raise _STTProviderError("invalid_json_response") from exc
    if not isinstance(payload, dict) or not isinstance(payload.get("text"), str):
        raise _STTProviderError("unexpected_response_shape")
    return payload["text"]


def _transcribe_openai_sync(path: Path, cfg: STTConfig) -> str | None:
    validated = validate_stt_endpoint(
        cfg.endpoint,
        allow_private_endpoint=cfg.allow_private_endpoint,
        resolve_dns=True,
    )
    api_key = _read_api_key(cfg)
    audio_bytes = _read_audio_file_safely(path, cfg.max_bytes)
    body, content_type = _encode_multipart_form(
        audio_bytes=audio_bytes,
        filename=path.name,
        mime_type=_guess_audio_mime(path),
        model=cfg.model.strip(),
        language=cfg.language.strip() if cfg.language else None,
    )

    headers = {
        "Host": validated.host_header,
        "Content-Type": content_type,
        "Content-Length": str(len(body)),
        "Accept": "application/json",
        "User-Agent": "telegram-muse-bridge-stt/1.0",
        "Connection": "close",
    }
    if api_key is not None:
        headers["Authorization"] = f"Bearer {api_key}"

    ssl_context = _create_ssl_context()
    deadline = time.monotonic() + float(cfg.timeout_sec)
    last_os_error: OSError | None = None
    total_ips = len(validated.resolved_ips)

    for idx, resolved_ip in enumerate(validated.resolved_ips):
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise _STTProviderError("timeout")
        # Split ONLY the TCP/TLS connect timeout across multiple resolved IPs so
        # a blackholed IPv6 address cannot consume the entire timeout before IPv4
        # fallback runs, while preserving the full remaining budget for POST upload
        # and transcription once connected.
        ips_left = max(1, total_ips - idx)
        connect_timeout = (
            min(remaining, max(1.0, min(5.0, remaining / ips_left)))
            if ips_left > 1
            else remaining
        )
        conn = _make_https_connection(
            validated.host,
            validated.port,
            resolved_ip,
            timeout=connect_timeout,
            context=ssl_context,
        )
        post_started = False
        try:
            connect_fn = getattr(conn, "connect", None)
            if callable(connect_fn):
                connect_fn()
                io_remaining = max(0.5, deadline - time.monotonic())
                conn.timeout = io_remaining
                sock_obj = getattr(conn, "sock", None)
                if sock_obj is not None and hasattr(sock_obj, "settimeout"):
                    sock_obj.settimeout(io_remaining)
                # Once TCP+TLS connect succeeded and POST is about to be sent,
                # never switch IP and re-upload audio (prevents duplicate billing).
                post_started = True
            conn.request("POST", validated.request_target, body=body, headers=headers)
            post_started = True
            resp = conn.getresponse()
            status = int(resp.status)
            if 300 <= status < 400:
                raise _STTProviderError(f"redirect_rejected:{status}")
            if not (200 <= status < 300):
                raise _STTProviderError(f"http_status:{status}")
            raw = resp.read(MAX_HTTP_RESPONSE_BYTES + 1)
            if len(raw) > MAX_HTTP_RESPONSE_BYTES:
                raise _STTProviderError("response_too_large")
            resp_ct = str(resp.getheader("Content-Type") or "")
            raw_text = _parse_openai_response(raw, resp_ct)
            return sanitize_transcript(raw_text, cfg.max_transcript_chars)
        except ssl.SSLCertVerificationError:
            raise
        except OSError as exc:
            last_os_error = exc
            if not post_started and idx + 1 < total_ips:
                continue
            raise
        finally:
            try:
                conn.close()
            except Exception:
                pass

    if last_os_error is not None:
        raise last_os_error
    raise _STTProviderError("no_resolved_ip")


async def _read_stream_bounded(
    stream: asyncio.StreamReader | None,
    max_bytes: int,
) -> bytes:
    """Read up to ``max_bytes`` from a subprocess stream while draining any excess."""
    if stream is None:
        return b""
    kept = bytearray()
    chunk_size = 8192
    while True:
        chunk = await stream.read(chunk_size)
        if not chunk:
            break
        remaining = max_bytes - len(kept)
        if remaining > 0:
            kept.extend(chunk[:remaining])
    return bytes(kept)


async def _transcribe_local_cmd(path: Path, cfg: STTConfig) -> str | None:
    resolved_path = _validate_local_audio_path(path, cfg.max_bytes)
    argv = [
        str(resolved_path) if arg == FILE_PLACEHOLDER else arg
        for arg in cfg.command
    ]

    proc = await asyncio.create_subprocess_exec(
        *argv,
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )

    max_stdout_bytes = max(cfg.max_transcript_chars * 4 + 4096, 65_536)

    async def _collect() -> tuple[bytes, int]:
        stdout_task = asyncio.create_task(_read_stream_bounded(proc.stdout, max_stdout_bytes))
        stderr_task = asyncio.create_task(
            _read_stream_bounded(proc.stderr, MAX_SUBPROCESS_STDERR_BYTES)
        )
        try:
            stdout_data, _ = await asyncio.gather(stdout_task, stderr_task)
            rc = await proc.wait()
            return stdout_data, rc
        except BaseException:
            for task in (stdout_task, stderr_task):
                if not task.done():
                    task.cancel()
            await asyncio.gather(stdout_task, stderr_task, return_exceptions=True)
            raise

    try:
        stdout_bytes, returncode = await asyncio.wait_for(
            _collect(),
            timeout=float(cfg.timeout_sec),
        )
    except asyncio.TimeoutError as exc:
        await _terminate_process(proc)
        raise _STTProviderError("local_cmd_timeout") from exc
    except BaseException:
        await _terminate_process(proc)
        raise

    if returncode != 0:
        raise _STTProviderError(f"local_cmd_exit:{returncode}")

    decoded = stdout_bytes.decode("utf-8", errors="replace")
    return sanitize_transcript(decoded, cfg.max_transcript_chars)


async def _terminate_process(proc: asyncio.subprocess.Process) -> None:
    if proc.returncode is not None:
        return
    try:
        proc.kill()
    except ProcessLookupError:
        return
    except OSError:
        return
    try:
        await asyncio.wait_for(proc.wait(), timeout=2.0)
    except Exception:
        pass


MAX_CONCURRENT_STT = 4
_STT_SEMAPHORE_BY_LOOP: "weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Semaphore]" = (
    weakref.WeakKeyDictionary()
)
_STT_EXECUTOR: concurrent.futures.ThreadPoolExecutor | None = None


def _get_stt_semaphore() -> asyncio.Semaphore:
    loop = asyncio.get_running_loop()
    sem = _STT_SEMAPHORE_BY_LOOP.get(loop)
    if sem is None:
        sem = asyncio.Semaphore(MAX_CONCURRENT_STT)
        _STT_SEMAPHORE_BY_LOOP[loop] = sem
    return sem


def _get_stt_executor() -> concurrent.futures.ThreadPoolExecutor:
    global _STT_EXECUTOR
    if _STT_EXECUTOR is None:
        _STT_EXECUTOR = concurrent.futures.ThreadPoolExecutor(
            max_workers=MAX_CONCURRENT_STT,
            thread_name_prefix="muse-stt",
        )
    return _STT_EXECUTOR


async def transcribe_audio(path: Path, cfg: STTConfig) -> str | None:
    """Transcribe ``path`` using the opt-in STT configuration ``cfg``.

    Returns a sanitized, trimmed transcript (at most ``cfg.max_transcript_chars``
    characters), or ``None`` if STT is disabled or transcription fails.
    Logs only sanitized error classes and status/reason codes — never API keys,
    response bodies, subprocess output, or raw audio.
    """
    if not isinstance(cfg, STTConfig) or not cfg.enabled:
        return None

    try:
        validate_stt_config(cfg)
    except STTConfigError:
        log.warning("STT skipped: invalid configuration (STTConfigError)")
        return None

    audio_path = Path(path)
    provider = cfg.provider.strip().lower()
    sem = _get_stt_semaphore()

    try:
        async with sem:
            if provider == "openai_compatible":
                loop = asyncio.get_running_loop()
                return await asyncio.wait_for(
                    loop.run_in_executor(
                        _get_stt_executor(), _transcribe_openai_sync, audio_path, cfg
                    ),
                    timeout=float(cfg.timeout_sec) + 2.0,
                )
            if provider == "local_cmd":
                return await _transcribe_local_cmd(audio_path, cfg)
            return None
    except asyncio.CancelledError:
        raise
    except _STTProviderError as exc:
        log.warning("STT provider=%s failed (%s)", provider, exc.reason)
        return None
    except STTSecurityError as exc:
        # STTSecurityError messages are static reason strings from this module.
        log.warning("STT provider=%s blocked by security policy (%s)", provider, type(exc).__name__)
        return None
    except asyncio.TimeoutError:
        log.warning("STT provider=%s failed (TimeoutError)", provider)
        return None
    except Exception as exc:
        log.warning("STT provider=%s failed (%s)", provider, type(exc).__name__)
        return None
