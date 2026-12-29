"""Offline tests for the keep-alive Telegram HTTP connection pool (tg_api).

Uses a local HTTP/1.1 server to verify:
1. Sequential Bot API calls (including sendMessage) reuse one TCP connection.
2. A server-closed idle connection is evicted before writing the next request.
3. An idempotent request retries once on a fresh socket after an in-flight stale disconnect.
4. A non-idempotent send (JSON sendMessage and multipart sendPhoto) does NOT retry after write.
5. A partially-read response is never reused and closes its socket immediately.
6. A checked-out connection cannot be stolen by another thread before close().
7. MAX_IDLE eviction closes evicted sockets (zero FD leak).
8. client.close() and Gateway.run() shutdown close pooled connections.
9. Proxy-Authorization is preserved for plain HTTP proxies and moved for CONNECT tunnels.
10. HTTPError (400) and redirects (302) close their sockets without pooling.
11. Concurrent calls each get their own connection and all succeed.
"""

from __future__ import annotations

import http.client
import http.server
import json
import sys
import tempfile
import threading
import time
import unittest
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest import mock

GATEWAY_DIR = Path(__file__).resolve().parent.parent
TESTS_DIR = Path(__file__).resolve().parent
for _p in (GATEWAY_DIR, TESTS_DIR):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

import tg_api  # noqa: E402
from test_p1_telegram_ux import _make_gateway  # noqa: E402

TOKEN = "123456:KEEPALIVE_TEST_TOKEN_ABCDEFG"


