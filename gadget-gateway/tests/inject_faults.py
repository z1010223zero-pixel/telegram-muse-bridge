#!/usr/bin/env python3
"""Deterministic fault injection for the Telegram <-> Muse gateway.

Runs the REAL gateway process from /opt/... against a fake Bot API and a fake
musegadget unix socket, so the three failure modes the reviewer asked for can be
reproduced without touching production bots or the real Muse cloud.

  A) crash before the inbound request is durable  -> update must be redelivered
  B) body received, Telegram send fails, restart -> body must be redelivered
  C) restart while the subscription is down 60s  -> events must still arrive
"""
from __future__ import annotations

import json
import os
import queue
import shutil
import signal
import socket
import sqlite3
import subprocess
import sys
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

ROOT = "/tmp/gw-inject"
GW = os.environ.get(
    "GW_PY", "/opt/telegram-muse-bridge/gadget-gateway/tg_muse_ondemand_gateway.py"
)
PORT = 18081
CHAT = 4242
TOKEN = "123456:FAKE-TOKEN"

LOG_LOCK = threading.Lock()


def log(msg: str) -> None:
    with LOG_LOCK:
        print(f"[{time.strftime('%H:%M:%S')}] {msg}", flush=True)


# --------------------------------------------------------------------------- #
# Fake Telegram Bot API
# --------------------------------------------------------------------------- #
class FakeTG:
    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.updates: list[dict] = []
        self.next_update_id = 5000
        self.next_msg_id = 9000
        self.sent: list[str] = []
        self.send_mode = "ok"
        self.send_calls = 0
        self.confirmed = 0
        self.polls = 0

    def push(self, text: str) -> int:
        with self.lock:
            self.next_update_id += 1
            self.next_msg_id += 1
            uid = self.next_update_id
            self.updates.append({
                "update_id": uid,
                "message": {
                    "message_id": self.next_msg_id,
                    "date": int(time.time()),
                    "chat": {"id": CHAT, "type": "private"},
                    "from": {"id": CHAT, "is_bot": False, "first_name": "Tester"},
                    "text": text,
                },
            })
            return uid

    def take(self, offset: int | None) -> list[dict]:
        deadline = time.time() + 2.0
        while True:
            with self.lock:
                if offset is not None:
                    self.confirmed = max(self.confirmed, offset)
                    self.updates = [u for u in self.updates if u["update_id"] >= offset]
                self.polls += 1
                if self.updates:
                    return list(self.updates)
            if time.time() > deadline:
                return []
            time.sleep(0.05)


TG = FakeTG()


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *args) -> None:  # silence per-request noise
        pass

    def _json(self, code: int, payload: dict) -> None:
        body = json.dumps(payload).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:
        path = self.path.split("?")[0]
        if path == "/ctl/sent":
            with TG.lock:
                self._json(200, {"sent": TG.sent, "calls": TG.send_calls,
                                 "confirmed": TG.confirmed, "polls": TG.polls})
        elif path == "/ctl/mode":
            with TG.lock:
                self._json(200, {"mode": TG.send_mode})
        else:
            self._json(404, {"ok": False})

    def do_POST(self) -> None:
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length) if length else b"{}"
        try:
            payload = json.loads(raw or b"{}")
        except Exception:
            payload = {}
        path = self.path.split("?")[0]
        if path.startswith("/ctl/"):
            return self._control(path, payload)
        method = path.rsplit("/", 1)[-1]
        if method == "getMe":
            return self._json(200, {"ok": True, "result": {
                "id": 777, "is_bot": True, "first_name": "Fake",
                "username": "fake_gateway_bot"}})
        if method == "getUpdates":
            return self._json(200, {"ok": True,
                                    "result": TG.take(payload.get("offset"))})
        if method == "sendMessage":
            with TG.lock:
                TG.send_calls += 1
                if TG.send_mode == "fail":
                    return self._json(500, {"ok": False, "description": "simulated outage"})
                TG.next_msg_id += 1
                TG.sent.append(payload.get("text") or "")
                mid = TG.next_msg_id
            return self._json(200, {"ok": True, "result": {
                "message_id": mid, "date": int(time.time()),
                "chat": {"id": CHAT, "type": "private"},
                "text": payload.get("text") or ""}})
        if method in ("editMessageText", "deleteMessage", "sendChatAction",
                      "answerCallbackQuery", "setMessageReaction"):
            return self._json(200, {"ok": True, "result": True})
        return self._json(200, {"ok": True, "result": True})

    def _control(self, path: str, payload: dict) -> None:
        if path == "/ctl/push":
            uid = TG.push(payload.get("text") or "ping")
            return self._json(200, {"ok": True, "update_id": uid})
        if path == "/ctl/send_mode":
            with TG.lock:
                TG.send_mode = payload.get("mode") or "ok"
            return self._json(200, {"ok": True, "mode": TG.send_mode})
        if path == "/ctl/reset":
            with TG.lock:
                TG.updates.clear()
                TG.sent.clear()
                TG.send_calls = 0
                TG.send_mode = "ok"
            return self._json(200, {"ok": True})
        return self._json(404, {"ok": False})


