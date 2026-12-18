"""Private, verified artifact ingestion and delivery pipeline for Muse media.

Implements the artifact security model from ``docs/MUSE_BROWSER_ARCHITECTURE.md``:

- Pure-stdlib magic-byte and image-header verification (PNG, JPEG, WebP).
- Strict byte-size, dimension, and pixel-count caps (decompression-bomb defense).
- Path-safe per-account private storage (``0700`` dirs / ``0600`` files by default,
  or ``0750`` / ``0640`` with an explicit POSIX group).
- Per-account and global disk quotas enforced before atomic commit.
- Symlink-free ``O_NOFOLLOW`` reads with SHA-256 verification before upload.
- Bounded expiry cleanup without following symlinks.
"""

from __future__ import annotations

import hashlib
import os
import re
import shutil
import stat
import struct
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterable

DEFAULT_MAX_ARTIFACT_BYTES = 10 * 1024 * 1024       # 10 MiB (Telegram sendPhoto limit)
DEFAULT_MAX_IMAGE_DIMENSION = 8192
DEFAULT_MAX_IMAGE_PIXELS = 33_554_432               # ~33 MP
DEFAULT_ARTIFACT_TTL_SEC = 3600                     # 1 hour
DEFAULT_ACCOUNT_QUOTA_BYTES = 100 * 1024 * 1024     # 100 MiB per account
DEFAULT_GLOBAL_QUOTA_BYTES = 512 * 1024 * 1024      # 512 MiB total

_SAFE_ID_RE = re.compile(r"[^A-Za-z0-9._-]+")
_PNG_SIG = b"\x89PNG\r\n\x1a\n"
_JPEG_SOF_MARKERS = frozenset(
    {
        0xC0, 0xC1, 0xC2, 0xC3,
        0xC5, 0xC6, 0xC7,
        0xC9, 0xCA, 0xCB,
        0xCD, 0xCE, 0xCF,
    }
)


class ArtifactError(ValueError):
    """Raised when an artifact violates format, size, quota, or path safety rules."""


@dataclass(frozen=True)
class ImageMeta:
    mime: str
    extension: str
    width: int
    height: int


@dataclass(frozen=True)
class ArtifactRecord:
    account: str
    channel: str
    turn_id: str
    session_id: str | None
    native_artifact_id: str
    kind: str
    private_path: Path
    sha256: str
    mime: str
    byte_size: int
    width: int
    height: int
    created_at: float
    expires_at: float

    def as_metadata(self) -> dict[str, Any]:
        """Sanitized metadata safe for SQLite / structured logs."""
        return {
            "account": self.account,
            "channel": self.channel,
            "turn_id": self.turn_id,
            "session_id": self.session_id,
            "native_artifact_id": self.native_artifact_id,
            "kind": self.kind,
            "sha256": self.sha256,
            "mime": self.mime,
            "byte_size": self.byte_size,
            "width": self.width,
            "height": self.height,
            "created_at": self.created_at,
            "expires_at": self.expires_at,
        }


def _safe_segment(raw: str, *, field_name: str, max_len: int = 96) -> str:
    value = str(raw or "").strip()
    if (
        not value
        or value in (".", "..")
        or "/" in value
        or "\\" in value
        or "\x00" in value
        or ".." in value
    ):
        raise ArtifactError(f"unsafe {field_name}")
    cleaned = _SAFE_ID_RE.sub("_", value).strip("._-")
    if not cleaned:
        # Preserve determinism for non-ASCII account names (e.g. "example-cjk-account")
        cleaned = "id_" + hashlib.sha256(value.encode("utf-8")).hexdigest()[:16]
    elif cleaned != value:
        # Avoid collisions when stripping non-ASCII characters (e.g. "账号1" vs "测试1")
        suffix = "_" + hashlib.sha256(value.encode("utf-8")).hexdigest()[:12]
        cleaned = cleaned[: max(1, max_len - len(suffix))] + suffix
    return cleaned[:max_len]


