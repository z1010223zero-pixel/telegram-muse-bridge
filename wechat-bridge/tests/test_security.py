from __future__ import annotations

import _bootstrap  # noqa: F401

import io
import logging
import os
import stat
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from wechat_bridge.models import Credentials, ILinkMessage
from wechat_bridge.security import (
    CredentialStore,
    RedactingFilter,
    SecurityError,
    atomic_write_json,
    redact_text,
    safe_url_for_log,
    validate_redirect_host,
    validate_service_url,
)


PUBLIC_DNS = [(2, 1, 6, "", ("93.184.216.34", 443))]


def public_resolver(host: str, port: int):
    return PUBLIC_DNS


class SecurityTests(unittest.TestCase):
    def test_service_url_rejects_ssrf_variants(self):
        cases = [
            "file:///etc/passwd",
            "http://ilinkai.weixin.qq.com/",
            "https://ilinkai.weixin.qq.com:444/",
            "https://ilinkai.weixin.qq.com.evil.test/",
            "https://user:pass@ilinkai.weixin.qq.com/",
            "https://127.0.0.1/",
            "https://2130706433/",
            "https://ilinkai.weixin.qq.com./",
        ]
        for url in cases:
            with self.subTest(url=url), self.assertRaises(ValueError):
                validate_service_url(
                    url,
                    allowed_hosts={
                        "ilinkai.weixin.qq.com",
                        "127.0.0.1",
                        "2130706433",
                    },
                    resolver=public_resolver,
                )

    def test_service_url_rejects_private_dns_answer(self):
        def private(host, port):
            return [(2, 1, 6, "", ("10.0.0.8", port))]

        with self.assertRaises(ValueError):
            validate_service_url(
                "https://ilinkai.weixin.qq.com/",
                resolver=private,
            )

    def test_redirect_host_must_be_bare_allowlisted_https_host(self):
        self.assertEqual(
            validate_redirect_host("ilinkai.weixin.qq.com", resolver=public_resolver),
            "https://ilinkai.weixin.qq.com",
        )
        for value in (
            "https://ilinkai.weixin.qq.com",
            "ilinkai.weixin.qq.com:443",
            "ilinkai.weixin.qq.com/path",
            "ilinkai.weixin.qq.com@evil.test",
            "evil.test",
            "127.0.0.1",
        ):
            with self.subTest(value=value), self.assertRaises(ValueError):
                validate_redirect_host(
                    value,
                    allowed_hosts={"ilinkai.weixin.qq.com", "127.0.0.1"},
                    resolver=public_resolver,
                )

    def test_log_redaction_and_safe_url(self):
        token = "super-secret-token"
        pin = "738291"
        text = (
            f"Authorization: Bearer {token} token={token} context_token={token} "
            f"verify_code={pin} https://ilinkai.weixin.qq.com/x?qrcode=qr-secret&signature=sig-secret"
        )
        cleaned = redact_text(text, [token])
        for secret in (token, pin, "qr-secret", "sig-secret"):
            self.assertNotIn(secret, cleaned)
        self.assertNotIn("738291", cleaned)
        self.assertEqual(
            safe_url_for_log("https://ilinkai.weixin.qq.com/x?token=abc#frag"),
            "https://ilinkai.weixin.qq.com/x",
        )

    def test_redacting_filter_scrubs_record(self):
        stream = io.StringIO()
        handler = logging.StreamHandler(stream)
        handler.addFilter(RedactingFilter(["secret-token"]))
        logger = logging.getLogger("wechat.security.test")
        logger.handlers = [handler]
        logger.propagate = False
        logger.setLevel(logging.INFO)
        try:
            logger.info("Authorization: Bearer secret-token")
        finally:
            logger.handlers = []
        self.assertNotIn("secret-token", stream.getvalue())
        self.assertIn("***", stream.getvalue())

    def test_credentials_atomic_round_trip_and_clear(self):
        with tempfile.TemporaryDirectory() as temp:
            store = CredentialStore(temp)
            credentials = Credentials("token", "bot-1", "user-1", "https://ilinkai.weixin.qq.com")
            store.save(credentials)
            self.assertEqual(store.load(), credentials)
            self.assertEqual(list(Path(temp).glob("*.tmp")), [])
            if os.name != "nt":
                self.assertEqual(stat.S_IMODE(store.path.stat().st_mode), 0o600)
                self.assertEqual(stat.S_IMODE(Path(temp).stat().st_mode), 0o700)
            # Replacement is atomic: readers only observe complete old/new JSON.
            with patch("wechat_bridge.security.os.replace", wraps=os.replace) as replace:
                store.save(Credentials("token-2", "bot-1", "user-1", credentials.baseurl))
                replace.assert_called_once()
            store.clear()
            self.assertIsNone(store.load())

    def test_atomic_write_fsyncs_file(self):
        with tempfile.TemporaryDirectory() as temp:
            with patch("wechat_bridge.security.os.fsync") as fsync:
                atomic_write_json(Path(temp) / "state.json", {"cursor": "abc"})
                fsync.assert_called()

    def test_lossless_ids_and_media_reference_preserved(self):
        message = ILinkMessage.from_dict(
            {
                "message_id": 18446744073709551615,
                "from_user_id": 42,
                "item_list": [
                    {
                        "type": 2,
                        "msg_id": 99,
                        "image_item": {"media": {"aes_key": "opaque"}},
                    }
                ],
            }
        )
        self.assertEqual(message.message_id, "18446744073709551615")
        self.assertEqual(message.from_user_id, "42")
        self.assertEqual(message.item_list[0].msg_id, "99")
        self.assertEqual(message.item_list[0].media_reference["media"]["aes_key"], "opaque")
        self.assertNotIn("opaque", repr(message))

    def test_credential_repr_hides_token(self):
        credentials = Credentials("very-secret", "bot", "user", "https://ilinkai.weixin.qq.com")
        self.assertNotIn("very-secret", repr(credentials))

    def test_fake_ip_dns_rejected_by_default_and_scoped_when_enabled(self) -> None:
        def fake_ip_resolver(host, port):
            return [(2, 1, 6, "", ("198.18.0.9", port))]
        with self.assertRaises(SecurityError):
            validate_service_url("https://ilinkai.weixin.qq.com", resolver=fake_ip_resolver)
        self.assertEqual(
            validate_service_url(
                "https://ilinkai.weixin.qq.com",
                resolver=fake_ip_resolver,
                allow_fake_ip_dns=True,
            ),
            "https://ilinkai.weixin.qq.com",
        )
        for blocked_ip in ("127.0.0.1", "10.0.0.1", "192.168.1.1", "169.254.169.254", "::1"):
            def blocked_resolver(host, port, ip=blocked_ip):
                return [(2, 1, 6, "", (ip, port))]
            with self.assertRaises(SecurityError):
                validate_service_url(
                    "https://ilinkai.weixin.qq.com",
                    resolver=blocked_resolver,
                    allow_fake_ip_dns=True,
                )