# --------------------------------------------------------------------------- #
# Fake musegadget unix socket
# --------------------------------------------------------------------------- #
class FakeMuse:
    def __init__(self, path: str) -> None:
        self.path = path
        self.down = False
        self.auto = True
        self.reply_text = "fake reply"
        self.seq = 100
        self.subs: list[queue.Queue] = []
        self.acks: list[dict] = []
        self.lock = threading.Lock()
        self.srv: socket.socket | None = None
        self._bind()
        threading.Thread(target=self._accept_loop, daemon=True).start()

    def _bind(self) -> None:
        try:
            os.unlink(self.path)
        except FileNotFoundError:
            pass
        srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        srv.bind(self.path)
        srv.listen(16)
        self.srv = srv

    def _accept_loop(self) -> None:
        while True:
            srv = self.srv
            if srv is None:
                time.sleep(0.1)
                continue
            try:
                conn, _ = srv.accept()
            except OSError:
                time.sleep(0.1)
                continue
            if self.down:
                conn.close()
                continue
            threading.Thread(target=self._handle, args=(conn,), daemon=True).start()

    def set_down(self, down: bool) -> None:
        self.down = down
        if down:
            # Existing subscriptions must die so the gateway sees a real gap.
            for q in list(self.subs):
                q.put(None)
            self.subs.clear()

    def _handle(self, conn: socket.socket) -> None:
        f = conn.makefile("rwb")
        try:
            line = f.readline()
            if not line:
                return
            req = json.loads(line)
            if req.get("op") == "subscribe_chat":
                f.write(b'{"type":"ready"}\n')
                f.flush()
                q: queue.Queue = queue.Queue()
                with self.lock:
                    self.subs.append(q)
                while True:
                    ev = q.get()
                    if ev is None:
                        break
                    f.write((json.dumps(ev) + "\n").encode())
                    f.flush()
                return
            seq = self.seq
            self.seq += 1
            with self.lock:
                n = len(self.acks) + 1
                self.acks.append({"request": req, "message_id": f"u{n}"})
            ack = {"ok": True, "message_id": f"u{n}", "seq": seq,
                   "session_id": req.get("session_id")}
            f.write((json.dumps(ack) + "\n").encode())
            f.flush()
            if self.auto:
                threading.Thread(
                    target=self.emit_reply,
                    args=(ack["message_id"], self.reply_text),
                    kwargs={"session_id": req.get("session_id"), "delay": 0.4},
                    daemon=True,
                ).start()
        except Exception as exc:
            log(f"fake muse error: {exc}")
        finally:
            try:
                f.close()
            except Exception:
                pass
            try:
                conn.close()
            except Exception:
                pass

    def _broadcast(self, event: dict) -> None:
        inner = event.get("event") or {}
        log(f"  muse emit seq={inner.get('seq')} name={inner.get('event')} subs={len(self.subs)}")
        for q in list(self.subs):
            q.put(event)

    def emit_terminal(self, parent_id: str, session_id: str | None = None) -> None:
        self._send_event("task.status", {"status": "completed",
                                         "task_id": f"t-{uuid.uuid4().hex[:6]}",
                                         "reply_to_message_id": parent_id}, session_id)

    def emit_text(self, parent_id: str, text: str,
                  session_id: str | None = None) -> None:
        mid = f"m-{uuid.uuid4().hex[:8]}"
        self._send_event("delta.message_start", {"message_id": mid,
                                                 "reply_to_message_id": parent_id,
                                                 "role": "assistant"}, session_id)
        self._send_event("delta.text_append", {"message_id": mid,
                                               "reply_to_message_id": parent_id,
                                               "role": "assistant", "text": text},
                         session_id)
        self._send_event("delta.message_done", {"message_id": mid,
                                                "reply_to_message_id": parent_id,
                                                "role": "assistant"}, session_id)

    def _send_event(self, name: str, payload: dict,
                    session_id: str | None) -> None:
        with self.lock:
            seq = self.seq
            self.seq += 1
        record = {"type": "event", "seq": seq, "event": name, "payload": payload}
        if session_id:
            record["session_id"] = session_id
            payload.setdefault("session_id", session_id)
        self._broadcast({"type": "chat_event", "event": record})

    def emit_reply(self, parent_id: str, text: str,
                   session_id: str | None = None, delay: float = 0.0) -> None:
        if delay:
            time.sleep(delay)
        self._send_event("agent.status", {"status": "running",
                                          "activity_code": "working"}, session_id)
        self.emit_text(parent_id, text, session_id)
        self.emit_terminal(parent_id, session_id)


