"""Offline checks for the turn state machine.

These run without Muse: they exercise acknowledgement binding, the SDK
settling rules, post-terminal tails, delivery de-duplication and the
"ack unknown, never resend" path against a temporary SQLite ledger.
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
import tempfile
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import muse_delivery as ledger
import muse_turn_driver as drv
from muse_delivery import ChatSubscription, SubscriptionHub, TaskStore, TurnView


def ev(name: str, payload: dict, seq: int | None = None) -> dict:
    event = {"type": "event", "event": name, "payload": payload}
    if seq is not None:
        event["seq"] = seq
    return event


class FakeSub:
    def __init__(self, store: TaskStore | None = None, account: str = "t") -> None:
        self.views: dict[str, TurnView] = {}
        self.store = store
        self.last_seq = 0
        self.last_row_seq = 0
        self.held: dict[str, list[dict]] = {}
        self._held_bytes: dict[str, int] = {}
        self.held_overflow: set[str] = set()
        self._connected = True
        self._ready_event = asyncio.Event()
        self._ready_event.set()
        self.account = account

    @property
    def connected(self) -> bool:
        return self._connected

    @connected.setter
    def connected(self, value: bool) -> None:
        self._connected = value
        if value:
            self._ready_event.set()
        else:
            self._ready_event.clear()

    def attach(self, turn_id: str, view: TurnView) -> None:
        self.views[turn_id] = view
        self._assign_unbound_owner()

    def _assign_unbound_owner(self) -> None:
        last = next(reversed(self.views), None) if self.views else None
        for key, view in self.views.items():
            view.only_turn_on_session = key == last

    def detach(self, turn_id: str) -> None:
        self.views.pop(turn_id, None)
        self.held.pop(turn_id, None)
        self._held_bytes.pop(turn_id, None)
        self.held_overflow.discard(turn_id)
        self._assign_unbound_owner()

    def hold(self, turn_id: str) -> None:
        if turn_id not in self.held:
            self.held[turn_id] = []
            self._held_bytes[turn_id] = 0
            self.held_overflow.discard(turn_id)

    def release(self, turn_id: str) -> None:
        events = self.held.pop(turn_id, [])
        self._held_bytes.pop(turn_id, None)
        view = self.views.get(turn_id)
        if view is None:
            return
        for event in events:
            self._feed_view(turn_id, view, event)

    def _feed_view(self, turn_id: str, view: TurnView, event: dict) -> None:
        try:
            emitted = view.feed(event)
        except Exception:
            return
        for item in emitted:
            kind, rest = item[0], item[1:]
            if kind == "reply" and rest and hasattr(rest[0], "as_dict"):
                if self.store is not None:
                    try:
                        self.store.save_reply(self.account, turn_id, rest[0])
                    except Exception:
                        pass
                rest = (rest[0].as_dict(),)
            elif kind == "task" and len(rest) >= 2 and isinstance(rest[1], str):
                if self.store is not None:
                    try:
                        self.store.update(turn_id, task_id=rest[1])
                    except Exception:
                        pass
            if self.store is not None:
                try:
                    self.store.event(turn_id, kind, rest)
                except Exception:
                    pass
        view.changed.set()

    async def wait_ready(self, timeout: float = 10.0) -> bool:
        if self.connected:
            return True
        try:
            await asyncio.wait_for(self._ready_event.wait(), timeout)
            return True
        except asyncio.TimeoutError:
            return False

    def feed(self, event: dict) -> None:
        for turn_id, view in list(self.views.items()):
            if turn_id in self.held_overflow:
                continue
            if turn_id in self.held:
                size = len(json.dumps(event, ensure_ascii=True).encode("ascii"))
                if (len(self.held[turn_id]) >= ledger.MAX_HELD_EVENTS_PER_TURN or
                        self._held_bytes.get(turn_id, 0) + size > ledger.MAX_HELD_BYTES_PER_TURN):
                    self.held_overflow.add(turn_id)
                    self.held[turn_id].clear()
                    self._held_bytes[turn_id] = 0
                else:
                    self.held[turn_id].append(event)
                    self._held_bytes[turn_id] = self._held_bytes.get(turn_id, 0) + size
                continue
            self._feed_view(turn_id, view, event)


class FakeHub:
    def __init__(self, store: TaskStore | None = None, account: str = "t") -> None:
        self.sub = FakeSub(store, account=account)

    async def ensure_ready(self, session_id, timeout):
        return self.sub

    def get(self, session_id):
        return self.sub


class FakeNotifier:
    def __init__(self) -> None:
        self.statuses: list[str] = []
        self.published: list[str] = []
        self.status_id: int | None = None

    @property
    def has_status(self) -> bool:
        return self.status_id is not None

    @property
    def status_id(self) -> int | None:
        return self._status_id

    @status_id.setter
    def status_id(self, value: int | None) -> None:
        self._status_id = value

    async def ensure_status(self, text: str) -> None:
        if self.status_id is None:
            self.status_id = 1
        self.statuses.append(text)

    async def set_status(self, text: str) -> None:
        self.statuses.append(text)

    async def publish(
        self, text: str, *, first: bool, message_id: str | None = None
    ) -> None:
        self.published.append(text)


class FlakyNotifier(FakeNotifier):
    def __init__(self) -> None:
        super().__init__()
        self.fail_next = 0

    async def publish(
        self, text: str, *, first: bool, message_id: str | None = None
    ) -> None:
        if self.fail_next:
            self.fail_next -= 1
            raise ConnectionResetError("telegram unavailable")
        await super().publish(text, first=first, message_id=message_id)


def make_store() -> tuple[TaskStore, str]:
    path = os.path.join(tempfile.mkdtemp(prefix="gwtest-"), "turns.sqlite3")
    return TaskStore(path), path


def new_turn(store: TaskStore, session_id=None, chat_id=1):
    return store.create_turn(
        account="t", session_id=session_id, session_key="1:0",
        chat_id=chat_id, thread_id=None, user_tg_msg_id=10,
    )


def build(store, hub, view, notifier, turn_id, session_id=None, linger=0.5, quiet=0.2, tail=0.0):
    return drv.TurnDriver(
        account="t", turn_id=turn_id, session_id=session_id,
        socket_path="/nonexistent", store=store, hub=hub, view=view,
        notifier=notifier, no_event_stale_sec=60, turn_max_sec=60, linger_sec=linger,
        post_terminal_quiet_sec=quiet, tail_sec=tail,
    )


async def fake_send_ok(*args, **kwargs):
    return {"ok": True, "status": 200, "response": {"message_id": "u-1"}}


async def fake_send_boom(*args, **kwargs):
    raise ConnectionResetError("socket closed mid-write")


async def case_long_task() -> None:
    store, _ = make_store()
    hub, notifier = FakeHub(store), FakeNotifier()
    view = TurnView(None)
    turn_id = new_turn(store)
    driver = build(store, hub, view, notifier, turn_id)
    drv.send_without_wait = fake_send_ok

    ok, err = await driver.submit("你好")
    assert ok, err
    assert view.user_ids == {"u-1"}, view.user_ids

    runner = asyncio.create_task(driver.run())
    hub.sub.feed(ev("agent.status", {"activity_code": "working", "activity_text": "正在起草大纲"}))
    hub.sub.feed(ev("delta.message_start", {"message_id": "m-1"}))
    hub.sub.feed(ev("delta.text_append", {"message_id": "m-1", "text": "第一段"}))
    await asyncio.sleep(0.6)
    assert not notifier.published, notifier.published
    assert any("正在起草大纲" in s for s in notifier.statuses), notifier.statuses
    assert any("已收到 3 字" in s for s in notifier.statuses), notifier.statuses

    hub.sub.feed(ev("task.status", {"status": "running", "task_id": "t-1"}))
    hub.sub.feed(ev("delta.text_append", {"message_id": "m-1", "text": "，第二段"}))
    hub.sub.feed(ev("delta.message_done", {"message_id": "m-1", "display_text": "第一段，第二段"}))
    await asyncio.sleep(0.4)
    assert notifier.published == ["第一段，第二段"], notifier.published
    assert runner.done() is False, "a running task must not end on message_done"

    hub.sub.feed(ev("task.status", {"status": "completed", "task_id": "t-1"}))
    status = await asyncio.wait_for(runner, timeout=8)
    assert status == "finished", status
    row = store.get(turn_id)
    assert row["status"] == "finished" and row["task_result"] == "completed", row
    assert notifier.statuses[-1].startswith("✅"), notifier.statuses[-1]
    assert "任务终态 completed" in notifier.statuses[-1], notifier.statuses[-1]
    kinds = [e["kind"] for e in store.timeline(turn_id)]
    for expected in ("subscribed", "acked", "task", "delivered", "settled"):
        assert expected in kinds, (expected, kinds)
    store.close()
    print("  long task, mid-run text, terminal then settle ....... OK")


async def case_terminal_then_tail() -> None:
    store, _ = make_store()
    hub, notifier = FakeHub(store), FakeNotifier()
    view = TurnView(None)
    turn_id = new_turn(store)
    driver = build(store, hub, view, notifier, turn_id, linger=0.5, quiet=3.0)
    drv.send_without_wait = fake_send_ok

    ok, err = await driver.submit("写个长文")
    assert ok, err
    runner = asyncio.create_task(driver.run())

    hub.sub.feed(ev("delta.message_done", {"message_id": "m-1", "display_text": "主体"}))
    hub.sub.feed(ev("task.status", {"status": "completed", "task_id": "t-1"}))
    await asyncio.sleep(2.0)
    assert notifier.published == ["主体"], notifier.published
    hub.sub.feed(ev("delta.message_done", {"message_id": "m-2", "display_text": "尾部补充"}))

    status = await asyncio.wait_for(runner, timeout=10)
    assert status == "finished", status
    assert notifier.published == ["主体", "尾部补充"], notifier.published
    store.close()
    print("  terminal first, tail afterwards .................... OK")


async def case_restart_no_double_send() -> None:
    store, _ = make_store()
    hub, notifier = FakeHub(store), FakeNotifier()
    turn_id = new_turn(store)
    store.update(turn_id, status="submitted", submit_state="acked", muse_user_msg_ids="u-1")
    assert store.note_delivered("t", "m-1", turn_id) is True

    view = TurnView(None)
    driver = build(store, hub, view, notifier, turn_id, linger=0.5)
    await driver.resume()
    runner = asyncio.create_task(driver.run())

    hub.sub.feed(ev("delta.message_done", {"message_id": "m-1", "display_text": "重启前已发过"}))
    hub.sub.feed(ev("delta.message_done", {"message_id": "m-2", "display_text": "重启后新增"}))
    hub.sub.feed(ev("task.status", {"status": "completed", "task_id": "t-1"}))

    status = await asyncio.wait_for(runner, timeout=10)
    assert status == "finished", status
    assert notifier.published == ["重启后新增"], notifier.published
    assert store.count_open("t") == 0, store.count_open("t")
    store.close()
    print("  restart: no duplicate delivery, gap recorded ...... OK")


async def case_ack_unknown() -> None:
    store, _ = make_store()
    hub, notifier = FakeHub(store), FakeNotifier()
    view = TurnView(None)
    turn_id = new_turn(store)
    driver = build(store, hub, view, notifier, turn_id)
    drv.send_without_wait = fake_send_boom

    ok, err = await driver.submit("会失败的发送")
    assert ok is False and "提交结果未知" in err, (ok, err)
    row = store.get(turn_id)
    assert row["status"] == "unknown" and row["submit_state"] == "unknown", row
    kinds = [e["kind"] for e in store.timeline(turn_id)]
    assert "ack_unknown" in kinds, kinds
    store.close()
    print("  ack unknown: marked, never resent ................. OK")


async def case_stale_but_running() -> None:
    store, _ = make_store()
    hub, notifier = FakeHub(store), FakeNotifier()
    view = TurnView(None)
    turn_id = new_turn(store)
    driver = build(store, hub, view, notifier, turn_id, linger=0.2)
    driver.no_event_stale_sec = 1
    drv.send_without_wait = fake_send_ok

    ok, err = await driver.submit("跑一小时")
    assert ok, err
    runner = asyncio.create_task(driver.run())
    hub.sub.feed(ev("agent.status", {"activity_code": "working", "activity_text": "正在检索"}))
    await asyncio.sleep(1.8)
    assert runner.done() is False, "silence must not end a running turn"
    assert any("没有新事件" in s for s in notifier.statuses), notifier.statuses
    assert any("正在检索" in s for s in notifier.statuses[-2:]), notifier.statuses

    hub.sub.feed(ev("delta.message_done", {"message_id": "m-1", "display_text": "完成"}))
    hub.sub.feed(ev("task.status", {"status": "completed", "task_id": "t-1"}))
    status = await asyncio.wait_for(runner, timeout=10)
    assert status == "finished", status
    store.close()
    print("  silence surfaces a note, does not cut the turn ... OK")


async def case_quick_answer() -> None:
    store, _ = make_store()
    hub, notifier = FakeHub(store), FakeNotifier()
    view = TurnView(None)
    turn_id = new_turn(store)
    driver = build(store, hub, view, notifier, turn_id, linger=0.2)
    drv.send_without_wait = fake_send_ok

    ok, err = await driver.submit("几点了")
    assert ok, err
    runner = asyncio.create_task(driver.run())
    hub.sub.feed(ev("delta.message_done", {"message_id": "m-1", "display_text": "三点"}))
    status = await asyncio.wait_for(runner, timeout=10)
    assert status == "finished", status
    assert notifier.published == ["三点"], notifier.published
    assert notifier.statuses == [], notifier.statuses
    store.close()
    print("  quick answer adds no status chatter ............... OK")


async def case_seq_floor() -> None:
    """The opening state snapshot belongs to earlier turns and must be dropped."""
    view = TurnView(None)
    view.acknowledge({"message_id": "u-1"})
    view.seq_floor = 100
    view.floor_until = time.monotonic() + 60

    stale = ev("task.status", {"status": "completed", "task_id": "old"})
    stale["seq"] = 99
    assert view.feed(stale) == [], "stale snapshot event was accepted"
    assert view.task_finished is False

    fresh = ev("task.status", {"status": "completed", "task_id": "new"})
    fresh["seq"] = 101
    out = view.feed(fresh)
    assert out and out[0][0] == "task", out
    assert view.task_result == "completed"
    print("  stale opening snapshot is filtered by seq .......... OK")


async def case_premature_terminal() -> None:
    """Muse reported completed at 8.8s while the real answer arrived at 660s."""
    store, _ = make_store()
    hub, notifier = FakeHub(store), FakeNotifier()
    view = TurnView(None)
    turn_id = new_turn(store)
    driver = build(store, hub, view, notifier, turn_id, linger=0.2, quiet=2.0)
    drv.send_without_wait = fake_send_ok

    ok, err = await driver.submit("sleep 660 再回话")
    assert ok, err
    runner = asyncio.create_task(driver.run())

    hub.sub.feed(ev("delta.message_done", {"message_id": "m-1", "display_text": "已开始执行"}))
    hub.sub.feed(ev("task.status", {"status": "completed", "task_id": "root"}))
    hub.sub.feed(ev("agent.status", {"activity_code": "online", "activity_text": "online"}))
    await asyncio.sleep(1.2)
    assert runner.done() is False, "turn closed on a premature terminal"
    assert notifier.published == ["已开始执行"], notifier.published

    hub.sub.feed(ev("delta.message_done", {"message_id": "m-2", "display_text": "11 分钟后才来的正文"}))
    status = await asyncio.wait_for(runner, timeout=12)
    assert status == "finished", status
    assert notifier.published == ["已开始执行", "11 分钟后才来的正文"], notifier.published
    store.close()
    print("  premature terminal does not close the turn ....... OK")


async def case_late_tail() -> None:
    """A body that lands after the turn closed is still delivered."""
    store, _ = make_store()
    hub, notifier = FakeHub(store), FakeNotifier()
    view = TurnView(None)
    turn_id = new_turn(store)
    driver = build(store, hub, view, notifier, turn_id, linger=0.2, quiet=0.2, tail=3.0)
    drv.send_without_wait = fake_send_ok

    ok, err = await driver.submit("异步任务")
    assert ok, err
    runner = asyncio.create_task(driver.run())
    hub.sub.feed(ev("delta.message_done", {"message_id": "m-1", "display_text": "已开始"}))
    hub.sub.feed(ev("task.status", {"status": "completed", "task_id": "root"}))
    status = await asyncio.wait_for(runner, timeout=10)
    assert status == "finished", status
    assert notifier.published == ["已开始"], notifier.published
    assert driver._tail_task is not None, "no tail window after close"

    hub.sub.feed(ev("delta.message_done", {"message_id": "m-2", "display_text": "迟到 11 分钟的正文"}))
    await asyncio.sleep(1.0)
    assert notifier.published == ["已开始", "迟到 11 分钟的正文"], notifier.published
    driver._tail_task.cancel()
    store.close()
    print("  late body is delivered after the turn closed ....... OK")


async def case_unbound_not_replayed() -> None:
    """An unbound delta that predates the turn belongs to the previous one."""
    view = TurnView(None)
    view.acknowledged = True
    view.seq_start = 100
    view.seq_start_until = time.monotonic() + 60

    assert view.feed(ev("delta.text_append", {"message_id": "old", "text": "上一轮的尾巴"}, seq=90)) == []
    assert view.feed(ev("delta.message_done", {"message_id": "old", "display_text": "上一轮"}, seq=95)) == []
    assert not view.replies, view.replies

    out = view.feed(ev("delta.text_append", {"message_id": "new", "text": "本轮的正文"}, seq=101))
    assert out and out[0][1].text == "本轮的正文", out
    print("  unbound reply from the previous turn is dropped ... OK")


async def case_delivery_retried_after_failure() -> None:
    """A send that fails at closing time must be retried, not dropped."""
    store, _ = make_store()
    hub, notifier = FakeHub(store), FlakyNotifier()
    view = TurnView(None)
    turn_id = new_turn(store)
    driver = build(store, hub, view, notifier, turn_id, linger=0.2, quiet=0.2, tail=9.0)
    drv.send_without_wait = fake_send_ok

    ok, err = await driver.submit("你好")
    assert ok, err
    runner = asyncio.create_task(driver.run())
    notifier.fail_next = 99  # Telegram is down for a while
    hub.sub.feed(ev("delta.message_done", {"message_id": "m-1", "display_text": "已经收到的正文"}))
    hub.sub.feed(ev("task.status", {"status": "completed", "task_id": "root"}))
    status = await asyncio.wait_for(runner, timeout=10)
    assert status == "finished", status
    assert notifier.published == [], notifier.published

    notifier.fail_next = 0     # Telegram is back
    await asyncio.sleep(6.5)
    assert notifier.published == ["已经收到的正文"], notifier.published
    driver._tail_task.cancel()
    store.close()
    print("  failed send is retried until it lands ............ OK")


async def case_resume_without_subscription() -> None:
    """A resume that starts before the socket is up still receives events."""
    store, _ = make_store()
    hub, notifier = FakeHub(store), FakeNotifier()
    view = TurnView(None)
    turn_id = new_turn(store)
    store.update(turn_id, status="submitted", muse_user_msg_ids="u-1", submit_state="acked")
    driver = build(store, hub, view, notifier, turn_id)
    hub.sub.connected = False

    await driver.resume()
    assert turn_id in hub.sub.views, "resume did not attach without a ready socket"

    # An event arrives while the socket is still down: it must be buffered,
    # not lost.
    hub.sub.feed(ev("delta.text_append", {"message_id": "m-1", "text": "断线期间进来的"}, seq=500))
    assert not view.replies, "held events must not reach the view yet"

    hub.sub.connected = True
    await asyncio.sleep(1.2)   # wait_ready -> 0.4s baseline -> release
    assert view.replies.get("m-1") is not None, view.replies
    store.close()
    print("  resume survives a late subscription .............. OK")


async def case_undelivered_query() -> None:
    """The startup sweep can find text that never reached Telegram."""
    store, _ = make_store()
    turn_id = new_turn(store)
    store.update(turn_id, status="finished", reply_text="没能发出去的正文")
    rows = store.undelivered_finished()
    assert [r["turn_id"] for r in rows] == [turn_id], rows
    store.note_delivered("t", f"turn:{turn_id}", turn_id)
    assert store.undelivered_finished() == []
    store.close()
    print("  undelivered text is discoverable at startup ...... OK")


async def case_parentless_status_owner_only() -> None:
    """P0-7: a parentless status must not flip both a tail view and the new turn."""
    store, _ = make_store()
    sub = FakeSub(store)
    old = TurnView(None)
    old.acknowledge({"message_id": "u-old"})
    new = TurnView(None)
    new.acknowledge({"message_id": "u-new"})
    sub.attach("old", old)
    sub.attach("new", new)  # newest becomes the unbound owner
    assert old.only_turn_on_session is False and new.only_turn_on_session is True

    sub.feed(ev("task.status", {"status": "completed", "task_id": "t-x"}))
    assert new.task_finished is True, "owner must consume the parentless terminal"
    assert old.task_finished is False, "tail view must not be terminated by it"
    store.close()
    print("  parentless status goes only to the owner .......... OK")


async def case_resume_floor_keeps_held_bound() -> None:
    """P0-8: a bound reply held while arming the baseline must survive the floor."""
    store, _ = make_store()
    hub, notifier = FakeHub(store), FakeNotifier()
    view = TurnView(None)
    turn_id = new_turn(store)
    store.update(turn_id, status="submitted", muse_user_msg_ids="u-1", submit_state="acked")
    driver = build(store, hub, view, notifier, turn_id)
    hub.sub.connected = False
    hub.sub.last_seq = 100

    await driver.resume()           # captures baseline (100, 0) before hold
    # A live bound reply arrives while the subscription is still down: held.
    hub.sub.feed(ev("delta.message_done",
                    {"message_id": "m-1", "display_text": "恢复期间到达的正文",
                     "reply_to_message_id": "u-1"}, seq=101))
    assert not view.replies, "held events must not reach the view yet"

    hub.sub.connected = True
    await asyncio.sleep(0.8)        # wait_ready -> arm floor from baseline -> release
    assert view.replies.get("m-1") is not None, "floor dropped a held bound reply"
    assert view.replies["m-1"].text == "恢复期间到达的正文"
    store.close()
    print("  resume floor never drops a held bound reply ....... OK")


async def case_disconnected_hard_gate() -> None:
    """P0-5: a turn cannot settle while its subscription is down, however quiet."""
    store, _ = make_store()
    hub, notifier = FakeHub(store), FakeNotifier()
    view = TurnView(None)
    turn_id = new_turn(store)
    driver = build(store, hub, view, notifier, turn_id, linger=0.2, quiet=0.2)
    driver._sub = hub.sub
    view.acknowledge({"message_id": "u-1"})
    view.task_finished = True
    view.busy = False
    view.last_activity = time.monotonic() - 120.0  # long quiet
    hub.sub.connected = False
    assert driver._is_settled(time.monotonic()) is False, "settled while disconnected"
    hub.sub.connected = True
    assert driver._is_settled(time.monotonic()) is True, "should settle once connected+quiet"
    store.close()
    print("  disconnect is a hard gate against settling ........ OK")


async def case_bound_reply_exempt_from_floor() -> None:
    """P0-3: a reply bound to our own user message survives even a high/unknown
    seq floor, while an unbound stale status is still filtered."""
    store, _ = make_store()
    view = TurnView(None)
    view.acknowledge({"message_id": "u-1"})
    view.seq_floor = 100
    view.row_floor = 100
    view.floor_until = time.monotonic() + 120.0
    view.seq_start_until = time.monotonic() + 120.0
    # bound reply at a low seq must NOT be dropped by the floor
    view.feed(ev("delta.message_done",
                 {"message_id": "m-1", "display_text": "本轮正文",
                  "reply_to_message_id": "u-1"}, seq=5))
    assert view.replies.get("m-1") is not None, "bound reply wrongly filtered by floor"
    # unbound stale terminal at a low seq is still filtered
    before = view.task_finished
    view.feed(ev("task.status", {"status": "completed", "task_id": "t-old"}, seq=6))
    assert view.task_finished == before, "unbound stale status leaked through floor"
    store.close()
    print("  bound reply exempt from seq floor ................. OK")


async def case_running_task_id_persisted() -> None:
    """P0-4: a running task id is emitted/persisted, so resume can reject a stale
    snapshot terminal belonging to another task."""
    store, _ = make_store()
    sub = FakeSub(store)
    view = TurnView(None)
    view.acknowledge({"message_id": "u-1"})
    turn_id = new_turn(store)
    sub.attach(turn_id, view)
    sub.feed(ev("task.status", {"status": "running", "task_id": "t-run"}))
    assert view.task_id == "t-run", "running task id not captured"
    row = store.get(turn_id) or {}
    assert row.get("task_id") == "t-run", "running task id not persisted"
    # a neighbouring task's terminal must now be rejected
    sub.feed(ev("task.status", {"status": "completed", "task_id": "t-other"}))
    assert view.task_finished is False, "foreign terminal accepted after running id known"
    store.close()
    print("  running task id persisted, foreign terminal rejected OK")


class NotReadyHub:
    """ensure_ready returns None (brand-new side chat), get returns the sub."""
    def __init__(self, store: TaskStore | None = None, account: str = "t") -> None:
        self.sub = FakeSub(store, account=account)

    async def ensure_ready(self, session_id, timeout):
        return None

    def get(self, session_id):
        return self.sub


async def case_submit_not_ready_then_ready() -> None:
    """P0-3: submit while not ready keeps the hold, then arms the floor on
    reconnect and releases — a held bound reply survives, no fail-open."""
    store, _ = make_store()
    hub, notifier = NotReadyHub(store), FakeNotifier()
    view = TurnView(None)
    turn_id = new_turn(store)
    driver = build(store, hub, view, notifier, turn_id)
    driver.resume_ready_max_sec = 3.0
    drv.send_without_wait = fake_send_ok
    hub.sub.connected = False

    ok, err = await driver.submit("你好")   # not ready -> hold kept, background waiter
    assert ok, err
    assert driver._resume_pending is True, "not-ready submit must keep _resume_pending"
    hub.sub.feed(ev("delta.message_done",
                    {"message_id": "m-1", "display_text": "重连后补发正文",
                     "reply_to_message_id": "u-1"}, seq=5))
    assert not view.replies, "held events reached the view before the floor was armed"

    hub.sub.connected = True
    await asyncio.sleep(0.8)        # waiter -> arm floor (0.4s) -> release
    assert view.replies.get("m-1") is not None, "floor dropped a held bound reply"
    assert driver._resume_pending is False
    store.close()
    print("  submit not-ready -> ready arms floor then releases .. OK")


async def case_floor_failures_are_closed() -> None:
    """Real arm errors fail closed at all four entry points (audit is separate)."""
    for path in ("pre_send", "post_ack", "resume_connected", "resume_waiter"):
        store, _ = make_store()
        try:
            hub = NotReadyHub(store) if path == "post_ack" else FakeHub(store)
            turn = new_turn(store)
            view, notifier = TurnView(None), FakeNotifier()
            driver = build(store, hub, view, notifier, turn)
            if path.startswith("resume"):
                store.update(turn, status="submitted", submit_state="acked", muse_user_msg_ids="u-1")

            with patch.object(driver, "_arm_floor", new_callable=AsyncMock,
                              side_effect=OSError("arm unavailable")), \
                 patch.object(drv, "send_without_wait", new_callable=AsyncMock,
                              return_value=await fake_send_ok()) as send, \
                 patch.object(hub.sub, "release", wraps=hub.sub.release) as release:
                if path.startswith("resume"):
                    hub.sub.connected = path == "resume_connected"
                    await driver.resume()
                    hub.sub.connected = True
                    assert await asyncio.wait_for(driver.run(), 2) == "unknown"
                else:
                    ok, error = await driver.submit("test")
                    assert not ok and error
                assert send.await_count == int(path == "post_ack"), (path, send.await_count)
                release.assert_not_called()
            assert turn not in hub.sub.held and turn not in hub.sub.views, path
            row = store.get(turn)
            expected = ("failed", "rejected") if path == "pre_send" else ("unknown", "unknown")
            assert (row["status"], row["submit_state"]) == expected, (path, row)
            assert store.count_open("t") == 0 and driver._tail_task is None
        finally:
            store.close()
    print("  floor errors at all four entry points fail closed .. OK")


async def case_seq_floor_audit_is_best_effort() -> None:
    store, _ = make_store()
    try:
        hub, notifier = FakeHub(store), FakeNotifier()
        view, turn = TurnView(None), new_turn(store)
        driver = build(store, hub, view, notifier, turn)
        events = store.event
        def fail_audit(tid, kind, *args):
            if kind == "seq_floor":
                raise OSError("audit unavailable")
            return events(tid, kind, *args)
        with patch.object(store, "event", side_effect=fail_audit), \
             patch.object(drv, "send_without_wait", new_callable=AsyncMock,
                          return_value=await fake_send_ok()), \
             patch.object(drv.log, "warning") as warning:
            ok, error = await driver.submit("test")
            assert ok, error
            assert warning.called
        hub.sub.feed(ev("delta.message_done",
                        {"message_id": "m-1", "display_text": "ok",
                         "reply_to_message_id": "u-1"}, seq=5))
        assert view.replies["m-1"].text == "ok"
    finally:
        store.close()
    print("  seq_floor audit failure is best effort ............ OK")


async def case_disconnect_during_arm_retries() -> None:
    store, _ = make_store()
    try:
        hub, notifier = FakeHub(store), FakeNotifier()
        view, turn = TurnView(None), new_turn(store)
        driver = build(store, hub, view, notifier, turn)
        original = driver._arm_floor
        calls = 0
        async def drop_first(sub, phase, baseline=None):
            nonlocal calls
            await original(sub, phase, baseline)
            calls += 1
            if calls == 1:
                hub.sub.connected = False
                asyncio.get_running_loop().call_later(0.02, setattr, hub.sub, "connected", True)
        with patch.object(driver, "_arm_floor", side_effect=drop_first), \
             patch.object(drv, "send_without_wait", new_callable=AsyncMock,
                          return_value=await fake_send_ok()) as send:
            ok, error = await driver.submit("test")
            assert ok, error
            assert calls >= 2 and send.await_count == 1
        row = store.get(turn)
        assert (row["status"], row["submit_state"]) == ("submitted", "acked"), row
        hub.sub.feed(ev("delta.message_done",
                        {"message_id": "m-1", "display_text": "after reconnect",
                         "reply_to_message_id": "u-1"}, seq=9))
        assert view.replies["m-1"].text == "after reconnect"
    finally:
        store.close()
    print("  disconnect during arm reconnects before release ... OK")


async def case_post_ack_held_reply_survives_arm_disconnect() -> None:
    store, _ = make_store()
    try:
        hub, notifier = NotReadyHub(store), FakeNotifier()
        view, turn = TurnView(None), new_turn(store)
        driver = build(store, hub, view, notifier, turn)
        hub.sub.connected = True
        original = driver._arm_floor
        calls = 0
        async def drop_first(sub, phase, baseline=None):
            nonlocal calls
            await original(sub, phase, baseline)
            calls += 1
            if calls == 1:
                hub.sub.connected = False
                asyncio.get_running_loop().call_later(0.02, setattr, hub.sub, "connected", True)
        with patch.object(driver, "_arm_floor", side_effect=drop_first), \
             patch.object(drv, "send_without_wait", new_callable=AsyncMock,
                          return_value=await fake_send_ok()):
            ok, error = await driver.submit("test")
            assert ok, error
            assert driver._resume_pending and turn in hub.sub.held
            hub.sub.feed(ev("delta.message_done", {
                "message_id": "m-held", "display_text": "held across disconnect",
                "reply_to_message_id": "u-1",
            }))
            assert not view.replies
            await asyncio.wait_for(driver._ready_task, 2)
        assert view.replies["m-held"].text == "held across disconnect"
        assert [(r["account"], r["text"]) for r in store.load_replies(turn)] == [("t", "held across disconnect")]
        assert not driver._resume_pending
    finally:
        store.close()
    print("  post-ack held reply survives arm disconnect ....... OK")


async def case_wait_for_arm_overflow_while_blocked() -> None:
    store, _ = make_store()
    try:
        hub, notifier = FakeHub(store), FakeNotifier()
        view, turn = TurnView(None), new_turn(store)
        driver = build(store, hub, view, notifier, turn)
        hub.sub.connected = False
        with patch.object(ledger, "MAX_HELD_EVENTS_PER_TURN", 2), \
             patch.object(ledger, "MAX_HELD_BYTES_PER_TURN", 1024 * 1024), \
             patch.object(drv, "send_without_wait", new_callable=AsyncMock) as send:
            task = asyncio.create_task(driver.submit("test"))
            await asyncio.sleep(0.05)
            for i in range(3):
                hub.sub.feed(ev("delta.message_done", {
                    "message_id": f"arm-overflow-{i}", "display_text": "x",
                    "reply_to_message_id": "u-1",
                }))
            started = time.monotonic()
            ok, error = await asyncio.wait_for(task, 2)
            assert time.monotonic() - started < 2.0
            assert not ok and error
            send.assert_not_awaited()
        row = store.get(turn)
        assert (row["status"], row["submit_state"]) == ("failed", "rejected"), row
    finally:
        store.close()
    print("  wait-for-arm overflow while blocked fails closed .. OK")


async def case_post_ack_overflow_while_waiting_ready() -> None:
    store, _ = make_store()
    try:
        hub, notifier = NotReadyHub(store), FakeNotifier()
        view, turn = TurnView(None), new_turn(store)
        driver = build(store, hub, view, notifier, turn)
        hub.sub.connected = False
        with patch.object(ledger, "MAX_HELD_EVENTS_PER_TURN", 2), \
             patch.object(ledger, "MAX_HELD_BYTES_PER_TURN", 1024 * 1024), \
             patch.object(drv, "send_without_wait", new_callable=AsyncMock,
                          return_value=await fake_send_ok()):
            task = asyncio.create_task(driver.submit("test"))
            await asyncio.sleep(0.05)
            for i in range(3):
                hub.sub.feed(ev("delta.message_done", {
                    "message_id": f"post-ack-overflow-{i}", "display_text": "x",
                    "reply_to_message_id": "u-1",
                }))
            started = time.monotonic()
            ok, error = await asyncio.wait_for(task, 2)
            assert time.monotonic() - started < 2.0
            assert not ok and error
        row = store.get(turn)
        assert row["status"] == "unknown", row
    finally:
        store.close()
    print("  post-ack overflow while waiting fails closed ..... OK")


async def case_waiter_overflow_fails_closed_while_disconnected() -> None:
    store, _ = make_store()
    try:
        hub, notifier = NotReadyHub(store), FakeNotifier()
        view, turn = TurnView(None), new_turn(store)
        driver = build(store, hub, view, notifier, turn)
        hub.sub.connected = True
        original = driver._arm_floor
        async def drop_once(sub, phase, baseline=None):
            await original(sub, phase, baseline)
            hub.sub.connected = False
        with patch.object(driver, "_arm_floor", side_effect=drop_once), \
             patch.object(drv, "send_without_wait", new_callable=AsyncMock,
                          return_value=await fake_send_ok()), \
             patch.object(ledger, "MAX_HELD_EVENTS_PER_TURN", 2), \
             patch.object(ledger, "MAX_HELD_BYTES_PER_TURN", 1024 * 1024):
            ok, error = await driver.submit("test")
            assert ok, error
            assert driver._resume_pending
            await asyncio.sleep(0.05)
            assert not driver._ready_task.done()
            for i in range(3):
                hub.sub.feed(ev("delta.message_done", {
                    "message_id": f"overflow-{i}", "display_text": "x",
                    "reply_to_message_id": "u-1",
                }))
            started = time.monotonic()
            await asyncio.wait_for(driver._ready_task, 2)
            assert time.monotonic() - started < 2.0
        row = store.get(turn)
        assert row["status"] == "unknown" and not driver._resume_pending, row
        assert turn not in hub.sub.held and turn not in hub.sub.views
    finally:
        store.close()
    print("  waiter overflow fails closed while offline ....... OK")


async def case_resume_arm_disconnect_keeps_full_deadline() -> None:
    store, _ = make_store()
    try:
        hub, notifier = FakeHub(store), FakeNotifier()
        view, turn = TurnView(None), new_turn(store)
        store.update(turn, status="submitted", submit_state="acked", muse_user_msg_ids="u-1")
        driver = build(store, hub, view, notifier, turn)
        driver.turn_max_sec = 2000
        clock = [1000.0]
        original = driver._arm_floor
        calls = 0
        async def drop_first(sub, phase, baseline=None):
            nonlocal calls
            await original(sub, phase, baseline)
            calls += 1
            if calls == 1:
                hub.sub.connected = False
        with patch.object(drv, "time", SimpleNamespace(monotonic=lambda: clock[0])), \
             patch.object(driver, "_arm_floor", side_effect=drop_first):
            await driver.resume()
            assert driver.deadline_override is None
            clock[0] += 901.0
            hub.sub.feed(ev("delta.message_done", {
                "message_id": "m-late", "display_text": "after 901 seconds",
                "reply_to_message_id": "u-1",
            }))
            hub.sub.connected = True
            await asyncio.wait_for(driver._ready_task, 2)
        assert view.replies["m-late"].text == "after 901 seconds"
        assert [(r["account"], r["text"]) for r in store.load_replies(turn)] == [("t", "after 901 seconds")]
        assert not driver._resume_pending
    finally:
        store.close()
    print("  resume arm disconnect keeps full deadline ........ OK")


async def case_fake_sub_matches_overflow_and_owner_semantics() -> None:
    store, _ = make_store()
    try:
        sub = FakeSub(store)
        first, second = TurnView(None), TurnView(None)
        sub.attach("first", first)
        sub.attach("second", second)
        assert first.only_turn_on_session is False and second.only_turn_on_session is True
        sub.detach("second")
        assert first.only_turn_on_session is True

        turn = new_turn(store)
        view = TurnView(None)
        view.acknowledge({"message_id": "u-overflow"})
        sub.attach(turn, view)
        sub.hold(turn)
        with patch.object(ledger, "MAX_HELD_EVENTS_PER_TURN", 1), \
             patch.object(ledger, "MAX_HELD_BYTES_PER_TURN", 1024 * 1024):
            sub.feed(ev("delta.message_done", {
                "message_id": "overflow-1", "display_text": "x",
                "reply_to_message_id": "u-overflow",
            }))
            sub.feed(ev("delta.message_done", {
                "message_id": "overflow-2", "display_text": "x",
                "reply_to_message_id": "u-overflow",
            }))
        assert turn in sub.held_overflow
        sub.release(turn)
        sub.feed(ev("delta.message_done", {
            "message_id": "after-release", "display_text": "must not persist",
            "reply_to_message_id": "u-overflow",
        }))
        assert not view.replies and store.load_replies(turn) == []
    finally:
        store.close()
    print("  fake subscription overflow/owner semantics ........ OK")


async def case_held_overflow_fails_closed() -> None:
    for timing in ("before_arm", "during_arm"):
        store, _ = make_store()
        try:
            hub, notifier = FakeHub(store), FakeNotifier()
            view, turn = TurnView(None), new_turn(store)
            driver = build(store, hub, view, notifier, turn)
            original = driver._arm_floor
            def flood():
                for i in range(ledger.MAX_HELD_EVENTS_PER_TURN + 1):
                    hub.sub.feed(ev("delta.message_done", {
                        "message_id": f"flood-{i}", "display_text": "x",
                        "reply_to_message_id": "u-1",
                    }))
                hub.sub.feed(ev("delta.message_done", {
                    "message_id": "after-overflow", "display_text": "discard me",
                    "reply_to_message_id": "u-1",
                }))
                assert hub.sub.held[turn] == []
            async def overflow_during(sub, phase, baseline=None):
                await original(sub, phase, baseline)
                flood()
            with patch.object(ledger, "MAX_HELD_EVENTS_PER_TURN", 2), \
                 patch.object(ledger, "MAX_HELD_BYTES_PER_TURN", 1024 * 1024), \
                 patch.object(driver, "_arm_floor", side_effect=overflow_during), \
                 patch.object(drv, "send_without_wait", new_callable=AsyncMock) as send, \
                 patch.object(hub.sub, "release", wraps=hub.sub.release) as release:
                if timing == "before_arm":
                    hub.sub.hold(turn)
                    hub.sub.attach(turn, view)
                    flood()
                    assert turn in hub.sub.held_overflow
                ok, error = await driver.submit("test")
                assert not ok and error, timing
                send.assert_not_awaited()
                release.assert_not_called()
            row = store.get(turn)
            assert (row["status"], row["submit_state"]) == ("failed", "rejected"), (timing, row)
            assert turn not in hub.sub.held and turn not in hub.sub.views
        finally:
            store.close()
    print("  held overflow before/during arm fails closed .... OK")


async def case_submit_waiter_late_reconnect() -> None:
    """After the warning, a real run must still arm before releasing any events."""
    store, _ = make_store()
    try:
        hub, notifier = NotReadyHub(store), FakeNotifier()
        view, turn = TurnView(None), new_turn(store)
        driver = build(store, hub, view, notifier, turn, linger=0, quiet=0)
        driver.resume_ready_max_sec = 0.02
        hub.sub.connected = False
        timed_out = asyncio.Event()
        write = store.event
        def watch_event(tid, kind, *args):
            if kind == "resume_ready_timeout":
                timed_out.set()
            return write(tid, kind, *args)
        with patch.object(store, "event", side_effect=watch_event), \
             patch.object(drv, "send_without_wait", new_callable=AsyncMock,
                          return_value=await fake_send_ok()) as send:
            assert (await driver.submit("test"))[0]
            runner = asyncio.create_task(driver.run())
            try:
                await asyncio.wait_for(timed_out.wait(), 1)
                assert driver._resume_pending and turn in hub.sub.held
                hub.sub.last_seq = 10
                hub.sub.feed(ev("task.status", {"status": "completed", "task_id": "foreign"}, seq=9))
                hub.sub.feed(ev("delta.message_done",
                                {"message_id": "m-good", "reply_to_message_id": "u-1",
                                 "display_text": "ours"}, seq=5))
                assert not view.replies and not view.task_finished
                hub.sub.connected = True
                for _ in range(150):
                    if notifier.published:
                        break
                    await asyncio.sleep(0.02)
                assert view.seq_floor == 10 and not driver._resume_pending
                assert not view.task_finished and view.task_id is None
                assert notifier.published == ["ours"] and turn not in hub.sub.held
                send.assert_awaited_once()
            finally:
                runner.cancel()
                await asyncio.gather(runner, return_exceptions=True)
            assert turn not in hub.sub.views and turn not in hub.sub.held
    finally:
        store.close()
    print("  late reconnect filters stale status and delivers ours once .. OK")


async def case_held_deadline_detaches() -> None:
    """No reconnect before the turn deadline: no held view, tail or orphan waiter."""
    store, _ = make_store()
    try:
        hub, notifier = FakeHub(store), FakeNotifier()
        view, turn = TurnView(None), new_turn(store)
        store.update(turn, status="submitted", submit_state="acked", muse_user_msg_ids="u-1")
        driver = build(store, hub, view, notifier, turn, tail=1800)
        driver.resume_ready_max_sec = 0.01
        driver.turn_max_sec = 0
        hub.sub.connected = False
        with patch.object(hub.sub, "release", wraps=hub.sub.release) as release, \
             patch.object(drv, "send_without_wait", new_callable=AsyncMock) as send:
            await driver.resume()
            hub.sub.feed(ev("task.status", {"status": "completed", "task_id": "foreign"}, seq=1))
            view.changed.set()
            assert await asyncio.wait_for(driver.run(), 2) == "unknown"
            assert driver._tail_task is None and driver._ready_task is None
            assert turn not in hub.sub.views and turn not in hub.sub.held
            assert store.count_open("t") == 0 and store.get(turn)["submit_state"] == "unknown"
            hub.sub.connected = True
            await asyncio.sleep(0.03)
            release.assert_not_called()
            send.assert_not_awaited()
            assert not view.task_finished
    finally:
        store.close()
    print("  unrecovered deadline drops hold and waiter, never replays .. OK")


async def case_ledger_offline_releases_owner() -> None:
    """Use the real in-memory subscription, without opening its socket."""
    store, _ = make_store()
    try:
        hub, turn = FakeHub(store), new_turn(store)
        hub.sub = ChatSubscription(account="t", socket_path="/unused", session_id=None, store=store)
        previous = TurnView(None)
        hub.sub.attach("previous", previous)
        hub.sub.connected = True
        driver = build(store, hub, TurnView(None), FakeNotifier(), turn)
        with patch.object(driver, "_arm_floor", side_effect=OSError("unavailable")), \
             patch.object(store, "update", side_effect=OSError("ledger offline")), \
             patch.object(store, "event", side_effect=OSError("audit offline")), \
             patch.object(drv.log, "warning"), patch.object(drv.log, "error") as error_log, \
             patch.object(drv, "send_without_wait", new_callable=AsyncMock) as send:
            ok, error = await driver.submit("test")
            assert not ok and error
            send.assert_not_awaited()
            error_log.assert_called_once()
        assert turn not in hub.sub._held and set(hub.sub.views) == {"previous"}
        assert previous.only_turn_on_session, "detach must restore the previous owner"
    finally:
        store.close()
    print("  even a full ledger outage returns the subscription lease .. OK")


async def case_shutdown_or_missing_run() -> None:
    for start_runner in (True, False):
        store, _ = make_store()
        try:
            hub, turn = FakeHub(store), new_turn(store)
            store.update(turn, status="submitted", submit_state="acked", muse_user_msg_ids="u-1")
            driver = build(store, hub, TurnView(None), FakeNotifier(), turn)
            driver.turn_max_sec = 60 if start_runner else 0.04
            driver.resume_ready_max_sec = 0.01
            hub.sub.connected = False
            await driver.resume()
            waiter = driver._ready_task
            if start_runner:
                runner = asyncio.create_task(driver.run())
                await asyncio.sleep(0.02)
                runner.cancel()
                await asyncio.gather(runner, return_exceptions=True)
                assert runner.cancelled() and waiter.done() and driver._ready_task is None
                assert store.get(turn)["submit_state"] == "acked", "shutdown must preserve resumability"
            else:
                await asyncio.wait_for(asyncio.shield(waiter), 1)
                assert store.get(turn)["submit_state"] == "unknown"
                assert store.count_open("t") == 0
            assert turn not in hub.sub.views and turn not in hub.sub.held
        finally:
            store.close()
    print("  runner cancellation and missing runner cannot orphan a hold .. OK")


async def case_submit_cancelled_before_run() -> None:
    for phase in ("send", "post_ack_wait", "between_submit_and_run"):
        store, _ = make_store()
        try:
            hub = FakeHub(store) if phase == "send" else NotReadyHub(store)
            view, turn = TurnView(None), new_turn(store)
            driver = build(store, hub, view, FakeNotifier(), turn)
            entered = asyncio.Event()
            async def block(*args, **kwargs):
                entered.set()
                await asyncio.Future()
            send = AsyncMock(side_effect=block if phase == "send" else fake_send_ok)
            hub.sub.connected = phase == "send"
            if phase == "post_ack_wait":
                hub.sub.wait_ready = block
            with patch.object(drv, "send_without_wait", send):
                if phase == "between_submit_and_run":
                    assert (await driver.submit("test"))[0]
                    waiter = driver._ready_task
                    await driver.close_tracking()
                    replacement = TurnView(None)
                    hub.sub.attach(turn, replacement)
                    await driver.close_tracking()  # must not detach a later owner
                    assert hub.sub.views[turn] is replacement
                    hub.sub.detach(turn)
                    assert waiter.done() and store.get(turn)["submit_state"] == "acked"
                else:
                    task = asyncio.create_task(driver.submit("test"))
                    await asyncio.wait_for(entered.wait(), 2)
                    task.cancel()
                    await asyncio.gather(task, return_exceptions=True)
                    assert task.cancelled()
                    row = store.get(turn)
                    expected = ("submitted", "acked") if phase == "post_ack_wait" else ("unknown", "unknown")
                    assert (row["status"], row["submit_state"]) == expected
                    if phase == "post_ack_wait":
                        assert row["muse_user_msg_ids"] == "u-1", "restart must be able to resume"
                    else:
                        assert store.count_open("t") == 0
                send.assert_awaited_once()
            assert not hub.sub.views and not hub.sub.held and driver._ready_task is None
        finally:
            store.close()
    print("  submit interrupt or caller handoff failure releases tracking .. OK")


async def main() -> int:
    print("turn driver checks")
    await case_quick_answer()
    await case_late_tail()
    await case_premature_terminal()
    await case_seq_floor()
    await case_unbound_not_replayed()
    await case_delivery_retried_after_failure()
    await case_resume_without_subscription()
    await case_undelivered_query()
    await case_long_task()
    await case_terminal_then_tail()
    await case_restart_no_double_send()
    await case_ack_unknown()
    await case_stale_but_running()
    await case_parentless_status_owner_only()
    await case_resume_floor_keeps_held_bound()
    await case_disconnected_hard_gate()
    await case_bound_reply_exempt_from_floor()
    await case_running_task_id_persisted()
    await case_submit_not_ready_then_ready()
    await case_floor_failures_are_closed()
    await case_seq_floor_audit_is_best_effort()
    await case_disconnect_during_arm_retries()
    await case_post_ack_held_reply_survives_arm_disconnect()
    await case_wait_for_arm_overflow_while_blocked()
    await case_post_ack_overflow_while_waiting_ready()
    await case_waiter_overflow_fails_closed_while_disconnected()
    await case_resume_arm_disconnect_keeps_full_deadline()
    await case_fake_sub_matches_overflow_and_owner_semantics()
    await case_held_overflow_fails_closed()
    await case_submit_waiter_late_reconnect()
    await case_held_deadline_detaches()
    await case_ledger_offline_releases_owner()
    await case_shutdown_or_missing_run()
    await case_submit_cancelled_before_run()
    print("all checks passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))

