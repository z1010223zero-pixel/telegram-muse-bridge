"""Socket-level checks against a fake musegadget endpoint.

Runs on Linux (the real target) because the gateway talks AF_UNIX. The fake
speaks the same protocol musegadget does: NDJSON on one connection, `ready`
first for subscriptions, no `wait` key for sends.
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
import tempfile
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import muse_delivery as ledger
from muse_delivery import SubscriptionHub, TaskStore, TurnView, send_without_wait


class FakeMuse:
    def __init__(self, path: str) -> None:
        self.path = path
        self.server = None
        self.subscribers: list[asyncio.StreamWriter] = []
        self.sends: list[dict] = []
        self.allow_subscribe = True

    async def start(self) -> None:
        self.server = await asyncio.start_unix_server(self._handle, path=self.path)

    async def _handle(self, reader, writer) -> None:
        try:
            line = await reader.readline()
            if not line:
                return
            req = json.loads(line.decode())
            if req.get("op") == "subscribe_chat":
                if not self.allow_subscribe:
                    writer.write(b'{"type":"error","error":"not connected to the Muse"}\n')
                    await writer.drain()
                    return
                self.subscribers.append(writer)
                writer.write(b'{"type":"ready"}\n')
                await writer.drain()
                # Hold the stream open, as the real service does.
                await reader.read()  # returns b'' when the client closes
                return
            self.sends.append(req)
            ack = {"ok": True, "status": 200,
                   "response": {"message_id": "u-9", "reply_to_message_id": None}}
            writer.write(json.dumps(ack).encode() + b"\n")
            await writer.drain()
        except (ConnectionResetError, BrokenPipeError):
            pass
        finally:
            try:
                writer.close()
                await writer.wait_closed()
            except Exception:
                pass

    async def push(self, event: dict) -> None:
        for w in list(self.subscribers):
            try:
                w.write(json.dumps({"type": "chat_event", "event": event}).encode() + b"\n")
                await w.drain()
            except (ConnectionResetError, BrokenPipeError):
                self.subscribers.remove(w)

    async def drop_subscribers(self) -> None:
        for w in list(self.subscribers):
            w.close()
        self.subscribers.clear()
        await asyncio.sleep(0.2)

    async def stop(self) -> None:
        if self.server is not None:
            self.server.close()
            await self.server.wait_closed()


def ev(name, payload):
    return {"type": "event", "event": name, "payload": payload}


async def main() -> int:
    tmp = tempfile.mkdtemp(prefix="gwsock-")
    sock = os.path.join(tmp, "musegadget.sock")
    store = TaskStore(os.path.join(tmp, "turns.sqlite3"))
    muse = FakeMuse(sock)
    await muse.start()
    print("socket checks on", sys.platform, sys.version.split()[0])

    try:
        # 1. send: no wait key, immediate ack
        ack = await send_without_wait(sock, message="hello", session_id=None)
        assert ack["ok"] and "response" in ack, ack
        assert "wait" not in muse.sends[0], muse.sends[0]
        assert ack["response"]["message_id"] == "u-9", ack
        print("  send returns an ack and never sends a wait key ..... OK")

        # 2. subscription: ready then events into a view
        hub = SubscriptionHub(account="t", socket_path=sock, store=store)
        sub = await hub.ensure_ready(None, 5.0)
        assert sub is not None, "subscription never became ready"
        view = TurnView(None)
        view.acknowledge({"message_id": "u-9"})
        sub.attach("turn-1", view)
        await muse.push(ev("delta.message_done", {"message_id": "m-1", "display_text": "hi"}))
        await asyncio.sleep(0.3)
        assert view.replies["m-1"].text == "hi", view.replies
        print("  subscribe_chat streams into the turn view .......... OK")

        # 2b. held buffers have real count/byte limits and explicit overflow.
        hub_overflow = SubscriptionHub(account="overflow", socket_path=sock, store=store)
        sub_overflow = await hub_overflow.ensure_ready(None, 5.0)
        assert sub_overflow is not None
        view_overflow = TurnView(None)
        view_overflow.acknowledge({"message_id": "u-overflow"})
        sub_overflow.attach("turn-overflow", view_overflow)
        sub_overflow.hold("turn-overflow")
        with patch.object(ledger, "MAX_HELD_EVENTS_PER_TURN", 2), \
             patch.object(ledger, "MAX_HELD_BYTES_PER_TURN", 1024 * 1024):
            for i in range(3):
                await muse.push(ev("delta.message_done", {
                    "message_id": f"held-{i}", "display_text": "held",
                    "reply_to_message_id": "u-overflow",
                }))
            await asyncio.sleep(0.2)
        assert "turn-overflow" in sub_overflow.held_overflow
        assert sub_overflow._held["turn-overflow"] == []
        sub_overflow.detach("turn-overflow")
        view_bytes = TurnView(None)
        view_bytes.acknowledge({"message_id": "u-bytes"})
        sub_overflow.attach("turn-bytes", view_bytes)
        sub_overflow.hold("turn-bytes")
        with patch.object(ledger, "MAX_HELD_EVENTS_PER_TURN", 100), \
             patch.object(ledger, "MAX_HELD_BYTES_PER_TURN", 1):
            await muse.push(ev("delta.message_done", {
                "message_id": "held-bytes", "display_text": "x",
                "reply_to_message_id": "u-bytes",
            }))
            await asyncio.sleep(0.2)
        assert "turn-bytes" in sub_overflow.held_overflow
        sub_overflow.detach("turn-bytes")
        view_surrogate = TurnView(None)
        view_surrogate.acknowledge({"message_id": "u-surrogate"})
        sub_overflow.attach("turn-surrogate", view_surrogate)
        sub_overflow.hold("turn-surrogate")
        await muse.push(ev("delta.message_done", {
            "message_id": "held-surrogate", "display_text": "bad\ud800text",
            "reply_to_message_id": "u-surrogate",
        }))
        await asyncio.sleep(0.2)
        assert sub_overflow.connected
        assert "turn-surrogate" not in sub_overflow.held_overflow
        sub_overflow.release("turn-surrogate")
        assert view_surrogate.replies["held-surrogate"].text == "badtext"
        sub_overflow.detach("turn-surrogate")
        await hub_overflow.shutdown()
        print("  held caps and surrogate handling stay alive ....... OK")

        # 3. drop -> gap opened -> reconnect -> gap closed, stream alive again
        await muse.drop_subscribers()
        await asyncio.sleep(0.5)
        gaps = store._db.execute(
            "SELECT id, ended_at FROM subscription_gaps WHERE account='t' AND ended_at IS NULL"
        ).fetchall()
        assert gaps, "no gap recorded while the subscription was down"
        print("  dropped subscription records a gap ................. OK")

        for _ in range(40):
            if sub.connected:
                break
            await asyncio.sleep(0.5)
        assert sub.connected, "subscription did not reconnect"
        await muse.push(ev("delta.message_done", {"message_id": "m-2", "display_text": "back"}))
        await asyncio.sleep(0.4)
        assert view.replies["m-2"].text == "back", view.replies
        open_gaps = store._db.execute(
            "SELECT COUNT(*) FROM subscription_gaps WHERE account='t' AND ended_at IS NULL"
        ).fetchone()[0]
        assert open_gaps == 0, open_gaps
        print("  reconnects, closes the gap and keeps streaming ..... OK")

        await hub.shutdown()
    finally:
        await muse.stop()
        store.close()
    print("all socket checks passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))