# --------------------------------------------------------------------------- #
# Gateway process control
# --------------------------------------------------------------------------- #
class Harness:
    def __init__(self, name: str) -> None:
        self.dir = os.path.join(ROOT, name)
        shutil.rmtree(self.dir, ignore_errors=True)
        os.makedirs(self.dir, exist_ok=True)
        self.sock = os.path.join(self.dir, "muse.sock")
        self.cfg = os.path.join(self.dir, "config.json")
        self.log = os.path.join(self.dir, "gw.log")
        self.proc: subprocess.Popen | None = None
        self.muse: FakeMuse | None = None

    def start_muse(self, auto: bool = True, down: bool = False) -> FakeMuse:
        if self.muse is None:
            self.muse = FakeMuse(self.sock)
        self.muse.auto = auto
        self.muse.set_down(down)
        if down and self.muse.srv is not None:
            self.muse.srv.close()
            self.muse.srv = None
        if not down and self.muse.srv is None:
            self.muse._bind()
        return self.muse

    def write_config(self, start_cmd: list[str], is_active_cmd: list[str],
                     notify_on_wake: bool = False) -> None:
        cfg = {
            "allowed_user_ids": [CHAT],
            "allowed_chat_ids": [CHAT],
            "poll_timeout_sec": 2,
            "state_file": os.path.join(self.dir, "state.json"),
            "turn_db": os.path.join(self.dir, "turns.sqlite3"),
            "telegram_api_base": f"http://127.0.0.1:{PORT}",
            "allow_insecure_localhost": True,
            "accounts": [{
                "name": "fake",
                "bot_token": TOKEN,
                "socket_path": self.sock,
                "systemd_unit": "fake-muse.service",
                "idle_timeout_sec": 3600,
                "wake_timeout_sec": 40,
                "notify_on_wake": notify_on_wake,
                "start_cmd": start_cmd,
                "stop_cmd": ["true"],
                "is_active_cmd": is_active_cmd,
            }],
        }
        with open(self.cfg, "w", encoding="utf-8") as fh:
            json.dump(cfg, fh, ensure_ascii=False, indent=2)
        os.chmod(self.cfg, 0o600)

    def start_gw(self) -> None:
        out = open(self.log, "a", encoding="utf-8")
        self.proc = subprocess.Popen(
            [sys.executable, GW, "--config", self.cfg],
            stdout=out, stderr=subprocess.STDOUT,
            preexec_fn=os.setsid,
        )
        log(f"gateway pid={self.proc.pid} log={self.log}")

    def wait_log(self, needle: str, timeout: float = 30.0) -> bool:
        return self.wait_log_since(0, needle, timeout)

    def log_size(self) -> int:
        try:
            return os.path.getsize(self.log)
        except FileNotFoundError:
            return 0

    def wait_log_since(self, offset: int, needle: str, timeout: float = 30.0) -> bool:
        deadline = time.time() + timeout
        while time.time() < deadline:
            try:
                with open(self.log, encoding="utf-8", errors="replace") as fh:
                    fh.seek(offset)
                    if needle in fh.read():
                        return True
            except FileNotFoundError:
                pass
            time.sleep(0.2)
        return False

    def kill(self, sig: int = signal.SIGKILL) -> None:
        if self.proc and self.proc.poll() is None:
            try:
                os.killpg(os.getpgid(self.proc.pid), sig)
            except ProcessLookupError:
                pass
            try:
                self.proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                pass
        self.proc = None

    def db_rows(self, sql: str, args: tuple = ()) -> list[tuple]:
        path = os.path.join(self.dir, "turns.sqlite3")
        if not os.path.exists(path):
            return []
        con = sqlite3.connect(path)
        try:
            return con.execute(sql, args).fetchall()
        finally:
            con.close()

    def state(self) -> dict:
        path = os.path.join(self.dir, "state.json")
        if not os.path.exists(path):
            return {}
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)


