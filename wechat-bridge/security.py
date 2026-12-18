"""URL, secret-redaction, and durable private-storage primitives."""

from __future__ import annotations

import base64
import ipaddress
import json
import logging
import os
import re
import socket
import stat
import tempfile
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping
from urllib.parse import urlsplit

from .models import Credentials

DEFAULT_ALLOWED_HOSTS = frozenset({"ilinkai.weixin.qq.com"})
DEFAULT_QR_IMAGE_ALLOWED_HOSTS = frozenset({"ilinkai.weixin.qq.com", "liteapp.weixin.qq.com"})
_FAKE_IP_NETWORK = ipaddress.ip_network("198.18.0.0/15")
_HOST_LABEL = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$")
Resolver = Callable[[str, int], Iterable[tuple[Any, ...]]]


class SecurityError(ValueError):
    pass


def _default_resolver(host: str, port: int) -> Iterable[tuple[Any, ...]]:
    return socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)


def resolve_public_addresses(
    host: str,
    port: int = 443,
    *,
    resolver: Resolver | None = None,
    allow_fake_ip_dns: bool = False,
) -> list[str]:
    resolve = resolver or _default_resolver
    try:
        answers = list(resolve(host, port))
    except (OSError, TypeError, ValueError) as exc:
        raise SecurityError("service host could not be resolved") from exc
    if not answers:
        raise SecurityError("service host has no addresses")
    addresses: list[str] = []
    for answer in answers:
        try:
            address = ipaddress.ip_address(str(answer[4][0]).split("%", 1)[0])
        except (IndexError, TypeError, ValueError) as exc:
            raise SecurityError("invalid DNS answer") from exc
        if not address.is_global:
            if not (
                allow_fake_ip_dns
                and isinstance(address, ipaddress.IPv4Address)
                and address in _FAKE_IP_NETWORK
            ):
                raise SecurityError("service host resolves to a non-public IP")
        text = str(address)
        if text not in addresses:
            addresses.append(text)
    return addresses


def validate_service_url(
    url: str,
    *,
    allowed_hosts: Iterable[str] = DEFAULT_ALLOWED_HOSTS,
    resolver: Resolver | None = None,
    require_path_root: bool = False,
    allow_query: bool = False,
    allow_fake_ip_dns: bool = False,
    resolve_dns: bool = True,
) -> str:
    """Validate a service URL before every request.

    Only HTTPS, an explicit host allowlist, standard TLS port, public DNS
    answers, and no userinfo/fragment are accepted.  ``require_path_root`` is
    used for server-issued redirect hosts, which must not smuggle a path.
    """

    if not isinstance(url, str) or len(url) > 2048 or any(ord(c) < 32 for c in url):
        raise SecurityError("invalid service URL")
    try:
        parsed = urlsplit(url)
        port = parsed.port
    except ValueError as exc:
        raise SecurityError("invalid service URL") from exc
    if parsed.scheme.lower() != "https":
        raise SecurityError("service URL must use HTTPS")
    if parsed.username is not None or parsed.password is not None:
        raise SecurityError("userinfo is not allowed")
    if parsed.fragment:
        raise SecurityError("fragments are not allowed")
    if port not in (None, 443):
        raise SecurityError("non-standard service port is not allowed")
    if parsed.query and not allow_query:
        # Base URLs never need a query. Endpoint query strings are appended only
        # after this validation by ILinkClient.
        raise SecurityError("service base URL must not contain a query")
    host = parsed.hostname
    if not host:
        raise SecurityError("service URL has no host")
    if host.endswith("."):
        raise SecurityError("trailing-dot service hostnames are not allowed")
    host = host.lower()
    if len(host) > 253 or not all(_HOST_LABEL.fullmatch(x) for x in host.split(".")):
        raise SecurityError("invalid service hostname")
    allowed = {str(item).rstrip(".").lower() for item in allowed_hosts}
    if host not in allowed:
        raise SecurityError("service host is not allowlisted")
    if require_path_root and parsed.path not in ("", "/"):
        raise SecurityError("redirect host must not include a path")
    if host == "localhost" or host.endswith((".localhost", ".local", ".internal", ".arpa")):
        raise SecurityError("reserved local service hostname is not allowed")
    try:
        literal = ipaddress.ip_address(host)
    except ValueError:
        literal = None
    if literal is not None and (not literal.is_global or literal.is_multicast):
        raise SecurityError("non-public IP is not allowed")
    # Reject unusual numeric host forms even if they somehow appear in an
    # injected test allowlist (127.1, 2130706433, 0x7f000001, ...).
    if literal is None and not any(c.isalpha() for c in host):
        raise SecurityError("numeric service hosts are not allowed")
    if resolve_dns:
        resolve_public_addresses(
            host, 443, resolver=resolver, allow_fake_ip_dns=allow_fake_ip_dns
        )
    return url


def validate_redirect_host(
    redirect_host: str,
    *,
    allowed_hosts: Iterable[str] = DEFAULT_ALLOWED_HOSTS,
    resolver: Resolver | None = None,
    allow_fake_ip_dns: bool = False,
) -> str:
    """Accept only a bare HTTPS redirect hostname from the exact allowlist."""

    if not isinstance(redirect_host, str) or not redirect_host or len(redirect_host) > 253:
        raise SecurityError("invalid redirect host")
    if redirect_host != redirect_host.strip():
        raise SecurityError("invalid redirect host")
    if any(c in redirect_host for c in "/:@?#\\[]"):
        raise SecurityError("redirect_host must be a bare hostname")
    # A colon above rejects explicit ports, including malformed/empty ports.
    base = f"https://{redirect_host}"
    return validate_service_url(
        base,
        allowed_hosts=allowed_hosts,
        resolver=resolver,
        require_path_root=True,
        allow_fake_ip_dns=allow_fake_ip_dns,
    )


