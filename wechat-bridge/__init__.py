"""WeChat iLink protocol client for telegram-muse-bridge.

The public surface is intentionally independent of OpenClaw.  Media encryption
and CDN transfer are deliberately out of scope for the P1 text client.
"""

from .ilink_client import ILinkClient, ILinkClientConfig, QRLoginSession
from .models import (
    Credentials,
    GetUpdatesResult,
    ILinkError,
    ILinkMessage,
    MessageItem,
    QRCode,
    QRStatus,
    SendResult,
    SendStatus,
)

__all__ = [
    "Credentials",
    "GetUpdatesResult",
    "ILinkClient",
    "ILinkClientConfig",
    "ILinkError",
    "ILinkMessage",
    "MessageItem",
    "QRCode",
    "QRLoginSession",
    "QRStatus",
    "SendResult",
    "SendStatus",
]
