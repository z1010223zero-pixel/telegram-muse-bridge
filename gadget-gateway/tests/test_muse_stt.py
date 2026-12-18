"""Comprehensive offline unit tests for gadget-gateway/muse_stt.py.

Runs cleanly under both pure stdlib ``/usr/bin/python3 -m unittest`` and pytest.
"""

from __future__ import annotations

import ast
import asyncio
import http.client
import logging
import os
import socket
import ssl
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import muse_stt

CANARY_API_KEY = "sk-CANARY_STT_SECRET_DO_NOT_LEAK_987654321"
CANARY_AUDIO_BYTES = b"OggS\x00CANARY_RAW_AUDIO_PAYLOAD_DO_NOT_LOG_12345"
CANARY_ERROR_BODY = b'{"error": "CANARY_RESPONSE_BODY_SECRET_55555"}'


def _fake_dns(ip: str, family: int = socket.AF_INET):
    def _resolver(host: str, port: int):
        return [(family, socket.SOCK_STREAM, 6, "", (ip, port))]

    return _resolver


def _fake_multi_dns(ips: list[str]):
    def _resolver(host: str, port: int):
        results = []
        for ip in ips:
            fam = socket.AF_INET6 if ":" in ip else socket.AF_INET
            results.append((fam, socket.SOCK_STREAM, 6, "", (ip, port)))
        return results

    return _resolver


class _FakeHTTPResponse:
    def __init__(
        self,
        status: int = 200,
        body: bytes = b'{"text": "hello world"}',
        headers: dict[str, str] | None = None,
    ) -> None:
        self.status = status
        self._body = body
        self._headers = {k.lower(): v for k, v in (headers or {"Content-Type": "application/json"}).items()}

    def getheader(self, name: str, default: str | None = None) -> str | None:
        return self._headers.get(name.lower(), default)

    def read(self, amt: int | None = None) -> bytes:
        if amt is None:
            return self._body
        return self._body[:amt]


class _FakeHTTPSConnection:
    def __init__(
        self,
        *,
        host: str,
        port: int,
        resolved_ip: str,
        timeout: float,
        context,
        response: _FakeHTTPResponse | None = None,
        error: Exception | None = None,
        recorder: list[dict] | None = None,
    ) -> None:
        self.host = host
        self.port = port
        self.resolved_ip = resolved_ip
        self.timeout = timeout
        self.context = context
        self._response = response or _FakeHTTPResponse()
        self._error = error
        self._recorder = recorder
        self.closed = False

    def request(self, method: str, target: str, body: bytes = b"", headers: dict[str, str] | None = None) -> None:
        if self._recorder is not None:
            self._recorder.append(
                {
                    "host": self.host,
                    "port": self.port,
                    "resolved_ip": self.resolved_ip,
                    "timeout": self.timeout,
                    "method": method,
                    "target": target,
                    "body": body,
                    "headers": dict(headers or {}),
                }
            )
        if self._error is not None:
            raise self._error

    def getresponse(self) -> _FakeHTTPResponse:
        return self._response

    def close(self) -> None:
        self.closed = True


class _LogCapture(logging.Handler):
    def __init__(self) -> None:
        super().__init__(level=logging.DEBUG)
        self.messages: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.messages.append(self.format(record))