def tg_sent() -> list[str]:
    with TG.lock:
        return list(TG.sent)


def push(text: str) -> None:
    TG.push(text)
    log(f"pushed: {text}")


def wait_for(pred, timeout: float, label: str, step: float = 0.3) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        if pred():
            return True
        time.sleep(step)
    log(f"TIMEOUT waiting for {label}")
    return False


def reset_tg() -> None:
    with TG.lock:
        TG.updates.clear()
        TG.sent.clear()
        TG.send_calls = 0
        TG.send_mode = "ok"


# --------------------------------------------------------------------------- #
# Scenarios
# --------------------------------------------------------------------------- #
def scenario_a() -> bool:
    log("=== A: crash before the inbound request is durable ===")
    reset_tg()
    h = Harness("a")
    # Muse socket stays DOWN so ensure_awake() blocks inside start_cmd for 20s,
    # which guarantees the SIGKILL lands before create_turn().
    h.start_muse(auto=True, down=True)
    h.write_config(["sleep", "20"], ["false"])
    h.start_gw()
    if not h.wait_log("Telegram bot online", 25):
        log("gateway never came online")
        h.kill()
        return False
    push("A-ping")
    time.sleep(1.0)
    h.kill()
    turns_after_kill = h.db_rows("SELECT COUNT(*) FROM turns") if h.db_rows(
        "SELECT name FROM sqlite_master WHERE type='table' AND name='turns'") else [(0,)]
    offsets_after_kill = h.state().get("offsets", {})
    log(f"after kill: turns={turns_after_kill[0][0]} offsets={offsets_after_kill}")

    # Restart with a healthy muse and a fast no-op wake.
    h.start_muse(auto=True, down=False)
    h.write_config(["true"], ["true"])
    h.start_gw()
    ok = wait_for(lambda: any("fake reply" in s for s in tg_sent()), 30,
                  "reply after restart")
    turns = h.db_rows("SELECT status, user_tg_msg_id FROM turns")
    confirmed = h.state().get("offsets", {})
    log(f"after restart: turns={turns} offsets={confirmed} sent={tg_sent()}")
    h.kill()
    return bool(ok and len(turns) == 1 and confirmed.get("fake", 0) > 5001)


def scenario_b() -> bool:
    log("=== B: body received, Telegram send fails, restart ===")
    reset_tg()
    h = Harness("b")
    h.start_muse(auto=True, down=False)
    h.write_config(["true"], ["true"])
    with TG.lock:
        TG.send_mode = "fail"
    h.start_gw()
    if not h.wait_log("Telegram bot online", 25):
        log("gateway never came online")
        h.kill()
        return False
    push("B-ping")
    # Wait until the turn reaches a terminal state with the body stored.
    ok = wait_for(
        lambda: bool(h.db_rows(
            "SELECT reply_text FROM turns WHERE status IN ('finished','empty')")),
        40, "turn finished with body")
    body = h.db_rows("SELECT reply_text FROM turns WHERE status IN ('finished','empty')")
    log(f"body stored: {body}")
    time.sleep(2.0)
    sent_while_failing = tg_sent()
    h.kill()
    with TG.lock:
        TG.send_mode = "ok"
    h.start_gw()
    ok2 = wait_for(lambda: any("fake reply" in s for s in tg_sent()), 40,
                   "redelivery after restart")
    log(f"sent while failing={sent_while_failing} sent after restart={tg_sent()}")
    h.kill()
    return bool(ok and ok2 and not any("fake reply" in s for s in sent_while_failing))