def _parse_png_dimensions(data: bytes) -> tuple[int, int]:
    if len(data) < 24 or data[:8] != _PNG_SIG:
        raise ArtifactError("invalid PNG signature")
    chunk_len, chunk_type = struct.unpack(">I4s", data[8:16])
    if chunk_type != b"IHDR" or chunk_len < 8:
        raise ArtifactError("missing PNG IHDR chunk")
    width, height = struct.unpack(">II", data[16:24])
    return width, height


def _parse_jpeg_dimensions(data: bytes) -> tuple[int, int]:
    if len(data) < 4 or data[:3] != b"\xff\xd8\xff":
        raise ArtifactError("invalid JPEG signature")
    idx = 2
    n = len(data)
    while idx < n:
        while idx < n and data[idx] == 0xFF:
            idx += 1
        if idx >= n:
            break
        marker = data[idx]
        idx += 1
        if marker in (0xD8, 0xD9, 0x01) or (0xD0 <= marker <= 0xD7):
            continue
        if idx + 2 > n:
            break
        seg_len = struct.unpack(">H", data[idx : idx + 2])[0]
        if seg_len < 2 or idx + seg_len > n:
            raise ArtifactError("truncated JPEG segment")
        if marker in _JPEG_SOF_MARKERS:
            if seg_len < 7:
                raise ArtifactError("truncated JPEG SOF segment")
            height, width = struct.unpack(">HH", data[idx + 3 : idx + 7])
            return width, height
        idx += seg_len
    raise ArtifactError("JPEG missing SOF dimensions")


def _parse_webp_dimensions(data: bytes) -> tuple[int, int]:
    if len(data) < 30 or data[:4] != b"RIFF" or data[8:12] != b"WEBP":
        raise ArtifactError("invalid WebP signature")
    chunk = data[12:16]
    if chunk == b"VP8X":
        width = 1 + int.from_bytes(data[24:27], "little")
        height = 1 + int.from_bytes(data[27:30], "little")
        return width, height
    if chunk == b"VP8 " and len(data) >= 30:
        if data[23:26] != b"\x9d\x01\x2a":
            raise ArtifactError("invalid VP8 frame header")
        raw_w, raw_h = struct.unpack("<HH", data[26:30])
        return raw_w & 0x3FFF, raw_h & 0x3FFF
    if chunk == b"VP8L" and len(data) >= 25:
        if data[20] != 0x2F:
            raise ArtifactError("invalid VP8L header")
        bits = struct.unpack("<I", data[21:25])[0]
        width = (bits & 0x3FFF) + 1
        height = ((bits >> 14) & 0x3FFF) + 1
        return width, height
    raise ArtifactError("unsupported WebP chunk")


def inspect_image_bytes(
    data: bytes,
    *,
    max_bytes: int = DEFAULT_MAX_ARTIFACT_BYTES,
    max_dimension: int = DEFAULT_MAX_IMAGE_DIMENSION,
    max_pixels: int = DEFAULT_MAX_IMAGE_PIXELS,
) -> ImageMeta:
    """Verify image magic bytes, dimensions, and resource limits without PIL."""
    if not isinstance(data, (bytes, bytearray)) or not data:
        raise ArtifactError("empty artifact payload")
    if len(data) > max_bytes:
        raise ArtifactError(f"artifact exceeds byte limit ({len(data)} > {max_bytes})")

    raw = bytes(data)
    if raw.startswith(_PNG_SIG):
        width, height = _parse_png_dimensions(raw)
        mime, ext = "image/png", ".png"
    elif raw.startswith(b"\xff\xd8\xff"):
        width, height = _parse_jpeg_dimensions(raw)
        mime, ext = "image/jpeg", ".jpg"
    elif raw.startswith(b"RIFF") and len(raw) >= 12 and raw[8:12] == b"WEBP":
        width, height = _parse_webp_dimensions(raw)
        mime, ext = "image/webp", ".webp"
    else:
        raise ArtifactError("unsupported or invalid image magic bytes")

    if width <= 0 or height <= 0:
        raise ArtifactError("image dimensions must be positive")
    if width > max_dimension or height > max_dimension:
        raise ArtifactError(
            f"image dimensions exceed limit ({width}x{height} > {max_dimension})"
        )
    if width * height > max_pixels:
        raise ArtifactError(
            f"image pixel count exceeds limit ({width * height} > {max_pixels})"
        )
    return ImageMeta(mime=mime, extension=ext, width=width, height=height)