class STTStdlibAndConfigTests(unittest.TestCase):
    def test_muse_stt_uses_pure_stdlib_imports_only(self) -> None:
        source = (ROOT / "muse_stt.py").read_text(encoding="utf-8")
        tree = ast.parse(source)
        imported: set[str] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    imported.add(alias.name.split(".", 1)[0])
            elif isinstance(node, ast.ImportFrom):
                if node.module:
                    imported.add(node.module.split(".", 1)[0])
        non_stdlib = imported - sys.stdlib_module_names
        self.assertEqual(non_stdlib, set(), f"Non-stdlib imports found: {non_stdlib}")

    def test_default_config_is_disabled_and_fail_closed(self) -> None:
        cfg = muse_stt.STTConfig()
        self.assertFalse(cfg.enabled)
        self.assertEqual(cfg.provider, "")
        self.assertEqual(cfg.endpoint, muse_stt.DEFAULT_OPENAI_STT_ENDPOINT)
        self.assertEqual(cfg.timeout_sec, 30.0)
        self.assertEqual(cfg.max_bytes, 20 * 1024 * 1024)
        self.assertEqual(cfg.max_transcript_chars, 4000)
        self.assertFalse(cfg.allow_private_endpoint)

        self.assertEqual(muse_stt.STTConfig.from_dict(None), cfg)
        self.assertEqual(muse_stt.STTConfig.from_dict({}), cfg)

    def test_from_dict_rejects_plaintext_api_key_even_when_disabled(self) -> None:
        for forbidden in ("api_key", "API_KEY", "token", "secret", "bearer_token", "authorization"):
            with self.subTest(key=forbidden):
                with self.assertRaises(muse_stt.STTConfigError):
                    muse_stt.STTConfig.from_dict({"enabled": False, forbidden: "sk-12345"})

    def test_from_dict_and_validate_reject_invalid_fields(self) -> None:
        bad_configs = [
            {"enabled": "true"},
            {"enabled": True, "provider": "unknown"},
            {"enabled": True, "provider": "openai_compatible", "endpoint": "http://api.openai.com/v1/audio/transcriptions"},
            {"enabled": True, "provider": "openai_compatible", "endpoint": "https://127.0.0.1:8443/v1/audio/transcriptions"},
            {"enabled": True, "provider": "openai_compatible", "api_key_env": "sk-proj-not-an-env-var"},
            {"enabled": True, "provider": "openai_compatible", "api_key_env": ""},
            {"enabled": True, "provider": "openai_compatible", "model": ""},
            {"enabled": True, "provider": "openai_compatible", "language": "en;rm -rf /"},
            {"enabled": True, "provider": "openai_compatible", "timeout_sec": 0},
            {"enabled": True, "provider": "openai_compatible", "timeout_sec": -5},
            {"enabled": True, "provider": "openai_compatible", "timeout_sec": True},
            {"enabled": True, "provider": "openai_compatible", "timeout_sec": float("nan")},
            {"enabled": True, "provider": "openai_compatible", "max_bytes": 0},
            {"enabled": True, "provider": "openai_compatible", "max_transcript_chars": 0},
            {"enabled": True, "provider": "local_cmd", "command": "whisper-cli {file}"},
            {"enabled": True, "provider": "local_cmd", "command": []},
            {"enabled": True, "provider": "local_cmd", "command": ["whisper-cli", "-m", "m.bin"]},
            {"enabled": True, "provider": "local_cmd", "command": ["{file}", "--arg"]},
            {"enabled": True, "provider": "local_cmd", "command": ["whisper-cli", "--file={file}"]},
            {"enabled": True, "provider": "local_cmd", "command": ["whisper-cli", "bad\x00arg", "{file}"]},
        ]
        for raw in bad_configs:
            with self.subTest(raw=raw):
                with self.assertRaises(muse_stt.STTConfigError):
                    muse_stt.STTConfig.from_dict(raw)

    def test_from_dict_accepts_valid_openai_and_local_cmd(self) -> None:
        openai_cfg = muse_stt.STTConfig.from_dict(
            {
                "enabled": True,
                "provider": "openai_compatible",
                "endpoint": "https://api.groq.com/openai/v1/audio/transcriptions",
                "api_key_env": "GROQ_API_KEY",
                "model": "whisper-large-v3-turbo",
                "language": "zh",
                "timeout_sec": 25,
                "max_bytes": 1024 * 1024,
                "max_transcript_chars": 2000,
            }
        )
        self.assertTrue(openai_cfg.enabled)
        self.assertEqual(openai_cfg.provider, "openai_compatible")
        self.assertEqual(openai_cfg.api_key_env, "GROQ_API_KEY")
        self.assertEqual(openai_cfg.language, "zh")

        private_cfg = muse_stt.STTConfig.from_dict(
            {
                "enabled": True,
                "provider": "openai_compatible",
                "endpoint": "https://127.0.0.1:8443/v1/audio/transcriptions",
                "api_key_env": "",
                "allow_private_endpoint": True,
            }
        )
        self.assertTrue(private_cfg.allow_private_endpoint)
        self.assertEqual(private_cfg.api_key_env, "")

        local_cfg = muse_stt.STTConfig.from_dict(
            {
                "enabled": True,
                "provider": "local_cmd",
                "command": ["whisper-cli", "-m", "/opt/model.bin", "{file}"],
            }
        )
        self.assertEqual(local_cfg.command, ("whisper-cli", "-m", "/opt/model.bin", "{file}"))

    def test_sanitize_transcript_and_safe_endpoint_for_log(self) -> None:
        raw = "  hello\x00\x07\x1b\r\nworld\t!\x7f\x85  "
        self.assertEqual(muse_stt.sanitize_transcript(raw, max_chars=4000), "hello\nworld\t!")
        self.assertIsNone(muse_stt.sanitize_transcript("   \x00\r\n  "))
        self.assertEqual(muse_stt.sanitize_transcript("abcdefghij", max_chars=5), "abcde")
        self.assertEqual(
            muse_stt.safe_endpoint_for_log("https://user:pass@api.openai.com/v1/audio?secret=1#frag"),
            "https://api.openai.com/v1/audio",
        )