def scenario_c() -> bool:
    log("=== C: restart while the subscription is down for 60s ===")
    reset_tg()
    h = Harness("c")
    muse = h.start_muse(auto=False, down=False)   # ACK, but no events yet
    h.write_config(["true"], ["true"])
    h.start_gw()
    if not h.wait_log("Telegram bot online", 25):
        log("gateway never came online")
        h.kill()
        return False
    push("C-ping")
    ok_ack = wait_for(
        lambda: bool(h.db_rows(
            "SELECT status FROM turns WHERE status IN ('submitted','resumed')")),
        30, "turn submitted")
    ack_id = muse.acks[-1] if muse.acks else None
    log(f"ack={ack_id}")
    h.kill()

    muse.set_down(True)
    mark = h.log_size()
    h.write_config(["true"], ["true"])
    h.start_gw()
    ok_resume = wait_for(
        lambda: bool(h.db_rows(
            "SELECT 1 FROM turn_events WHERE kind='resume_waiting'")), 30,
        "resume_waiting event")
    log(f"resume_waiting seen={ok_resume}; holding subscription down 60s")
    for i in range(60):
        time.sleep(1)
        if i % 15 == 14:
            log(f"  ...{i + 1}s down")
    muse.set_down(False)
    if muse.srv is None:
        muse._bind()
    ok_ready = h.wait_log_since(mark, "recovered after gap", 120)
    log(f"subscription ready again={ok_ready}")
    time.sleep(1.0)
    muse.emit_reply(ack_id["message_id"], "C-answer", delay=0.2)
    ok_deliver = wait_for(lambda: any("C-answer" in s for s in tg_sent()), 40,
                          "C-answer delivered")
    log(f"sent={tg_sent()}")
    h.kill()
    return bool(ok_ack and ok_resume and ok_ready and ok_deliver)


def scenario_d() -> bool:
    """ACK only: no reply, no terminal. The turn must close, not hang."""
    log("=== D: acknowledgement but no reply ever comes ===")
    reset_tg()
    h = Harness("d")
    muse = h.start_muse(auto=False, down=False)
    h.write_config(["true"], ["true"])
    h.start_gw()
    if not h.wait_log("Telegram bot online", 25):
        h.kill()
        return False
    push("D-ping")
    ok_ack = wait_for(
        lambda: bool(h.db_rows("SELECT 1 FROM turns WHERE status IN ('submitted','resumed')")),
        20, "D turn submitted")
    started = time.time()
    empty = "没有返回文本"
    ok = wait_for(lambda: any(empty in s for s in tg_sent()), 40, "D empty close")
    dt = time.time() - started
    log(f"D closed after {dt:.1f}s sent={tg_sent()} ack={muse.acks[-1]['message_id']}")
    h.kill()
    # Quiet window is 3s plus the 5s linger; anything near 20s means the turn
    # sat on the 20s post-terminal gate without any terminal event.
    return bool(ok_ack and ok and dt < 20)


def scenario_e() -> bool:
    """Terminal first, reply text much later than the 20s quiet gate."""
    log("=== E: task completes, body arrives long after the quiet gate ===")
    reset_tg()
    h = Harness("e")
    muse = h.start_muse(auto=False, down=False)
    h.write_config(["true"], ["true"])
    h.start_gw()
    if not h.wait_log("Telegram bot online", 25):
        h.kill()
        return False
    push("E-ping")
    ok_ack = wait_for(
        lambda: bool(h.db_rows("SELECT 1 FROM turns WHERE status IN ('submitted','resumed')")),
        20, "E turn submitted")
    parent = muse.acks[-1]["message_id"]
    muse.emit_terminal(parent)
    t_term = time.time()
    log(f"terminal emitted for {parent}")
    empty = "没有返回文本"
    ok_close = wait_for(lambda: any(empty in s for s in tg_sent()), 60, "E close after terminal")
    dt = time.time() - t_term
    log(f"E closed {dt:.1f}s after the terminal event")
    time.sleep(1.0)
    muse.emit_text(parent, "E-late-body")
    ok_late = wait_for(lambda: any("E-late-body" in s for s in tg_sent()), 40,
                       "E late body delivered")
    log(f"sent={tg_sent()}")
    h.kill()
    # The gate is 20s: closing well before that would prove it is not enforced.
    return bool(ok_ack and ok_close and ok_late and dt >= 18)


def main() -> int:
    os.makedirs(ROOT, exist_ok=True)
    srv = ThreadingHTTPServer(("127.0.0.1", PORT), Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    log(f"fake Bot API on 127.0.0.1:{PORT}")
    results = {}
    only = set(sys.argv[1:])
    for name, fn in (("A", scenario_a), ("B", scenario_b), ("C", scenario_c),
                     ("D", scenario_d), ("E", scenario_e)):
        if only and name not in only:
            continue
        try:
            results[name] = fn()
        except Exception as exc:
            log(f"scenario {name} crashed: {exc!r}")
            results[name] = False
        log(f"scenario {name}: {'PASS' if results[name] else 'FAIL'}")
    log(f"RESULT {json.dumps(results)}")
    return 0 if all(results.values()) else 1


if __name__ == "__main__":
    sys.exit(main())