def _ensure_private_dir(path: Path, *, group_name: str | None = None) -> None:
    if path.is_symlink():
        raise ArtifactError("artifact directory must not be a symlink")
    path.mkdir(parents=True, exist_ok=True)
    if path.is_symlink():
        raise ArtifactError("artifact directory became a symlink")
    if os.name == "posix":
        mode = 0o750 if group_name else 0o700
        if group_name:
            import grp

            gid = grp.getgrnam(group_name).gr_gid
            os.chown(path, -1, gid)
        os.chmod(path, mode)


def _dir_bytes_no_symlinks(root: Path) -> int:
    if not root.exists() or root.is_symlink():
        return 0
    total = 0
    stack = [root]
    while stack:
        cur = stack.pop()
        try:
            with os.scandir(cur) as entries:
                for entry in entries:
                    try:
                        if entry.is_symlink():
                            continue
                        st = entry.stat(follow_symlinks=False)
                        if stat.S_ISREG(st.st_mode):
                            total += st.st_size
                        elif stat.S_ISDIR(st.st_mode):
                            stack.append(Path(entry.path))
                    except OSError:
                        continue
        except OSError:
            continue
    return total


class ArtifactStore:
    """Private per-account storage for verified Muse artifacts."""

    def __init__(
        self,
        root: str | Path,
        *,
        max_bytes: int = DEFAULT_MAX_ARTIFACT_BYTES,
        max_dimension: int = DEFAULT_MAX_IMAGE_DIMENSION,
        max_pixels: int = DEFAULT_MAX_IMAGE_PIXELS,
        account_quota_bytes: int = DEFAULT_ACCOUNT_QUOTA_BYTES,
        global_quota_bytes: int = DEFAULT_GLOBAL_QUOTA_BYTES,
        ttl_sec: int = DEFAULT_ARTIFACT_TTL_SEC,
        group_name: str | None = None,
    ) -> None:
        self.root = Path(root)
        self.max_bytes = max(1, int(max_bytes))
        self.max_dimension = max(1, int(max_dimension))
        self.max_pixels = max(1, int(max_pixels))
        self.account_quota_bytes = max(1, int(account_quota_bytes))
        self.global_quota_bytes = max(1, int(global_quota_bytes))
        self.ttl_sec = max(1, int(ttl_sec))
        self.group_name = group_name

    def _account_dir(self, account: str) -> Path:
        slug = _safe_segment(account, field_name="account")
        _ensure_private_dir(self.root, group_name=self.group_name)
        target = self.root / slug
        _ensure_private_dir(target, group_name=self.group_name)
        return target

    def ingest_image_bytes(
        self,
        data: bytes,
        *,
        account: str,
        channel: str,
        turn_id: str,
        session_id: str | None,
        native_artifact_id: str,
        kind: str = "browser_screenshot",
        now: float | None = None,
    ) -> ArtifactRecord:
        """Validate and atomically persist an image artifact under private storage."""
        meta = inspect_image_bytes(
            data,
            max_bytes=self.max_bytes,
            max_dimension=self.max_dimension,
            max_pixels=self.max_pixels,
        )
        safe_art_id = _safe_segment(native_artifact_id, field_name="native_artifact_id")
        safe_turn = _safe_segment(turn_id, field_name="turn_id", max_len=48)
        acct_dir = self._account_dir(account)

        raw = bytes(data)
        digest = hashlib.sha256(raw).hexdigest()
        size = len(raw)

        # Enforce quotas before writing to disk.
        acct_used = _dir_bytes_no_symlinks(acct_dir)
        if acct_used + size > self.account_quota_bytes:
            raise ArtifactError("per-account artifact quota exceeded")
        global_used = _dir_bytes_no_symlinks(self.root)
        if global_used + size > self.global_quota_bytes:
            raise ArtifactError("global artifact quota exceeded")

        filename = f"{safe_turn}_{safe_art_id}_{digest[:16]}{meta.extension}"
        dest = acct_dir / filename

        fd, tmp_name = tempfile.mkstemp(prefix=".art-", dir=str(acct_dir))
        try:
            with os.fdopen(fd, "wb") as handle:
                handle.write(raw)
                handle.flush()
                os.fsync(handle.fileno())
            if os.name == "posix":
                file_mode = 0o640 if self.group_name else 0o600
                if self.group_name:
                    import grp

                    gid = grp.getgrnam(self.group_name).gr_gid
                    os.chown(tmp_name, -1, gid)
                os.chmod(tmp_name, file_mode)
            os.replace(tmp_name, dest)
        except Exception:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
            raise

        ts = time.time() if now is None else float(now)
        return ArtifactRecord(
            account=account,
            channel=channel,
            turn_id=turn_id,
            session_id=session_id,
            native_artifact_id=native_artifact_id,
            kind=kind,
            private_path=dest,
            sha256=digest,
            mime=meta.mime,
            byte_size=size,
            width=meta.width,
            height=meta.height,
            created_at=ts,
            expires_at=ts + self.ttl_sec,
        )

    def read_verified_bytes(
        self,
        path: str | Path,
        *,
        expected_sha256: str | None = None,
    ) -> bytes:
        """Read a stored artifact safely without following symlinks and verify SHA-256."""
        candidate = Path(path)
        if not candidate.is_absolute():
            raise ArtifactError("artifact path must be absolute")
        root_real = self.root.resolve()
        # Reject symlinked path components up to parent and check containment.
        if candidate.is_symlink():
            raise ArtifactError("artifact file must not be a symlink")
        try:
            resolved = candidate.resolve(strict=True)
        except OSError as exc:
            raise ArtifactError("artifact file does not exist") from exc
        if root_real not in resolved.parents:
            raise ArtifactError("artifact path escapes private artifact root")

        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
        try:
            fd = os.open(str(candidate), flags)
        except OSError as exc:
            raise ArtifactError(f"cannot open artifact safely: {exc.strerror}") from exc

        try:
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode):
                raise ArtifactError("artifact must be a regular file")
            if st.st_size > self.max_bytes:
                raise ArtifactError("artifact exceeds max byte limit")
            with os.fdopen(fd, "rb") as handle:
                fd = -1
                data = handle.read(self.max_bytes + 1)
        finally:
            if fd >= 0:
                os.close(fd)

        if len(data) > self.max_bytes:
            raise ArtifactError("artifact exceeded max byte limit during read")
        if expected_sha256 is not None:
            actual = hashlib.sha256(data).hexdigest()
            if actual != expected_sha256.lower():
                raise ArtifactError("artifact SHA-256 mismatch")
        return data

    def cleanup_expired(
        self,
        *,
        now: float | None = None,
        protected_paths: Iterable[str | Path] | None = None,
    ) -> int:
        """Delete expired regular files under ``self.root`` without following symlinks.

        Any file whose resolved path is listed in ``protected_paths`` (e.g. a
        staged WeChat media file still queued in ``outbound_deliveries``) is
        preserved so retries never lose their payload.
        """
        if not self.root.exists() or self.root.is_symlink():
            return 0
        protected: set[Path] = set()
        if protected_paths:
            for p in protected_paths:
                try:
                    protected.add(Path(p).resolve())
                except OSError:
                    continue
        cutoff = (time.time() if now is None else float(now)) - self.ttl_sec
        removed = 0
        for acct_entry in os.scandir(self.root):
            try:
                if acct_entry.is_symlink() or not acct_entry.is_dir(follow_symlinks=False):
                    continue
                with os.scandir(acct_entry.path) as files:
                    for item in files:
                        try:
                            if item.is_symlink():
                                continue
                            if protected:
                                try:
                                    if Path(item.path).resolve() in protected:
                                        continue
                                except OSError:
                                    continue
                            st = item.stat(follow_symlinks=False)
                            if stat.S_ISREG(st.st_mode) and st.st_mtime < cutoff:
                                os.unlink(item.path)
                                removed += 1
                        except OSError:
                            continue
            except OSError:
                continue
        return removed