class STTEndpointSecurityTests(unittest.TestCase):
    def test_rejects_non_https_even_when_allow_private_endpoint_true(self) -> None:
        for url in (
            "http://api.openai.com/v1/audio/transcriptions",
            "http://127.0.0.1:8080/v1/audio/transcriptions",
            "ftp://api.openai.com/audio",
            "file:///etc/passwd",
        ):
            for allow_priv in (False, True):
                with self.subTest(url=url, allow_priv=allow_priv):
                    with self.assertRaises(muse_stt.STTSecurityError):
                        muse_stt.validate_stt_endpoint(
                            url,
                            allow_private_endpoint=allow_priv,
                            resolve_dns=False,
                        )

    def test_rejects_malformed_userinfo_fragment_trailing_dot_and_numeric_host(self) -> None:
        for url in (
            "https://user:pass@api.openai.com/v1/audio/transcriptions",
            "https://api.openai.com/v1/audio/transcriptions#frag",
            "https://api.openai.com./v1/audio/transcriptions",
            "https://2130706433/v1/audio/transcriptions",
            "https://127.1/v1/audio/transcriptions",
            "https://api.openai.com/v1/audio\r\nX-Injected: 1",
        ):
            with self.subTest(url=url):
                with self.assertRaises(muse_stt.STTSecurityError):
                    muse_stt.validate_stt_endpoint(url, resolve_dns=False)

    def test_blocks_private_and_loopback_ips_by_default(self) -> None:
        private_urls = [
            "https://127.0.0.1/v1/audio/transcriptions",
            "https://10.0.0.5/v1/audio/transcriptions",
            "https://172.16.0.10/v1/audio/transcriptions",
            "https://192.168.1.20/v1/audio/transcriptions",
            "https://169.254.169.254/latest/meta-data",
            "https://100.64.0.1/v1/audio/transcriptions",
            "https://0.0.0.0/v1/audio/transcriptions",
            "https://[::1]/v1/audio/transcriptions",
            "https://[::ffff:127.0.0.1]/v1/audio/transcriptions",
            "https://[fe80::1]/v1/audio/transcriptions",
            "https://[fc00::1]/v1/audio/transcriptions",
            "https://localhost/v1/audio/transcriptions",
            "https://whisper.local/v1/audio/transcriptions",
            "https://stt.internal/v1/audio/transcriptions",
        ]
        for url in private_urls:
            with self.subTest(url=url):
                with self.assertRaises(muse_stt.STTSecurityError):
                    muse_stt.validate_stt_endpoint(url, allow_private_endpoint=False, resolve_dns=False)

    def test_blocks_dns_resolving_to_private_or_mixed_ips(self) -> None:
        for ips in (
            ["127.0.0.1"],
            ["10.1.2.3"],
            ["169.254.169.254"],
            ["::1"],
            ["::ffff:127.0.0.1"],
            ["93.184.216.34", "192.168.1.5"],  # split DNS must fail closed
        ):
            with self.subTest(ips=ips):
                with self.assertRaises(muse_stt.STTSecurityError):
                    muse_stt.validate_stt_endpoint(
                        "https://stt.example.com/v1/audio/transcriptions",
                        allow_private_endpoint=False,
                        resolve_dns=True,
                        resolver=_fake_multi_dns(ips),
                    )

    def test_allows_private_endpoint_when_explicitly_opted_in(self) -> None:
        validated = muse_stt.validate_stt_endpoint(
            "https://127.0.0.1:8443/v1/audio/transcriptions",
            allow_private_endpoint=True,
            resolve_dns=True,
        )
        self.assertEqual(validated.resolved_ips, ("127.0.0.1",))
        self.assertEqual(validated.host_header, "127.0.0.1:8443")

        validated_dns = muse_stt.validate_stt_endpoint(
            "https://whisper.local:9443/v1/audio/transcriptions?api-version=1",
            allow_private_endpoint=True,
            resolve_dns=True,
            resolver=_fake_dns("192.168.1.50"),
        )
        self.assertEqual(validated_dns.resolved_ips, ("192.168.1.50",))
        self.assertEqual(validated_dns.request_target, "/v1/audio/transcriptions?api-version=1")