class _Server:
    def __init__(
        self,
        *,
        close_after_each: bool = False,
        drop_second_on_conn: bool = False,
        status_code: int = 200,
        redirect_to: str | None = None,
        barrier: threading.Barrier | None = None,
    ) -> None:
        self.connections: list[tuple[str, int]] = []
        self.requests: list[str] = []
        self.closed_events: list[threading.Event] = []
        self._lock = threading.Lock()
        self._drop_done = False
        outer = self

        class Handler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def setup(self) -> None:
                super().setup()
                self._req_count = 0
                with outer._lock:
                    outer.connections.append(self.client_address)
                    self._closed_evt = threading.Event()
                    outer.closed_events.append(self._closed_evt)

            def finish(self) -> None:
                try:
                    super().finish()
                finally:
                    self._closed_evt.set()

            def do_POST(self) -> None:
                self._req_count += 1
                length = int(self.headers.get("Content-Length", "0") or 0)
                if length:
                    self.rfile.read(length)
                with outer._lock:
                    outer.requests.append(self.path)
                    should_drop = (
                        drop_second_on_conn
                        and self._req_count >= 2
                        and not outer._drop_done
                    )
                    if should_drop:
                        outer._drop_done = True
                if should_drop:
                    self.close_connection = True
                    return
                if barrier is not None:
                    try:
                        barrier.wait(timeout=5.0)
                    except threading.BrokenBarrierError:
                        pass
                if redirect_to is not None:
                    body = b""
                    self.send_response(302)
                    self.send_header("Location", redirect_to)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                if status_code != 200:
                    body = json.dumps({"ok": False, "description": "bad request"}).encode()
                    self.send_response(status_code)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return
                if self.path.endswith("/bigBody"):
                    body = b'{"ok": true, "result": "' + b"x" * 65536 + b'"}'
                else:
                    body = json.dumps({"ok": True, "result": {"path": self.path}}).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                if close_after_each:
                    self.close_connection = True

            def log_message(self, format, *args):  # noqa: A002
                pass

        self.httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.httpd.daemon_threads = True
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()
        self.base = f"http://127.0.0.1:{self.httpd.server_port}"

    def wait_closed(self, index: int, timeout: float = 5.0) -> None:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            with self._lock:
                evt = self.closed_events[index] if index < len(self.closed_events) else None
            if evt is not None and evt.wait(timeout=0.05):
                return
            time.sleep(0.01)
        raise AssertionError(f"Server connection {index} did not close within {timeout}s")

    def close(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()


class _FakeConn:
    """Minimal HTTPConnection stand-in to inspect headers/tunnel handling."""

    instances: list["_FakeConn"] = []

    def __init__(self, host: str, timeout: float | None = None, **_kwargs) -> None:
        self.host = host
        self.timeout = timeout
        self.debuglevel = 0
        self.tunnel_host: str | None = None
        self.tunnel_headers: dict[str, str] | None = None
        self.sent_headers: dict[str, str] = {}
        self.sock = None
        self.closed = False
        self.instances.append(self)

    def set_debuglevel(self, level: int) -> None:
        self.debuglevel = level

    def set_tunnel(self, host: str, port: int | None = None, headers: dict[str, str] | None = None) -> None:
        self.tunnel_host = host
        self.tunnel_headers = dict(headers or {})

    def request(self, method: str, url: str, body=None, headers=None, encode_chunked=False) -> None:
        self.sent_headers = dict(headers or {})

    def getresponse(self):
        class _Resp:
            status = 200
            reason = "OK"
            will_close = True
            chunked = False
            length = 0
            headers = {}
            closed = False

            def isclosed(self) -> bool:
                return self.closed

            def close(self) -> None:
                self.closed = True

            def info(self):
                return self.headers

        return _Resp()

    def close(self) -> None:
        self.closed = True


class KeepAlivePoolTests(unittest.TestCase):
    def _client(self, server: _Server) -> tg_api.TelegramClient:
        client = tg_api.TelegramClient(TOKEN, server.base, allow_insecure_localhost=True)
        self.addCleanup(client.close)
        return client

    def _pool_key_and_idle(self, client: tg_api.TelegramClient) -> tuple[tuple, list]:
        pool = client._http_handler._pool
        with pool._lock:
            items = [(k, list(v)) for k, v in pool._idle.items()]
        if not items:
            return (), []
        return items[0]

    def _wait_idle_unhealthy(self, client: tg_api.TelegramClient, timeout: float = 2.0) -> None:
        pool = client._http_handler._pool
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            with pool._lock:
                conns = [c for entries in pool._idle.values() for c, _ in entries]
            if conns and all(not pool._is_socket_healthy(c) for c in conns):
                return
            time.sleep(0.01)

    def test_sequential_calls_reuse_one_connection(self) -> None:
        server = _Server()
        self.addCleanup(server.close)
        client = self._client(server)
        for i in range(5):
            method = "getMe" if i % 2 == 0 else "sendMessage"
            result = client._post_sync(method, {"i": i}, timeout=5.0)
            self.assertTrue(result["path"].endswith(f"/{method}"))
        self.assertEqual(len(server.requests), 5)
        self.assertEqual(len(server.connections), 1)

    def test_server_closed_idle_connection_evicted_before_send(self) -> None:
        server = _Server(close_after_each=True)
        self.addCleanup(server.close)
        client = self._client(server)
        for i in range(3):
            result = client._post_sync("sendMessage", {"i": i}, timeout=5.0, max_attempts=1)
            self.assertTrue(result["path"].endswith("/sendMessage"))
            server.wait_closed(i)
            self._wait_idle_unhealthy(client)
        self.assertEqual(len(server.requests), 3)
        self.assertEqual(len(server.connections), 3)

    def test_idempotent_method_retries_on_in_flight_stale_disconnect(self) -> None:
        server = _Server(drop_second_on_conn=True)
        self.addCleanup(server.close)
        client = self._client(server)
        first = client._post_sync("getMe", {}, timeout=5.0, max_attempts=1)
        self.assertTrue(first["path"].endswith("/getMe"))
        # Server drops the reused socket after reading request #2; getMe/editMessageText retry once.
        second = client._post_sync("editMessageText", {"text": "ok"}, timeout=5.0, max_attempts=1)
        self.assertTrue(second["path"].endswith("/editMessageText"))
        self.assertEqual(len(server.connections), 2)
        self.assertEqual(len(server.requests), 3)

    def test_non_idempotent_send_does_not_retry_after_write(self) -> None:
        for method in ("sendMessage", "sendPhoto"):
            with self.subTest(method=method):
                server = _Server(drop_second_on_conn=True)
                self.addCleanup(server.close)
                client = self._client(server)
                client._post_sync("getMe", {}, timeout=5.0, max_attempts=1)
                with self.assertRaises(RuntimeError):
                    if method == "sendPhoto":
                        client._post_multipart_sync(
                            "sendPhoto",
                            {"chat_id": 1},
                            {"photo": ("a.png", b"png", "image/png")},
                            timeout=5.0,
                        )
                    else:
                        client._post_sync("sendMessage", {"text": "hi"}, timeout=5.0, max_attempts=1)
                # 1 warmup + 1 send attempt only (NO duplicate retry).
                self.assertEqual(len(server.requests), 2)
                self.assertEqual(len(server.connections), 1)

    def test_partially_read_response_is_not_reused_and_socket_closed(self) -> None:
        server = _Server()
        self.addCleanup(server.close)
        client = self._client(server)
        pool = client._http_handler._pool
        req = urllib.request.Request(
            f"{server.base}/bot{TOKEN}/bigBody",
            data=b"{}",
            method="POST",
            headers={"Content-Type": "application/json"},
        )
        with client._opener.open(req, timeout=5.0) as resp:
            resp.read(10)
            self.assertEqual(len(pool._checked_out), 1)
            conn = next(iter(pool._checked_out))
        self.assertIsNone(conn.sock)
        self.assertEqual(len(pool._checked_out), 0)
        self.assertEqual(len(pool._idle), 0)
        result = client._post_sync("getMe", {}, timeout=5.0)
        self.assertTrue(result["path"].endswith("/getMe"))
        self.assertEqual(len(server.connections), 2)

    def test_checked_out_connection_not_stolen_before_close(self) -> None:
        server = _Server()
        self.addCleanup(server.close)
        client = self._client(server)
        pool = client._http_handler._pool
        read_done = threading.Event()
        allow_close = threading.Event()
        errors: list[BaseException] = []

        def holder() -> None:
            try:
                req = urllib.request.Request(
                    f"{server.base}/bot{TOKEN}/getMe",
                    data=b"{}",
                    method="POST",
                    headers={"Content-Type": "application/json"},
                )
                with client._opener.open(req, timeout=5.0) as resp:
                    resp.read()
                    self.assertTrue(resp._resp.isclosed())
                    self.assertFalse(resp.closed)
                    self.assertEqual(len(pool._checked_out), 1)
                    self.assertEqual(len(pool._idle), 0)
                    read_done.set()
                    allow_close.wait(timeout=5.0)
            except BaseException as exc:
                errors.append(exc)
                read_done.set()

        t1 = threading.Thread(target=holder)
        t1.start()
        self.assertTrue(read_done.wait(timeout=5.0))
        self.assertEqual(errors, [])
        # While t1 has finished reading but has not exited `with resp:`, t2 must use a new socket.
        client._post_sync("getMe", {}, timeout=5.0)
        self.assertEqual(len(server.connections), 2)
        allow_close.set()
        t1.join(timeout=5.0)
        self.assertEqual(errors, [])
        self.assertEqual(len(pool._checked_out), 0)
        # After t1 returns its connection, a third call reuses one of the 2 pooled sockets.
        client._post_sync("getMe", {}, timeout=5.0)
        self.assertEqual(len(server.connections), 2)

    def test_max_idle_eviction_closes_evicted_sockets(self) -> None:
        barrier = threading.Barrier(5)
        server = _Server(barrier=barrier)
        self.addCleanup(server.close)
        client = self._client(server)
        pool = client._http_handler._pool
        tracked_conns: list[http.client.HTTPConnection] = []
        orig_track = pool.track_checkout

        def _record_track(conn):
            tracked_conns.append(conn)
            return orig_track(conn)

        with (
            mock.patch.object(pool, "MAX_IDLE", 2),
            mock.patch.object(pool, "track_checkout", side_effect=_record_track),
            ThreadPoolExecutor(max_workers=5) as executor,
        ):
            results = list(
                executor.map(
                    lambda i: client._post_sync("getMe", {"i": i}, timeout=5.0),
                    range(5),
                )
            )
        self.assertEqual(len(results), 5)
        self.assertEqual(len(tracked_conns), 5)
        self.assertEqual(len(pool._checked_out), 0)
        key, idle = self._pool_key_and_idle(client)
        self.assertTrue(key)
        self.assertEqual(len(idle), 2)
        idle_conns = {c for c, _ in idle}
        evicted = [c for c in tracked_conns if c not in idle_conns]
        self.assertEqual(len(evicted), 3)
        for conn in evicted:
            self.assertIsNone(conn.sock)

    def test_close_all_closes_idle_sockets_and_blocks_reuse(self) -> None:
        server = _Server()
        self.addCleanup(server.close)
        client = self._client(server)
        pool = client._http_handler._pool
        client._post_sync("getMe", {}, timeout=5.0)
        _key, idle = self._pool_key_and_idle(client)
        self.assertEqual(len(idle), 1)
        conn = idle[0][0]
        client.close()
        self.assertIsNone(conn.sock)
        self.assertEqual(len(pool._idle), 0)
        self.assertEqual(len(pool._checked_out), 0)
        self.assertIsNone(pool.acquire(_key))

    def test_proxy_authorization_preserved_for_plain_http_proxy_and_moved_for_tunnel(self) -> None:
        _FakeConn.instances.clear()
        handler = tg_api._KeepAliveHTTPHandler()
        self.addCleanup(handler._pool.close_all)

        plain_req = urllib.request.Request(
            f"http://api.telegram.org/bot{TOKEN}/getMe",
            data=b"{}",
            method="POST",
            headers={"Proxy-Authorization": "Basic abc123"},
        )
        plain_req.timeout = 5.0
        with tg_api._keepalive_open(handler, _FakeConn, plain_req) as _resp:
            pass
        plain_conn = _FakeConn.instances[-1]
        self.assertIsNone(plain_conn.tunnel_host)
        self.assertEqual(plain_conn.sent_headers.get("Proxy-Authorization"), "Basic abc123")

        tunnel_req = urllib.request.Request(
            f"https://api.telegram.org/bot{TOKEN}/getMe",
            data=b"{}",
            method="POST",
            headers={"Proxy-Authorization": "Basic xyz789"},
        )
        tunnel_req.set_proxy("proxy.example.com:3128", "http")
        tunnel_req.timeout = 5.0
        with tg_api._keepalive_open(handler, _FakeConn, tunnel_req) as _resp:
            pass
        tunnel_conn = _FakeConn.instances[-1]
        self.assertEqual(tunnel_conn.tunnel_host, "api.telegram.org")
        self.assertEqual(tunnel_conn.tunnel_headers, {"Proxy-Authorization": "Basic xyz789"})
        self.assertNotIn("Proxy-Authorization", tunnel_conn.sent_headers)

    def test_http_error_and_redirect_close_connection_without_pooling(self) -> None:
        for kwargs, expected_msg in (
            ({"status_code": 400}, "Telegram HTTP 400"),
            ({"redirect_to": "https://evil.example/steal"}, "Telegram HTTP 302"),
        ):
            with self.subTest(**kwargs):
                server = _Server(**kwargs)
                self.addCleanup(server.close)
                client = self._client(server)
                pool = client._http_handler._pool
                tracked: list[http.client.HTTPConnection] = []
                orig_track = pool.track_checkout

                def _record_track(conn, _t=tracked, _orig=orig_track):
                    _t.append(conn)
                    return _orig(conn)

                with (
                    mock.patch.object(pool, "track_checkout", side_effect=_record_track),
                    self.assertRaisesRegex(RuntimeError, expected_msg),
                ):
                    client._post_sync("getMe", {}, timeout=5.0, max_attempts=1)
                self.assertEqual(len(tracked), 1)
                self.assertIsNone(tracked[0].sock)
                self.assertEqual(len(pool._idle), 0)
                self.assertEqual(len(pool._checked_out), 0)

    def test_concurrent_calls_succeed(self) -> None:
        server = _Server()
        self.addCleanup(server.close)
        client = self._client(server)
        with ThreadPoolExecutor(max_workers=6) as pool:
            results = list(
                pool.map(
                    lambda i: client._post_sync("getMe", {"i": i}, timeout=5.0),
                    range(24),
                )
            )
        self.assertEqual(len(results), 24)
        self.assertEqual(len(server.requests), 24)
        self.assertLessEqual(len(server.connections), 24)


class GatewayShutdownPoolTests(unittest.IsolatedAsyncioTestCase):
    async def test_gateway_shutdown_closes_telegram_client_pools(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            gateway, rt, tg = _make_gateway(Path(tmp))
            closed: list[int] = []
            tg.close = lambda: closed.append(1)  # type: ignore[attr-defined]
            gateway.runtimes = [rt]
            gateway.stop_event.set()

            async def _noop(*_args, **_kwargs) -> None:
                return None

            gateway._resume_open_turns = _noop  # type: ignore[method-assign]
            gateway._poll_account = _noop  # type: ignore[method-assign]
            gateway._idle_watchdog = _noop  # type: ignore[method-assign]
            gateway._callback_claim_renewal_loop = _noop  # type: ignore[method-assign]
            gateway._redelivery_loop = _noop  # type: ignore[method-assign]
            gateway._native_approval_card_loop = _noop  # type: ignore[method-assign]
            await gateway.run()
            self.assertEqual(closed, [1])


if __name__ == "__main__":
    unittest.main()