async def deliver_telegram_artifact(
    tg: Any,
    store: Any,
    artifact_store: ArtifactStore,
    artifact: ArtifactRecord,
    *,
    chat_id: int,
    thread_id: int | None = None,
    reply_to_message_id: int | None = None,
    caption: str | None = None,
    as_document: bool = False,
) -> dict[str, Any]:
    """Verify, durably record intent, and deliver an artifact to Telegram.

    Uses ``outbound_deliveries`` (``payload_kind='file'``) with a deterministic
    idempotency key so retries never duplicate confirmed uploads, and marks
    ambiguous transport errors as ``uncertain`` instead of blind-retrying.
    """
    from channel_models import DeliveryStatus

    data = artifact_store.read_verified_bytes(
        artifact.private_path, expected_sha256=artifact.sha256
    )
    destination = str(chat_id)
    filename = artifact.private_path.name
    idempotency_key = (
        f"tg:artifact:{artifact.account}:{artifact.turn_id}:"
        f"{artifact.native_artifact_id}:{artifact.sha256[:16]}"
    )
    created = store.record_outbound_delivery(
        channel="telegram",
        account=artifact.account,
        destination=destination,
        turn_id=artifact.turn_id,
        idempotency_key=idempotency_key,
        payload_kind="file",
        payload_text=(caption or "")[:1024],
        media_path=str(artifact.private_path),
        media_name=filename,
    )
    if not created:
        existing = store.get_outbound_delivery(
            "telegram", artifact.account, destination, idempotency_key
        )
        if existing and existing.get("status") == DeliveryStatus.DELIVERED.value:
            return {"status": "already_delivered", "idempotency_key": idempotency_key}
        if existing and existing.get("status") == DeliveryStatus.UNCERTAIN.value:
            return {"status": "uncertain", "idempotency_key": idempotency_key}

    try:
        if as_document or artifact.mime not in ("image/png", "image/jpeg", "image/webp"):
            result = await tg.send_document(
                chat_id,
                data,
                filename=filename,
                content_type=artifact.mime,
                caption=caption,
                reply_to_message_id=reply_to_message_id,
                thread_id=thread_id,
            )
        else:
            result = await tg.send_photo(
                chat_id,
                data,
                filename=filename,
                content_type=artifact.mime,
                caption=caption,
                reply_to_message_id=reply_to_message_id,
                thread_id=thread_id,
            )
    except Exception as exc:
        err_text = str(exc)
        # Network timeouts / ambiguous errors may have reached Telegram: mark
        # UNCERTAIN rather than blind-retrying.
        is_definite_reject = "Telegram HTTP 4" in err_text and "Telegram HTTP 429" not in err_text
        new_status = (
            DeliveryStatus.REJECTED
            if is_definite_reject
            else DeliveryStatus.UNCERTAIN
        )
        store.update_outbound_delivery(
            "telegram",
            artifact.account,
            destination,
            idempotency_key,
            status=new_status,
            attempts=1,
            last_error=err_text[:500],
        )
        raise

    remote_id = str(result.get("message_id", "")) if isinstance(result, dict) else ""
    store.update_outbound_delivery(
        "telegram",
        artifact.account,
        destination,
        idempotency_key,
        status=DeliveryStatus.DELIVERED,
        attempts=1,
        receipt_id=remote_id,
    )
    return {
        "status": "delivered",
        "idempotency_key": idempotency_key,
        "remote_message_id": remote_id,
        "result": result,
    }