class STTOpenAICompatibleTests(unittest.IsolatedAsyncioTestCase):
    async def test_disabled_config_returns_none_without_side_effects(self) -> None:
        cfg = muse_stt.STTConfig(enabled=False, provider="openai_compatible")
        result = await muse_stt.transcribe_audio(Path("/nonexistent/voice.ogg"), cfg)
        self.assertIsNone(result)

    async def test_openai_compatible_success_multipart_and_ip_pinning(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            audio_path = Path(td) / "voice;note.ogg"
            audio_path.write_bytes(CANARY_AUDIO_BYTES)

            recorded: list[dict] = []

            def fake_conn_factory(host, port, resolved_ip, *, timeout, context):
                return _FakeHTTPSConnection(
                    host=host,
                    port=port,
                    resolved_ip=resolved_ip,
                    timeout=timeout,
                    context=context,
                    response=_FakeHTTPResponse(
                        status=200,
                        body='{"text": "  你好 Muse\\r\\n测试语音  "}'.encode("utf-8"),
                    ),
                    recorder=recorded,
                )

            cfg = muse_stt.STTConfig(
                enabled=True,
                provider="openai_compatible",
                endpoint="https://api.openai.com/v1/audio/transcriptions",
                api_key_env="TEST_MUSE_STT_KEY",
                model="whisper-1",
                language="zh",
                timeout_sec=15.0,
            )

            with patch.dict(os.environ, {"TEST_MUSE_STT_KEY": CANARY_API_KEY}, clear=False), \
                 patch.object(muse_stt, "_default_resolver", _fake_dns("93.184.216.34")), \
                 patch.object(muse_stt, "_make_https_connection", fake_conn_factory):
                transcript = await muse_stt.transcribe_audio(audio_path, cfg)

            self.assertEqual(transcript, "你好 Muse\n测试语音")
            self.assertEqual(len(recorded), 1)
            req = recorded[0]
            self.assertEqual(req["host"], "api.openai.com")
            self.assertEqual(req["resolved_ip"], "93.184.216.34")
            self.assertEqual(req["method"], "POST")
            self.assertEqual(req["target"], "/v1/audio/transcriptions")
            self.assertEqual(req["headers"]["Host"], "api.openai.com")
            self.assertEqual(req["headers"]["Authorization"], f"Bearer {CANARY_API_KEY}")
            self.assertTrue(req["headers"]["Content-Type"].startswith("multipart/form-data; boundary="))
            body = req["body"]
            self.assertIn(b'name="model"\r\n\r\nwhisper-1', body)
            self.assertIn(b'name="response_format"\r\n\r\njson', body)
            self.assertIn(b'name="language"\r\n\r\nzh', body)
            # Semicolon in filename must be sanitized
            self.assertIn(b'filename="voice_note.ogg"', body)
            self.assertIn(b"Content-Type: audio/ogg", body)
            self.assertIn(CANARY_AUDIO_BYTES, body)

    async def test_openai_compatible_private_no_auth_and_text_plain(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            audio_path = Path(td) / "clip.mp3"
            audio_path.write_bytes(b"ID3test-audio")
            recorded: list[dict] = []

            def fake_conn_factory(host, port, resolved_ip, *, timeout, context):
                return _FakeHTTPSConnection(
                    host=host,
                    port=port,
                    resolved_ip=resolved_ip,
                    timeout=timeout,
                    context=context,
                    response=_FakeHTTPResponse(
                        status=200,
                        body=b"  plain text transcript  ",
                        headers={"Content-Type": "text/plain; charset=utf-8"},
                    ),
                    recorder=recorded,
                )

            cfg = muse_stt.STTConfig(
                enabled=True,
                provider="openai_compatible",
                endpoint="https://127.0.0.1:8443/v1/audio/transcriptions",
                api_key_env="",
                allow_private_endpoint=True,
            )
            with patch.object(muse_stt, "_make_https_connection", fake_conn_factory):
                transcript = await muse_stt.transcribe_audio(audio_path, cfg)

            self.assertEqual(transcript, "plain text transcript")
            self.assertNotIn("Authorization", recorded[0]["headers"])
            self.assertIn(b"Content-Type: audio/mpeg", recorded[0]["body"])

    async def test_openai_compatible_dual_stack_fallback(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            audio_path = Path(td) / "voice.ogg"
            audio_path.write_bytes(b"OggS-dualstack")
            attempted_ips: list[str] = []

            def fake_conn_factory(host, port, resolved_ip, *, timeout, context):
                attempted_ips.append(resolved_ip)
                if resolved_ip == "2606:4700:4700::1111":
                    return _FakeHTTPSConnection(
                        host=host,
                        port=port,
                        resolved_ip=resolved_ip,
                        timeout=timeout,
                        context=context,
                        error=OSError("IPv6 unreachable"),
                    )
                return _FakeHTTPSConnection(
                    host=host,
                    port=port,
                    resolved_ip=resolved_ip,
                    timeout=timeout,
                    context=context,
                    response=_FakeHTTPResponse(status=200, body=b'{"text": "ok via v4"}'),
                )

            cfg = muse_stt.STTConfig(
                enabled=True,
                provider="openai_compatible",
                api_key_env="TEST_MUSE_STT_KEY",
            )
            with patch.dict(os.environ, {"TEST_MUSE_STT_KEY": CANARY_API_KEY}, clear=False), \
                 patch.object(muse_stt, "_default_resolver", _fake_multi_dns(["2606:4700:4700::1111", "93.184.216.34"])), \
                 patch.object(muse_stt, "_make_https_connection", fake_conn_factory):
                transcript = await muse_stt.transcribe_audio(audio_path, cfg)

            self.assertEqual(transcript, "ok via v4")
            self.assertEqual(attempted_ips, ["2606:4700:4700::1111", "93.184.216.34"])

    async def test_rejects_redirects_and_never_leaks_canaries_in_logs(self) -> None:
        capture = _LogCapture()
        muse_stt.log.addHandler(capture)
        try:
            with tempfile.TemporaryDirectory() as td:
                audio_path = Path(td) / "voice.ogg"
                audio_path.write_bytes(CANARY_AUDIO_BYTES)

                cfg = muse_stt.STTConfig(
                    enabled=True,
                    provider="openai_compatible",
                    api_key_env="TEST_MUSE_STT_KEY",
                )

                failure_cases = [
                    _FakeHTTPResponse(
                        status=302,
                        body=CANARY_ERROR_BODY,
                        headers={"Location": f"https://evil.example/?leak={CANARY_API_KEY}"},
                    ),
                    _FakeHTTPResponse(status=307, body=CANARY_ERROR_BODY),
                    _FakeHTTPResponse(status=401, body=CANARY_ERROR_BODY),
                    _FakeHTTPResponse(status=500, body=CANARY_ERROR_BODY),
                    _FakeHTTPResponse(status=200, body=b"not-json" + CANARY_ERROR_BODY),
                    _FakeHTTPResponse(status=200, body=b'{"wrong": 123}'),
                    _FakeHTTPResponse(
                        status=200,
                        body=b"x" * (muse_stt.MAX_HTTP_RESPONSE_BYTES + 10),
                    ),
                ]

                with patch.dict(os.environ, {"TEST_MUSE_STT_KEY": CANARY_API_KEY}, clear=False), \
                     patch.object(muse_stt, "_default_resolver", _fake_dns("93.184.216.34")):
                    for resp in failure_cases:
                        def factory(host, port, resolved_ip, *, timeout, context, _resp=resp):
                            return _FakeHTTPSConnection(
                                host=host,
                                port=port,
                                resolved_ip=resolved_ip,
                                timeout=timeout,
                                context=context,
                                response=_resp,
                            )

                        with patch.object(muse_stt, "_make_https_connection", factory):
                            res = await muse_stt.transcribe_audio(audio_path, cfg)
                            self.assertIsNone(res)

                    # Also test transport exception containing canary text
                    def err_factory(host, port, resolved_ip, *, timeout, context):
                        return _FakeHTTPSConnection(
                            host=host,
                            port=port,
                            resolved_ip=resolved_ip,
                            timeout=timeout,
                            context=context,
                            error=http.client.HTTPException(f"boom {CANARY_API_KEY}"),
                        )

                    with patch.object(muse_stt, "_make_https_connection", err_factory):
                        self.assertIsNone(await muse_stt.transcribe_audio(audio_path, cfg))

                all_logs = "\n".join(capture.messages)
                self.assertIn("redirect_rejected:302", all_logs)
                self.assertIn("http_status:500", all_logs)
                self.assertNotIn(CANARY_API_KEY, all_logs)
                self.assertNotIn("CANARY_RAW_AUDIO", all_logs)
                self.assertNotIn("CANARY_RESPONSE_BODY", all_logs)
        finally:
            muse_stt.log.removeHandler(capture)

    async def test_missing_api_key_and_file_safety_checks(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            audio_path = Path(td) / "voice.ogg"
            audio_path.write_bytes(b"OggS-audio")

            cfg = muse_stt.STTConfig(
                enabled=True,
                provider="openai_compatible",
                api_key_env="UNSET_MUSE_STT_ENV_VAR_XYZ",
                max_bytes=16,
            )
            with patch.dict(os.environ, {}, clear=False):
                os.environ.pop("UNSET_MUSE_STT_ENV_VAR_XYZ", None)
                with patch.object(muse_stt, "_default_resolver", _fake_dns("93.184.216.34")):
                    self.assertIsNone(await muse_stt.transcribe_audio(audio_path, cfg))

            # Oversized, empty, symlink, directory
            oversized = Path(td) / "big.ogg"
            oversized.write_bytes(b"x" * 32)
            empty = Path(td) / "empty.ogg"
            empty.write_bytes(b"")
            link = Path(td) / "link.ogg"
            link.symlink_to(audio_path)

            with patch.dict(os.environ, {"TEST_MUSE_STT_KEY": CANARY_API_KEY}, clear=False), \
                 patch.object(muse_stt, "_default_resolver", _fake_dns("93.184.216.34")):
                cfg_with_key = muse_stt.STTConfig(
                    enabled=True,
                    provider="openai_compatible",
                    api_key_env="TEST_MUSE_STT_KEY",
                    max_bytes=16,
                )
                for bad_path in (oversized, empty, link, Path(td), Path(td) / "missing.ogg"):
                    with self.subTest(bad_path=bad_path.name):
                        self.assertIsNone(await muse_stt.transcribe_audio(bad_path, cfg_with_key))

    async def test_pinned_https_connection_uses_resolved_ip_and_sni_host(self) -> None:
        created_targets: list[tuple] = []
        wrapped_hosts: list[str | None] = []

        class _DummySock:
            def close(self) -> None:
                pass

        class _DummyCtx:
            verify_mode = ssl.CERT_REQUIRED
            check_hostname = True

            def wrap_socket(self, sock, *, server_hostname=None):
                wrapped_hosts.append(server_hostname)
                return sock

        def fake_create_connection(addr, timeout):
            created_targets.append((addr, timeout))
            return _DummySock()

        conn = muse_stt._PinnedHTTPSConnection(
            "api.openai.com",
            443,
            "93.184.216.34",
            timeout=12.5,
            context=_DummyCtx(),
        )
        with patch.object(socket, "create_connection", fake_create_connection):
            conn.connect()

        self.assertEqual(created_targets, [(("93.184.216.34", 443), 12.5)])
        self.assertEqual(wrapped_hosts, ["api.openai.com"])

    async def test_openai_compatible_real_loopback_http_framing_and_redirect_block(self) -> None:
        import http.server
        import threading

        hits: list[dict] = []

        class _Handler(http.server.BaseHTTPRequestHandler):
            def do_POST(self) -> None:
                length = int(self.headers.get("Content-Length", "0"))
                body = self.rfile.read(length)
                hits.append(
                    {
                        "path": self.path,
                        "host": self.headers.get("Host"),
                        "auth": self.headers.get("Authorization"),
                        "content_type": self.headers.get("Content-Type"),
                        "body": body,
                    }
                )
                if self.path == "/redirect":
                    self.send_response(302)
                    self.send_header("Location", "/should-never-be-called")
                    self.end_headers()
                    return
                if self.path == "/ok":
                    payload = ('{"text": "' + "Z" * 5000 + '"}').encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(payload)))
                    self.end_headers()
                    self.wfile.write(payload)
                    return
                self.send_response(404)
                self.end_headers()

            def log_message(self, fmt, *args) -> None:
                pass

        server = http.server.HTTPServer(("127.0.0.1", 0), _Handler)
        port = server.server_address[1]
        thread = threading.Thread(
            target=server.serve_forever,
            kwargs={"poll_interval": 0.05},
            daemon=True,
        )
        thread.start()

        class _PlainLoopbackConn(muse_stt._PinnedHTTPSConnection):
            def connect(self) -> None:
                self.sock = socket.create_connection((self._resolved_ip, self.port), self.timeout)

        try:
            with tempfile.TemporaryDirectory() as td:
                audio_path = Path(td) / "sample.ogg"
                audio_path.write_bytes(CANARY_AUDIO_BYTES)

                def factory(host, port_arg, resolved_ip, *, timeout, context):
                    return _PlainLoopbackConn(
                        host,
                        port_arg,
                        resolved_ip,
                        timeout=timeout,
                        context=context,
                    )

                cfg_ok = muse_stt.STTConfig(
                    enabled=True,
                    provider="openai_compatible",
                    endpoint=f"https://127.0.0.1:{port}/ok",
                    api_key_env="TEST_MUSE_STT_KEY",
                    max_transcript_chars=4000,
                    allow_private_endpoint=True,
                )
                cfg_redir = muse_stt.STTConfig(
                    enabled=True,
                    provider="openai_compatible",
                    endpoint=f"https://127.0.0.1:{port}/redirect",
                    api_key_env="TEST_MUSE_STT_KEY",
                    allow_private_endpoint=True,
                )
                with patch.dict(os.environ, {"TEST_MUSE_STT_KEY": CANARY_API_KEY}, clear=False), \
                     patch.object(muse_stt, "_make_https_connection", factory):
                    text = await muse_stt.transcribe_audio(audio_path, cfg_ok)
                    redir_res = await muse_stt.transcribe_audio(audio_path, cfg_redir)

                self.assertEqual(text, "Z" * 4000)
                self.assertIsNone(redir_res)
                # Ensure redirect target was NEVER followed
                self.assertEqual([h["path"] for h in hits], ["/ok", "/redirect"])
                self.assertEqual(hits[0]["host"], f"127.0.0.1:{port}")
                self.assertEqual(hits[0]["auth"], f"Bearer {CANARY_API_KEY}")
                self.assertIn(CANARY_AUDIO_BYTES, hits[0]["body"])
        finally:
            server.shutdown()
            server.server_close()

    async def test_api_key_with_header_injection_is_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            audio_path = Path(td) / "voice.ogg"
            audio_path.write_bytes(b"OggS")
            cfg = muse_stt.STTConfig(
                enabled=True,
                provider="openai_compatible",
                api_key_env="TEST_MUSE_STT_KEY",
            )
            with patch.dict(os.environ, {"TEST_MUSE_STT_KEY": "sk-good\r\nX-Evil: 1"}, clear=False), \
                 patch.object(muse_stt, "_default_resolver", _fake_dns("93.184.216.34")):
                self.assertIsNone(await muse_stt.transcribe_audio(audio_path, cfg))


class STTLocalCmdTests(unittest.IsolatedAsyncioTestCase):
    async def test_local_cmd_success_and_no_shell_injection(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            # Filename with shell metacharacters; must be passed as ONE literal argv element
            tricky_name = "voice; echo PWNED $(id) 'quoted'.ogg"
            audio_path = Path(td) / tricky_name
            audio_path.write_bytes(b"OggS-local-audio")

            script = (
                "import sys, pathlib; "
                "assert len(sys.argv) == 2; "
                "p = pathlib.Path(sys.argv[1]); "
                "print('ok:' + p.name + ':' + str(p.stat().st_size))"
            )
            cfg = muse_stt.STTConfig(
                enabled=True,
                provider="local_cmd",
                command=(sys.executable, "-c", script, "{file}"),
                timeout_sec=10.0,
            )
            transcript = await muse_stt.transcribe_audio(audio_path, cfg)
            self.assertEqual(transcript, f"ok:{tricky_name}:{len(b'OggS-local-audio')}")

    async def test_local_cmd_truncates_large_stdout_and_sanitizes_control_chars(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            audio_path = Path(td) / "voice.ogg"
            audio_path.write_bytes(b"OggS")

            script = "import sys; sys.stdout.write('\\x00\\x07' + 'A' * 100000)"
            cfg = muse_stt.STTConfig(
                enabled=True,
                provider="local_cmd",
                command=(sys.executable, "-c", script, "{file}"),
                timeout_sec=10.0,
                max_transcript_chars=128,
            )
            transcript = await muse_stt.transcribe_audio(audio_path, cfg)
            self.assertIsNotNone(transcript)
            self.assertEqual(transcript, "A" * 128)

    async def test_local_cmd_nonzero_exit_returns_none_and_hides_stderr(self) -> None:
        capture = _LogCapture()
        muse_stt.log.addHandler(capture)
        try:
            with tempfile.TemporaryDirectory() as td:
                audio_path = Path(td) / "voice.ogg"
                audio_path.write_bytes(b"OggS")

                script = f"import sys; sys.stderr.write('{CANARY_API_KEY}\\n'); sys.exit(7)"
                cfg = muse_stt.STTConfig(
                    enabled=True,
                    provider="local_cmd",
                    command=(sys.executable, "-c", script, "{file}"),
                    timeout_sec=10.0,
                )
                result = await muse_stt.transcribe_audio(audio_path, cfg)
                self.assertIsNone(result)
                logs = "\n".join(capture.messages)
                self.assertIn("local_cmd_exit:7", logs)
                self.assertNotIn(CANARY_API_KEY, logs)
        finally:
            muse_stt.log.removeHandler(capture)

    async def test_local_cmd_timeout_kills_subprocess_and_returns_none(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            audio_path = Path(td) / "voice.ogg"
            audio_path.write_bytes(b"OggS")

            script = "import time; time.sleep(30)"
            cfg = muse_stt.STTConfig(
                enabled=True,
                provider="local_cmd",
                command=(sys.executable, "-c", script, "{file}"),
                timeout_sec=0.3,
            )
            started = asyncio.get_running_loop().time()
            result = await muse_stt.transcribe_audio(audio_path, cfg)
            elapsed = asyncio.get_running_loop().time() - started
            self.assertIsNone(result)
            self.assertLess(elapsed, 3.0)

    async def test_local_cmd_rejects_symlink_empty_and_oversized_files(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            real_audio = Path(td) / "real.ogg"
            real_audio.write_bytes(b"OggS")
            link = Path(td) / "link.ogg"
            link.symlink_to(real_audio)
            empty = Path(td) / "empty.ogg"
            empty.write_bytes(b"")
            big = Path(td) / "big.ogg"
            big.write_bytes(b"x" * 64)

            cfg = muse_stt.STTConfig(
                enabled=True,
                provider="local_cmd",
                command=(sys.executable, "-c", "print('should-not-run')", "{file}"),
                max_bytes=16,
            )
            for bad in (link, empty, big, Path(td)):
                with self.subTest(bad=bad.name):
                    self.assertIsNone(await muse_stt.transcribe_audio(bad, cfg))

    async def test_local_cmd_missing_executable_returns_none(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            audio_path = Path(td) / "voice.ogg"
            audio_path.write_bytes(b"OggS")
            cfg = muse_stt.STTConfig(
                enabled=True,
                provider="local_cmd",
                command=("/nonexistent/whisper-cli-missing-binary", "{file}"),
                timeout_sec=5.0,
            )
            self.assertIsNone(await muse_stt.transcribe_audio(audio_path, cfg))


if __name__ == "__main__":
    unittest.main()