def safe_url_for_log(url: str) -> str:
    """Strip query, fragment, userinfo; retain only scheme/host/port/path."""

    try:
        parsed = urlsplit(url)
        host = parsed.hostname or ""
        if ":" in host and not host.startswith("["):
            host = f"[{host}]"
        port = f":{parsed.port}" if parsed.port is not None else ""
        return f"{parsed.scheme}://{host}{port}{parsed.path or ''}"
    except (ValueError, TypeError):
        return "<invalid-url>"


_SECRET_ASSIGNMENTS = (
    re.compile(r"(?i)(authorization\s*[:=]\s*)(bearer\s+)?[^\s,;]+"),
    re.compile(r"(?i)((?:bot_)?token\s*[\"']?\s*[:=]\s*[\"']?)[^\s,;\"'}]+"),
    re.compile(r"(?i)((?:context_token|typing_ticket|verify_code|pin|aeskey)\s*[\"']?\s*[:=]\s*[\"']?)[^\s,;\"'}]+"),
    re.compile(r"(?i)([?&](?:qrcode|verify_code|token|signature|sig)=)[^&\s]+"),
)
_BEARER = re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._~+/=-]+")


def redact_text(text: str, secrets: Iterable[str] = ()) -> str:
    cleaned = str(text)
    for secret in secrets:
        if secret:
            cleaned = cleaned.replace(secret, "***")
            try:
                encoded = base64.urlsafe_b64encode(secret.encode()).decode().rstrip("=")
            except Exception:
                encoded = ""
            if encoded:
                cleaned = cleaned.replace(encoded, "***")
    cleaned = _BEARER.sub("Bearer ***", cleaned)
    for pattern in _SECRET_ASSIGNMENTS:
        cleaned = pattern.sub(lambda m: f"{m.group(1)}***", cleaned)
    return cleaned


class RedactingFilter(logging.Filter):
    """Defence in depth for application logs (never log request objects)."""

    def __init__(self, secrets: Iterable[str] = ()) -> None:
        super().__init__()
        self.secrets = tuple(secret for secret in secrets if secret)

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            message = record.getMessage()
            record.msg = redact_text(message, self.secrets)
            record.args = ()
        except Exception:
            record.msg = "<redacted log message>"
            record.args = ()
        return True


def ensure_private_directory(path: str | os.PathLike[str]) -> Path:
    directory = Path(path)
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    try:
        directory.chmod(0o700)
    except OSError:
        # Windows chmod cannot represent POSIX directory modes.
        pass
    return directory


def atomic_write_json(
    path: str | os.PathLike[str],
    value: Mapping[str, Any] | list[Any],
    *,
    private: bool = True,
) -> None:
    """Write JSON via same-directory temp file, fsync, and atomic replace."""

    destination = Path(path)
    if destination.is_symlink() or destination.parent.is_symlink():
        raise SecurityError("refusing to write private JSON through a symlink")
    ensure_private_directory(destination.parent)
    payload = json.dumps(value, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
    fd, temporary = tempfile.mkstemp(prefix=f".{destination.name}.", dir=destination.parent)
    try:
        if private:
            os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            fd = -1
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, destination)
        if private:
            try:
                destination.chmod(0o600)
            except OSError:
                pass
        _fsync_directory(destination.parent)
    finally:
        if fd >= 0:
            os.close(fd)
        try:
            os.unlink(temporary)
        except FileNotFoundError:
            pass


def _fsync_directory(path: Path) -> None:
    if os.name == "nt":
        return
    try:
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
    except OSError:
        return
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def read_private_json(path: str | os.PathLike[str]) -> Any | None:
    target = Path(path)
    if target.is_symlink():
        raise SecurityError("refusing to read private JSON through a symlink")
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(target, flags)
    except FileNotFoundError:
        return None
    except OSError as exc:
        if target.is_symlink():
            raise SecurityError("refusing to read private JSON through a symlink") from exc
        raise
    with os.fdopen(fd, "r", encoding="utf-8") as handle:
        st = os.fstat(handle.fileno())
        if not stat.S_ISREG(st.st_mode):
            raise SecurityError("private JSON path must be a regular file")
        if os.name == "posix" and (stat.S_IMODE(st.st_mode) & 0o077):
            raise SecurityError("private JSON file permissions are too broad")
        return json.load(handle)


class CredentialStore:
    """Single-account credentials with private atomic persistence."""

    def __init__(self, state_dir: str | os.PathLike[str]) -> None:
        self.state_dir = ensure_private_directory(state_dir)
        self.path = self.state_dir / "credentials.json"

    def load(self) -> Credentials | None:
        value = read_private_json(self.path)
        if value is None:
            return None
        if not isinstance(value, Mapping):
            raise ValueError("credential file must contain an object")
        return Credentials.from_dict(value)

    def save(self, credentials: Credentials) -> None:
        atomic_write_json(self.path, credentials.to_dict())

    def clear(self) -> None:
        try:
            self.path.unlink()
            _fsync_directory(self.state_dir)
        except FileNotFoundError:
            pass
