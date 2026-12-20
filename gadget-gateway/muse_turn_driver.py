"""Turn driver: one request from Telegram message to final delivery.

The driver owns the lifecycle that neither Telegram nor Muse provides:

    subscribe -> send (no wait) -> acknowledge -> stream events -> deliver -> settle

It never uses a wall-clock deadline to *cut* a reply. Time only decides when to
surface silence (``no_event_stale_sec``) and when to give up on a turn that has
produced nothing at all for hours (``turn_max_sec``). A turn that is still
receiving events runs as long as Muse needs.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from typing import Any, Awaitable, Callable, Protocol

from muse_delivery import (
    DEFAULT_NO_EVENT_STALE_SEC,
    DEFAULT_TURN_MAX_SEC,
    SubscriptionHub,
    TaskStore,
    TurnView,
    ack_ids,
    format_media_fallback_notice,
    send_without_wait,
)
from runtime_lease import LEASE_APPROVAL_PENDING

log = logging.getLogger("tg_muse_gateway.driver")

# After Muse reports the task terminal, keep the subscription a little longer so
# a body that arrives *after* the terminal event is still delivered.
POST_TERMINAL_LINGER_S = 5.0
# Muse can report the root task complete while the work continues (it did on a
# "sleep 660" run: completed at 8.8s, output at 660s). A turn is only closed
# after this much silence past the terminal event.
POST_TERMINAL_QUIET_S = 20.0
# After the turn is closed the subscription stays attached this long, so a body
# that lands minutes later (a background command, a late subagent) is still
# delivered instead of being lost. It does not hold the chat lock.
POST_TURN_TAIL_S = 1800.0
STATUS_EDIT_INTERVAL_S = 3.0
FIRST_STATUS_DELAY_S = 6.0


class Notifier(Protocol):
    """The Telegram side, supplied by the gateway."""

    async def ensure_status(self, text: str) -> None:
        """Create the progress line if it does not exist yet."""

    async def set_status(self, text: str) -> None:
        """Replace the progress line (best effort)."""

    async def publish(
        self, text: str, *, first: bool, message_id: str | None = None
    ) -> bool | None:
        """Deliver one completed assistant message; False means not confirmed."""


class TurnDriver:
    def __init__(
        self,
        *,
        account: str,
        turn_id: str,
        session_id: str | None,
        socket_path: str,
        store: TaskStore,
        hub: SubscriptionHub,
        view: TurnView,
        notifier: Notifier,
        channel: str = "telegram",
        no_event_stale_sec: int = DEFAULT_NO_EVENT_STALE_SEC,
        turn_max_sec: int = DEFAULT_TURN_MAX_SEC,
        linger_sec: float = POST_TERMINAL_LINGER_S,
        post_terminal_quiet_sec: float = POST_TERMINAL_QUIET_S,
        tail_sec: float = POST_TURN_TAIL_S,
        resume_ready_max_sec: float = 600.0,
        on_approval: Callable[[dict[str, Any]], Awaitable[None]] | None = None,
        lease_store: Any = None,
        enable_streaming: bool = True,
        stream_edit_interval_sec: float = 1.5,
        cancel_event: asyncio.Event | None = None,
    ) -> None:
        self.account = account
        self.turn_id = turn_id
        self.session_id = session_id
        self.socket_path = socket_path
        self.channel = channel
        self.store = store
        self.hub = hub
        self.view = view
        self.view.channel = channel
        self.notifier = notifier
        self.no_event_stale_sec = no_event_stale_sec
        self.turn_max_sec = turn_max_sec
        self.linger_sec = linger_sec
        self.post_terminal_quiet_sec = post_terminal_quiet_sec
        self.tail_sec = tail_sec
        self.resume_ready_max_sec = resume_ready_max_sec
        self.on_approval = on_approval
        self.lease_store = lease_store
        self.enable_streaming = bool(enable_streaming)
        self.stream_edit_interval_sec = max(0.2, float(stream_edit_interval_sec))
        self.cancel_event = cancel_event
        self._cancel_requested = False
        self._cancel_reason = "user_cancel"
        self._last_stream_at = 0.0
        self._last_stream_text = ""
        self._last_stream_msg_id: str | None = None
        self._approval_lease_held = False
        self._approval_lease_heartbeat_at = 0.0
        self._approval_lease_key = f"{account}:{turn_id}"
        self._approval_lease_holder = f"turn:{turn_id}"
        self._tail_task: asyncio.Task | None = None
        self._sub = None
        self._resume_pending = False
        self._ready_task: asyncio.Task | None = None
        self._arm_error: str | None = None
        self._send_started = False
        self._ack_committed = False
        self._prev_conn_ok = True
        self._delivered: set[str] = set()
        self._first_published = False
        self._last_status_edit = 0.0
        self._last_status_text = ""
        self._stale_warned = False
        self._linger_until: float | None = None
        self.deadline_override: float | None = None
        self._override_armed_at = 0.0
        self._partial_sent: dict[str, str] = {}
        # A status line already exists when the wake notice was posted; a quick
        # answer should not spawn an extra one. ``_status_synced`` starts empty
        # so that pre-existing line still gets recorded in ``meta`` once.
        self._status_visible = bool(getattr(notifier, "has_status", False))
        self._status_synced = None
        self._started_at = 0.0

    # -- submit -------------------------------------------------------------
    async def submit(
        self,
        text: str,
        *,
        image: dict[str, str] | None = None,
        ready_timeout: float = 30.0,
    ) -> tuple[bool, str]:
        """Open the subscription, post the message, record the acknowledgement.

        A brand-new side chat has nothing to subscribe to yet: Muse opens the
        chat when the first message arrives. We therefore try to be ready first
        (so the header is not missed) but never let that block the send, and
        watch for readiness again right after posting.
        """
        try:
            return await self._submit(text, image=image, ready_timeout=ready_timeout)
        except (Exception, asyncio.CancelledError) as exc:
            # run() has not taken ownership yet. Cancellation during a socket
            # write is ambiguous even if send_without_wait never returned.
            try:
                if isinstance(exc, asyncio.CancelledError) and self._ack_committed:
                    # Graceful shutdown after the durable ACK: the next driver
                    # can resume the reply stream without ever re-sending.
                    self._arm_event("submit_tracking_cancelled", {"state": "acked"})
                else:
                    self._fail_tracking(self._sub, "submit", exc, before_send=not self._send_started,
                                        event="submit_interrupted")
            finally:
                await self.close_tracking()
            raise

    async def _submit(
        self, text: str, *, image: dict[str, str] | None, ready_timeout: float,
    ) -> tuple[bool, str]:
        self._started_at = time.monotonic()
        sub = await self.hub.ensure_ready(self.session_id, min(ready_timeout, 8.0))
        if self._is_cancel_requested():
            self.store.update(self.turn_id, status="cancelled", submit_state="rejected")
            return False, "cancelled"
        pre_ready = sub is not None
        if sub is None:
            sub = self.hub.get(self.session_id)
            self.store.event(self.turn_id, "subscribe_not_ready", {"session": self.session_id})
        self._sub = sub
        sub.hold(self.turn_id)
        sub.attach(self.turn_id, self.view)
        self._arm_event("subscribed", {"session": self.session_id, "ready": pre_ready})

        if pre_ready:
            # Let the subscription's opening state snapshot land, then treat
            # everything up to this seq as belonging to earlier turns. A
            # disconnect during arm is retryable: do not send until a real
            # baseline has been established, and do not turn it into rejection.
            deadline = time.monotonic() + 900.0
            if await self._wait_for_arm(sub, "submit", deadline, before_send=True) is not True:
                if self._is_cancel_requested():
                    return False, "cancelled"
                return False, self._arm_error or "订阅基线建立失败，消息未发送。"
        # If not ready, keep the hold: releasing now would leave seq_floor=0
        # (fail-open) and let the reconnect snapshot be claimed as this turn.
        # The floor is armed after wait_ready below (or on reconnect).
        if self._is_cancel_requested():
            self._detach_subscription(sub)
            self.store.update(self.turn_id, status="cancelled", submit_state="rejected")
            return False, "cancelled"

        try:
            self._send_started = True
            ack = await send_without_wait(
                self.socket_path, message=text, session_id=self.session_id, image=image
            )
        except Exception as exc:
            # The message may or may not have reached Muse. Never resend
            # automatically: a duplicate would execute the task twice.
            self.store.update(self.turn_id, status="unknown", submit_state="unknown")
            self.store.event(self.turn_id, "ack_unknown", {"error": str(exc)})
            log.warning("[%s] send ack unknown for turn %s: %s", self.account, self.turn_id, exc)
            self._detach_subscription(sub)
            return False, f"提交结果未知：{exc}"

        if not ack.get("ok"):
            self.store.update(self.turn_id, status="failed", submit_state="rejected")
            self.store.event(self.turn_id, "rejected", ack)
            self._detach_subscription(sub)
            return False, str(ack.get("error") or ack)

        ids = ack_ids(ack)
        self.store.update(
            self.turn_id,
            status="submitted",
            submit_state="acked",
            muse_user_msg_ids=",".join(sorted(ids)),
        )
        self._ack_committed = True
        self.store.event(self.turn_id, "acked", {"ids": sorted(ids)})
        # Pass the full ack: acknowledge() selects the id-bearing wrapper itself
        # (same rule as ack_ids). Pre-picking a truthy but id-less ``response``
        # would wrongly判 ack_invalid and detach an already-submitted turn.
        try:
            emitted = self.view.acknowledge(ack)
        except ValueError as exc:
            self.store.update(self.turn_id, status="failed")
            self.store.event(self.turn_id, "ack_invalid", {"error": str(exc)})
            self._detach_subscription(sub)
            return False, f"Muse 确认消息无效：{exc}"
        for item in emitted:
            self._record(item)

        if not pre_ready:
            ready_deadline = time.monotonic() + 10.0
            while time.monotonic() < ready_deadline:
                if self.turn_id in getattr(sub, "held_overflow", set()):
                    self._fail_tracking(sub, "submit", MemoryError("held event buffer overflow"))
                    return False, self._arm_error or "订阅基线建立失败。"
                if await sub.wait_ready(min(1.0, max(0.01, ready_deadline - time.monotonic()))):
                    if self.turn_id in getattr(sub, "held_overflow", set()):
                        self._fail_tracking(sub, "submit", MemoryError("held event buffer overflow"))
                        return False, self._arm_error or "订阅基线建立失败。"
                    # Snapshot has landed: arm the floor from the post-snapshot seq
                    # (bound replies are exempt), then release the held events. A
                    # disconnect during arm keeps the hold and retries to deadline.
                    armed = await self._arm_and_release(sub, "submit")
                    if armed is False:
                        return False, self._arm_error or "订阅基线建立失败。"
                    if armed is None:
                        self.deadline_override = time.monotonic() + 900.0
                        self._override_armed_at = time.monotonic()
                        self._start_ready_waiter(sub, "submit")
                    break
                if self.turn_id in getattr(sub, "held_overflow", set()):
                    self._fail_tracking(sub, "submit", MemoryError("held event buffer overflow"))
                    return False, self._arm_error or "订阅基线建立失败。"
            else:
                # Still down: keep the hold and the hard gate. Arm the floor on
                # reconnect via the same deadline-bound waiter resume uses, so the
                # snapshot can never be claimed fail-open with seq_floor=0.
                self._arm_event("subscribe_lost", {})
                self.deadline_override = time.monotonic() + 900.0
                self._override_armed_at = time.monotonic()
                self._start_ready_waiter(sub, "submit")
        return True, ""

    # -- resume after restart ----------------------------------------------
    async def _arm_floor(self, sub, what: str, baseline: tuple[int, int] | None = None) -> None:
        """Treat everything at or below the baseline as belonging to earlier turns.

        While the view is held, let the opening snapshot land, then sample the
        live/row sequence counters. Bound replies are exempt from these floors.
        """
        if baseline is None:
            await asyncio.sleep(0.4)
            baseline = (getattr(sub, "last_seq", 0), getattr(sub, "last_row_seq", 0))
        live_seq, row_seq = baseline
        self.view.seq_floor = live_seq
        self.view.row_floor = row_seq
        self.view.floor_until = time.monotonic() + 120.0
        self.view.seq_start = max(self.view.seq_start, live_seq)
        self.view.row_start = max(self.view.row_start, row_seq)
        self.view.seq_start_until = time.monotonic() + 1800.0
        self._arm_event("seq_floor", {"seq": live_seq, "row_seq": row_seq, "phase": what})

    async def resume(self) -> None:
        """Reattach to an open turn after a gateway restart and keep tracking it.

        The subscription may take minutes to come back (Muse VM asleep). Attach
        first and arm the baseline when it recovers: returning early would leave
        the turn attached to nothing, so a later reconnect would never reach it.
        """
        row = self.store.get(self.turn_id) or {}
        ids = [x for x in (row.get("muse_user_msg_ids") or "").split(",") if x]
        self.view.user_ids = set(ids)
        self.view.acknowledged = True
        # Rehydrate bodies already received before the crash, and remember which
        # ones actually reached Telegram, so finalize/delivery neither lose nor
        # duplicate them.
        from muse_delivery import Reply
        for saved in self.store.load_replies(self.turn_id, channel=self.channel):
            mid = saved["muse_msg_id"]
            self.view.replies[mid] = Reply(
                mid, saved.get("text") or "", "", bool(saved.get("done")), True
            )
            self.view.seen_message_ids.add(mid)
            if self.store.was_delivered(self.account, mid, channel=self.channel):
                self._delivered.add(mid)
            else:
                prefix = saved.get("sent_prefix") or ""
                full = saved.get("text") or ""
                if prefix and full.startswith(prefix):
                    self._partial_sent[mid] = prefix
        # Rehydrate persisted cloud media attachments so restarts never drop undelivered media.
        load_media = getattr(self.store, "load_turn_media", None)
        if callable(load_media):
            for att in load_media(self.turn_id):
                self.view.media_attachments[att.media_id] = att
                self.view.seen_message_ids.add(att.media_id)
                if self.store.was_delivered(self.account, att.media_id, channel=self.channel):
                    self._delivered.add(att.media_id)
        if row.get("task_id"):
            self.view.task_id = row["task_id"]
        # A resumed view has no activity clock. Without this reset the quiet
        # window looks satisfied the instant we start, so the turn settles as
        # "finished, no text" before the subscription has had any chance to
        # deliver the reply that is still being written upstream.
        self.view.last_activity = time.monotonic()
        self.store.event(self.turn_id, "resumed", {"ids": ids, "gap": True})

        sub = self.hub.get(self.session_id)
        self._sub = sub
        # Arm the floor from the post-reconnect seq (baseline=None), NOT a
        # pre-hold capture: a fresh subscription starts at last_seq=0, and a
        # (0,0) floor is fail-open, letting the reconnect snapshot's stale
        # unbound status/reply be claimed as this turn. Capturing after ready
        # filters that snapshot; bound replies survive via the floor exemption.
        sub.hold(self.turn_id)
        sub.attach(self.turn_id, self.view)
        if sub.connected:
            armed = await self._arm_and_release(sub, "resume")
            if armed is None:
                # A resumed turn keeps the whole-turn deadline. A brief arm
                # disconnect must not shorten it to the submit waiter's 900 s.
                self._start_ready_waiter(sub, "resume")
            return
        self._arm_event("resume_waiting", {})
        self._start_ready_waiter(sub, "resume")

    def _arm_event(self, kind: str, detail: dict) -> None:
        """An audit failure must not skip cleanup or stop watching for readiness."""
        try:
            self.store.event(self.turn_id, kind, detail)
        except Exception:
            log.warning("[%s] could not record %s for %s", self.account, kind,
                        self.turn_id, exc_info=True)

    def _fail_tracking(self, sub, phase: str, exc: BaseException, *, before_send: bool = False,
                       event: str = "arm_floor_failed") -> None:
        # Reject only when *provably* before the send. After send/resume an
        # uncertain outcome is never eligible for automatic re-submission.
        self._arm_error = ("订阅基线建立失败，消息未发送。" if before_send else
                           "订阅跟踪已停止；请核对 Muse 中的结果，不会自动重发。")
        self._resume_pending = False
        try:
            try:
                self.store.update(self.turn_id, status="failed" if before_send else "unknown",
                                  submit_state="rejected" if before_send else "unknown")
            except Exception:
                log.error("[%s] could not persist tracking failure for %s",
                          self.account, self.turn_id, exc_info=True)
            self._arm_event(event, {"phase": phase, "error": str(exc) or type(exc).__name__})
        finally:
            if sub is not None:
                self._detach_subscription(sub)  # discards held events, never feeds them
            self.view.changed.set()

    async def _arm_and_release(self, sub, phase: str, *, before_send: bool = False) -> bool | None:
        """True=released, False=fail-closed, None=disconnected, keep waiting."""
        try:
            if self.turn_id in getattr(sub, "held_overflow", set()):
                raise MemoryError("held event buffer overflow")
            await self._arm_floor(sub, phase)
            # Overflow may have happened during the 0.4 s snapshot grace.
            if self.turn_id in getattr(sub, "held_overflow", set()):
                raise MemoryError("held event buffer overflow")
            # Readiness may have been lost during the snapshot grace period.
            # This is recoverable; other arm errors remain fail-closed.
            if not sub.connected:
                self._arm_event("arm_disconnected_retry", {"phase": phase})
                return None
            if not before_send:
                self.view.last_activity = time.monotonic()
            sub.release(self.turn_id)
            self._resume_pending = False
            return True
        except asyncio.CancelledError:
            self._detach_subscription(sub)
            raise
        except Exception as exc:
            self._fail_tracking(sub, phase, exc, before_send=before_send)
            return False

    @property
    def send_started(self) -> bool:
        return bool(self._send_started)

    async def _wait_for_arm(self, sub, phase: str, deadline: float, *,
                            before_send: bool = False) -> bool | None:
        """Wait for a usable connection, treating an arm-window drop as retryable."""
        while time.monotonic() < deadline:
            if before_send and self._is_cancel_requested():
                self._detach_subscription(sub)
                self.store.update(self.turn_id, status="cancelled", submit_state="rejected")
                return False
            try:
                if self.turn_id in getattr(sub, "held_overflow", set()):
                    raise MemoryError("held event buffer overflow")
                if not await sub.wait_ready(min(1.0, max(0.01, deadline - time.monotonic()))):
                    if before_send and self._is_cancel_requested():
                        self._detach_subscription(sub)
                        self.store.update(self.turn_id, status="cancelled", submit_state="rejected")
                        return False
                    if self.turn_id in getattr(sub, "held_overflow", set()):
                        raise MemoryError("held event buffer overflow")
                    continue
                if before_send and self._is_cancel_requested():
                    self._detach_subscription(sub)
                    self.store.update(self.turn_id, status="cancelled", submit_state="rejected")
                    return False
                armed = await self._arm_and_release(sub, phase, before_send=before_send)
                if armed is not None:
                    return armed
            except asyncio.CancelledError:
                self._detach_subscription(sub)
                raise
            except Exception as exc:
                self._fail_tracking(sub, phase, exc, before_send=before_send)
                return False
        self._fail_tracking(sub, "deadline", TimeoutError("turn expired before ready"),
                            before_send=before_send)
        return False

    def _start_ready_waiter(self, sub, phase: str, *, before_send: bool = False) -> None:
        self._resume_pending = True
        # Bound the waiter itself too: the gateway may shut down or fail between
        # submit/resume and run(), in which case no run loop owns the cleanup.
        deadline = (self.deadline_override if self.deadline_override is not None
                    else time.monotonic() + self.turn_max_sec)
        self._ready_task = asyncio.create_task(
            self._release_when_ready(sub, phase, deadline, before_send=before_send)
        )

    async def _release_when_ready(self, sub, phase: str, deadline: float, *,
                                  before_send: bool = False) -> None:
        """Wait past the warning threshold, but never past the turn deadline."""
        warning_at = time.monotonic() + self.resume_ready_max_sec
        warned = False
        try:
            while self._resume_pending:
                now = time.monotonic()
                if self.turn_id in getattr(sub, "held_overflow", set()):
                    self._fail_tracking(sub, phase, MemoryError("held event buffer overflow"),
                                        before_send=before_send)
                    return
                if now >= deadline:
                    self._fail_tracking(sub, "deadline", TimeoutError("turn expired before ready"),
                                        before_send=before_send)
                    return
                remaining = warning_at - now
                if not warned and remaining <= 0:
                    self._arm_event("resume_ready_timeout", {"waited": int(self.resume_ready_max_sec)})
                    warned = True
                wait = min(1.0, deadline - now)
                if await sub.wait_ready(wait if warned else min(wait, remaining)):
                    armed = await self._arm_and_release(sub, phase, before_send=before_send)
                    if armed is not None:
                        return
                elif self.turn_id in getattr(sub, "held_overflow", set()):
                    self._fail_tracking(sub, phase, MemoryError("held event buffer overflow"),
                                        before_send=before_send)
                    return
        except Exception as exc:
            self._fail_tracking(sub, phase, exc, before_send=before_send)

    async def _stop_ready_waiter(self) -> None:
        task, self._ready_task = self._ready_task, None
        if task is not None:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    def _detach_subscription(self, sub) -> None:
        # Clear our reference so a second cleanup cannot detach a replacement
        # driver which has since taken ownership of the same turn.
        if sub is not None and self._sub is sub:
            self._sub = None
            sub.detach(self.turn_id)

    async def close_tracking(self) -> None:
        """End ownership before/after run(). A successful tail owns its own detach."""
        try:
            await self._stop_ready_waiter()
        finally:
            if self._sub is not None and self._tail_task is None:
                self._detach_subscription(self._sub)

    async def _report_tracking_failure(self) -> str:
        assert self._arm_error is not None
        try:
            await self.notifier.publish(self._arm_error, first=not self._first_published)
        except Exception:
            log.warning("[%s] could not notify tracking failure for %s", self.account,
                        self.turn_id, exc_info=True)
        return "unknown"

    def request_cancel(self, reason: str = "user_cancel") -> None:
        """Abort local turn tracking cleanly (without crashing the driver task)."""
        self._cancel_requested = True
        self._cancel_reason = reason
        if self.cancel_event is not None:
            self.cancel_event.set()
        self.view.changed.set()

    def _is_cancel_requested(self) -> bool:
        return self._cancel_requested or (
            self.cancel_event is not None and self.cancel_event.is_set()
        )

    async def _wait_for_change_or_cancel(self, timeout: float = 1.0) -> None:
        if self.view.changed.is_set() or self._is_cancel_requested():
            return
        if self.cancel_event is None:
            try:
                await asyncio.wait_for(self.view.changed.wait(), timeout=timeout)
            except asyncio.TimeoutError:
                pass
            return
        t_changed = asyncio.create_task(self.view.changed.wait())
        t_cancel = asyncio.create_task(self.cancel_event.wait())
        try:
            _, pending = await asyncio.wait(
                (t_changed, t_cancel),
                timeout=timeout,
                return_when=asyncio.FIRST_COMPLETED,
            )
            for p in pending:
                p.cancel()
            if pending:
                await asyncio.gather(*pending, return_exceptions=True)
        except BaseException:
            t_changed.cancel()
            t_cancel.cancel()
            await asyncio.gather(t_changed, t_cancel, return_exceptions=True)
            raise

    def _next_wait_timeout(self, now: float) -> float:
        """Compute a responsive sleep ceiling for stream/settle/linger timers."""
        wait = 1.0
        # 1. Pending throttled streaming draft
        if self.enable_streaming and callable(getattr(self.notifier, "stream_draft", None)):
            has_pending_stream = False
            for message_id, reply in self.view.replies.items():
                if message_id in self._delivered or reply.done:
                    continue
                txt = reply.text.strip()
                if txt and (message_id != self._last_stream_msg_id or txt != self._last_stream_text):
                    has_pending_stream = True
                    break
            if has_pending_stream and self._last_stream_at > 0.0:
                due = self._last_stream_at + self.stream_edit_interval_sec - now
                wait = min(wait, max(0.01, due))
        # 2. Active post-settle linger window
        if self._linger_until is not None:
            wait = min(wait, max(0.01, self._linger_until - now))
        # 3. Post-terminal quiet window
        elif self.view.task_finished and not self.view.busy and not self.view.has_pending_approval:
            quiet_due = self.view.last_activity + max(self.post_terminal_quiet_sec, 0.05) - now
            if quiet_due > 0:
                wait = min(wait, max(0.01, quiet_due))
        return max(0.01, min(1.0, wait))

    # -- main loop ----------------------------------------------------------
    async def run(self) -> str:
        """Wait for the turn to settle and deliver everything along the way."""
        started = time.monotonic()
        if not self._started_at:
            self._started_at = started
        self._sync_status_id()
        last_activity = 0.0  # forces the first status write ("已提交")
        try:
            while True:
                if self._is_cancel_requested():
                    return await self._finalize_cancelled(started)
                if self._arm_error is not None:
                    return await self._report_tracking_failure()
                await self._wait_for_change_or_cancel(
                    timeout=self._next_wait_timeout(time.monotonic())
                )
                # Cleared after processing, so an event that lands while we work
                # still wakes the next iteration instead of being dropped.
                self.view.changed.clear()
                if self._is_cancel_requested():
                    return await self._finalize_cancelled(started)
                if self._arm_error is not None:
                    return await self._report_tracking_failure()

                now = time.monotonic()
                # Reconnect transition: the pre-disconnect activity clock is
                # stale, so restart the quiet window. Otherwise a reply that
                # arrives a few seconds after reconnect is mistaken for silence
                # and the turn settles "finished, no text" at the reconnect edge.
                conn_ok = self._subscription_ok()
                if conn_ok and not self._prev_conn_ok:
                    self.view.last_activity = now
                self._prev_conn_ok = conn_ok
                await self._deliver_ready()
                await self._maybe_stream_draft(now)
                await self._sync_approval_state(now)

                if self.view.last_activity != last_activity:
                    last_activity = self.view.last_activity
                    self._stale_warned = False
                    await self._refresh_status(force=False)

                if self._is_settled(now):
                    if self._linger_until is None:
                        self._linger_until = now + self.linger_sec
                        self.store.event(self.turn_id, "settled_linger", {"close_in": self.linger_sec})
                        log.info("[%s] turn %s terminal, closing in %.0fs",
                                 self.account, self.turn_id[:8], self.linger_sec)
                    elif now >= self._linger_until:
                        await self._deliver_ready(final=True)
                        return await self._finalize("finished", started)
                    else:
                        log.debug("[%s] turn %s waiting linger %.1fs",
                                  self.account, self.turn_id[:8], self._linger_until - now)
                else:
                    self._linger_until = None

                if (
                    self._subscription_ok()
                    and self.view.task_finished
                    and not self.view.busy
                    and not self.view.has_pending_approval
                    and not self.view.replies
                    and not self.view.media_attachments
                    and now - self.view.last_activity >= 30.0
                ):
                    return await self._finalize("empty", started)

                # A bounded fallback deadline only applies while the subscription
                # is lost; once it is back and events flow, the normal ceiling
                # governs so a long task is not abandoned mid-stream.
                if (
                    self.deadline_override is not None
                    and self._subscription_ok()
                    and self.view.last_activity > self._override_armed_at
                ):
                    self.deadline_override = None
                    self.store.event(self.turn_id, "deadline_override_cleared", {})

                silence = now - last_activity
                if silence >= self.no_event_stale_sec and not self._stale_warned:
                    self._stale_warned = True
                    self.store.event(self.turn_id, "stale", {"silence": int(silence)})
                    await self._refresh_status(
                        force=True, note=f"已 {int(silence // 60)} 分钟没有新事件"
                    )

                over = (
                    now >= self.deadline_override
                    if self.deadline_override is not None
                    else now - started >= self.turn_max_sec
                )
                if over:
                    if self._resume_pending:
                        # No arm, no replay and no post-turn tail. Retire the waiter
                        # before recording a terminal state it could otherwise undo.
                        await self._stop_ready_waiter()
                        self._fail_tracking(self._sub, "deadline", TimeoutError("turn expired before ready"))
                    if self._arm_error is not None:
                        return await self._report_tracking_failure()
                    self.store.event(self.turn_id, "turn_max_exceeded", {"sec": int(now - started)})
                    return await self._finalize("abandoned", started)
        except asyncio.CancelledError:
            self.store.event(self.turn_id, "cancelled", {})
            raise
        finally:
            self._release_approval_lease()
            await self.close_tracking()

    def _release_approval_lease(self) -> None:
        if not self._approval_lease_held or self.lease_store is None:
            self._approval_lease_held = False
            return
        try:
            self.lease_store.release(
                self._approval_lease_key,
                LEASE_APPROVAL_PENDING,
                self._approval_lease_holder,
            )
        except Exception:
            log.debug("[%s] approval lease release failed for %s",
                      self.account, self.turn_id[:8], exc_info=True)
        finally:
            self._approval_lease_held = False

    async def _sync_approval_state(self, now: float) -> None:
        """Hold sleep-blocking lease and emit read-only notices while approvals pend."""
        pending_map = self.view.approval_observer.active_pending
        has_pending = self.view.has_pending_approval

        if self.lease_store is not None:
            if has_pending:
                if not self._approval_lease_held:
                    try:
                        rec = self.lease_store.try_acquire(
                            self._approval_lease_key,
                            LEASE_APPROVAL_PENDING,
                            account=self.account,
                            holder_id=self._approval_lease_holder,
                            ttl_sec=120.0,
                            channel=self.channel,
                            metadata={"turn_id": self.turn_id, "pending_count": len(pending_map)},
                        )
                        if rec is not None:
                            self._approval_lease_held = True
                            self._approval_lease_heartbeat_at = now
                    except Exception:
                        log.warning("[%s] could not acquire approval lease for %s",
                                    self.account, self.turn_id[:8], exc_info=True)
                elif now - self._approval_lease_heartbeat_at >= 45.0:
                    try:
                        self.lease_store.heartbeat(
                            self._approval_lease_key,
                            LEASE_APPROVAL_PENDING,
                            self._approval_lease_holder,
                            ttl_sec=120.0,
                            metadata={"turn_id": self.turn_id, "pending_count": len(pending_map)},
                        )
                        self._approval_lease_heartbeat_at = now
                    except Exception:
                        log.debug("[%s] approval lease heartbeat failed for %s",
                                  self.account, self.turn_id[:8], exc_info=True)
            elif self._approval_lease_held:
                self._release_approval_lease()

        if self.on_approval is not None and pending_map:
            for approval_id, record in list(pending_map.items()):
                if not self.view.approval_observer.mark_notified(approval_id):
                    continue
                try:
                    await self.on_approval(record.as_safe_dict())
                except Exception:
                    log.warning("[%s] approval notice callback failed for %s",
                                self.account, self.turn_id[:8], exc_info=True)

    async def _tail(self) -> None:
        """Keep the view attached after closing, delivering anything late.

        A send that failed at closing time is retried here with backoff: the
        text is already in the ledger, and without a retry it would never be
        shown even though it was received.
        """
        deadline = time.monotonic() + self.tail_sec
        retry = 5.0
        try:
            while time.monotonic() < deadline:
                self.view.changed.clear()
                try:
                    await asyncio.wait_for(self.view.changed.wait(), timeout=retry)
                except asyncio.TimeoutError:
                    pass
                try:
                    await self._deliver_ready()
                    if self._delivered:
                        self.store.update(
                            self.turn_id, reply_text=self.view.joined_text()[:60000]
                        )
                except Exception:
                    log.warning("[%s] tail delivery failed for %s",
                                self.account, self.turn_id[:8], exc_info=True)
                retry = min(retry * 2, 60.0) if self._has_undelivered() else 5.0
        except asyncio.CancelledError:
            pass
        finally:
            try:
                if self._has_undelivered():
                    self.store.event(
                        self.turn_id, "deliver_abandoned", {"window_sec": int(self.tail_sec)}
                    )
                    log.warning("[%s] turn %s closed with undelivered text",
                                self.account, self.turn_id[:8])
            except Exception:
                pass
            try:
                self.store.event(self.turn_id, "tail_closed", {})
            except Exception:
                pass
            try:
                # Never call hub.get() during teardown: that can resurrect a new
                # ChatSubscription after hub.shutdown() has started.
                sub = (
                    self.hub.get_existing(self.session_id)
                    if hasattr(self.hub, "get_existing")
                    else self._sub
                )
                if sub is not None:
                    sub.detach(self.turn_id)
            except Exception:
                pass

    def _has_undelivered(self) -> bool:
        for message_id, reply in self.view.replies.items():
            if message_id in self._delivered:
                continue
            if not reply.text.strip():
                continue
            if self.store.was_delivered(self.account, message_id, channel=self.channel):
                continue
            return True
        for media_id in self.view.media_attachments:
            if media_id in self._delivered:
                continue
            if self.store.was_delivered(self.account, media_id, channel=self.channel):
                continue
            return True
        return False

    def _record(self, item: tuple) -> None:
        kind = item[0]
        detail = item[1:]
        if kind == "reply" and detail and hasattr(detail[0], "as_dict"):
            try:
                self.store.save_reply(
                    self.account, self.turn_id, detail[0], channel=self.channel
                )
            except Exception:
                log.warning("[%s] could not persist reply for %s",
                            self.account, self.turn_id, exc_info=True)
            detail = (detail[0].as_dict(),)
        elif kind == "task" and len(detail) >= 2 and isinstance(detail[1], str):
            try:
                self.store.update(self.turn_id, task_id=detail[1])
            except Exception:
                pass
        self.store.event(self.turn_id, kind, detail)

    def _subscription_ok(self) -> bool:
        """True only when we are actually listening: no pending resume, socket up."""
        if self._resume_pending or self._arm_error is not None:
            return False
        return self._sub is None or self._sub.connected

    def _is_settled(self, now: float) -> bool:
        """SDK settling for a task; SDK ``complete()`` for a plain answer.

        A chat that never reports a task id has nothing else to wait for, so the
        original quiet-window rule still applies. Once a task id exists we wait
        for its terminal event, which is what makes hour-long runs work.
        """
        # Hard gate: a turn can never be declared over while its subscription is
        # gone. "Quiet" during an outage only means "we stopped listening", and
        # the reply may still be arriving. turn_max_sec remains the backstop.
        if not self._subscription_ok():
            return False
        if self.view.settled(now):
            # A terminal event alone is not proof the turn is over: hold the
            # turn open until the chat has actually gone quiet for a while.
            return now - self.view.last_activity >= self.post_terminal_quiet_sec
        return (
            self.view.task_id is None
            and not self.view.running_tasks
            and self.view.complete(now)
        )

    # -- delivery -----------------------------------------------------------
    async def _deliver_ready(self, final: bool = False) -> None:
        for message_id, reply in list(self.view.replies.items()):
            if message_id in self._delivered:
                continue
            if not reply.done and not final:
                continue
            raw = reply.text
            text = raw.strip()
            if not text:
                if reply.done:
                    self._delivered.add(message_id)
                continue
            if self.store.was_delivered(self.account, message_id, channel=self.channel):
                self._delivered.add(message_id)
                continue
            # A partial body sent at closing time is not "delivered": the full
            # text may still arrive. The prefix is tracked in RAW coordinates
            # (same as the ledger text); only the suffix we publish is stripped.
            partial = self._partial_sent.get(message_id)
            if not reply.done:
                if partial and raw.startswith(partial):
                    out_text = raw[len(partial):].strip()
                    if not out_text:
                        continue
                else:
                    out_text = text
                try:
                    delivered = await self.notifier.publish(
                        out_text,
                        first=not self._first_published,
                        message_id=message_id,
                    )
                    if delivered is False:
                        continue
                except Exception as exc:
                    self.store.event(
                        self.turn_id, "deliver_failed", {"id": message_id, "error": str(exc)}
                    )
                    log.warning("[%s] could not deliver partial %s: %s",
                                self.account, message_id, exc)
                    continue
                self._partial_sent[message_id] = raw
                self.store.note_partial_sent(
                    self.account, message_id, raw, channel=self.channel
                )
                self._first_published = True
                self.store.update(self.turn_id, reply_text=self.view.joined_text()[:60000])
                self.store.event(
                    self.turn_id, "delivered_partial", {"id": message_id, "chars": len(out_text)}
                )
                continue
            if partial and raw.startswith(partial):
                out_text = raw[len(partial):].strip()
            else:
                out_text = text
            try:
                if out_text:
                    delivered = await self.notifier.publish(
                        out_text,
                        first=not self._first_published,
                        message_id=message_id,
                    )
                    if delivered is False:
                        continue
            except Exception as exc:
                self.store.event(
                    self.turn_id, "deliver_failed", {"id": message_id, "error": str(exc)}
                )
                log.warning("[%s] could not deliver %s: %s", self.account, message_id, exc)
                continue
            # Recorded only after the send returned: a crash in between means
            # one repeated message on resume, never a silently dropped one.
            self.store.note_delivered(
                self.account, message_id, self.turn_id, channel=self.channel
            )
            self._first_published = True
            self._delivered.add(message_id)
            self._partial_sent.pop(message_id, None)
            if message_id == self._last_stream_msg_id:
                self._last_stream_text = ""
                self._last_stream_msg_id = None
                reset_fn = getattr(self.notifier, "reset_stream_state", None)
                if callable(reset_fn):
                    try:
                        reset_fn()
                    except Exception:
                        pass
            self.store.update(self.turn_id, reply_text=self.view.joined_text()[:60000])
            self.store.event(
                self.turn_id, "delivered",
                {"id": message_id, "chars": len(out_text), "final": final},
            )
        await self._deliver_ready_media(final=final)

    async def _deliver_ready_media(self, *, final: bool = False) -> None:
        attachments = getattr(self.view, "media_attachments", None)
        if not attachments:
            return
        pending: list[tuple[str, Any]] = []
        for media_id, att in list(attachments.items()):
            if media_id in self._delivered:
                continue
            if self.store.was_delivered(self.account, media_id, channel=self.channel):
                self._delivered.add(media_id)
                continue
            pending.append((media_id, att))
        if not pending:
            return

        def _record_delivered(media_id: str, att: Any) -> None:
            self.store.note_delivered(
                self.account, media_id, self.turn_id, channel=self.channel
            )
            self._first_published = True
            self._delivered.add(media_id)
            self.store.event(
                self.turn_id,
                "delivered_media",
                {
                    "id": media_id,
                    "kind": att.kind,
                    "filename": att.filename,
                    "bytes": att.byte_len,
                    "final": final,
                },
            )

        publish_media_batch = getattr(self.notifier, "publish_cloud_media_batch", None)
        if len(pending) > 1 and callable(publish_media_batch):
            if self._is_cancel_requested():
                return
            try:
                await publish_media_batch(
                    pending,
                    on_delivered=_record_delivered,
                    is_cancelled=self._is_cancel_requested,
                )
            except Exception as exc:
                self.store.event(
                    self.turn_id,
                    "deliver_media_batch_failed",
                    {"count": len(pending), "error": type(exc).__name__},
                )
                log.warning(
                    "[%s] could not deliver media batch (%d items): %s",
                    self.account,
                    len(pending),
                    type(exc).__name__,
                )
            return

        publish_media = getattr(self.notifier, "publish_cloud_media", None)
        for media_id, att in pending:
            if self._is_cancel_requested():
                break
            try:
                if callable(publish_media):
                    delivered = await publish_media(att)
                else:
                    fallback = format_media_fallback_notice(att)
                    delivered = await self.notifier.publish(
                        fallback,
                        first=not self._first_published,
                        message_id=media_id,
                    )
                if delivered is False:
                    continue
            except Exception as exc:
                self.store.event(
                    self.turn_id,
                    "deliver_media_failed",
                    {"id": media_id, "kind": att.kind, "error": type(exc).__name__},
                )
                log.warning(
                    "[%s] could not deliver media %s (%s): %s",
                    self.account,
                    media_id,
                    att.kind,
                    type(exc).__name__,
                )
                continue
            _record_delivered(media_id, att)

    async def _maybe_stream_draft(self, now: float) -> None:
        """Best-effort incremental streaming for in-progress reply text.

        Streaming is strictly advisory: errors are swallowed and never affect
        authoritative ``_deliver_ready()`` delivery or SQLite ledger state.
        """
        if not self.enable_streaming:
            return
        stream_fn = getattr(self.notifier, "stream_draft", None)
        if not callable(stream_fn):
            return
        active_id: str | None = None
        active_text = ""
        for message_id, reply in list(self.view.replies.items()):
            if message_id in self._delivered or reply.done:
                continue
            txt = reply.text.strip()
            if txt:
                active_id = message_id
                active_text = txt
        if not active_id or not active_text:
            return
        if active_id == self._last_stream_msg_id and active_text == self._last_stream_text:
            return
        if self._last_stream_at > 0.0 and (now - self._last_stream_at) < self.stream_edit_interval_sec:
            return
        self._last_stream_at = now
        try:
            outcome = await stream_fn(active_text)
        except Exception as exc:
            log.debug("[%s] stream_draft failed (non-fatal): %s", self.account, type(exc).__name__)
            return
        if outcome not in ("backoff", "error"):
            self._last_stream_text = active_text
            self._last_stream_msg_id = active_id
            if getattr(self.notifier, "has_status", False):
                self._status_visible = True
            self._sync_status_id()

    async def _finalize_cancelled(self, started: float) -> str:
        elapsed = int(time.monotonic() - started)
        self.store.update(
            self.turn_id,
            status="cancelled",
            task_result="cancelled",
            reply_text=self.view.joined_text()[:60000],
        )
        self.store.event(
            self.turn_id,
            "user_cancelled",
            {
                "reason": self._cancel_reason,
                "elapsed": elapsed,
                "remote_cancel_supported": False,
            },
        )
        if self._status_visible or getattr(self.notifier, "has_status", False):
            try:
                await self.notifier.set_status(
                    f"⏹ 已取消本地跟踪 · {elapsed // 60}分{elapsed % 60:02d}秒"
                )
            except Exception:
                pass
        log.info(
            "[%s] turn %s cancelled locally after %ds (reason=%s)",
            self.account,
            self.turn_id[:8],
            elapsed,
            self._cancel_reason,
        )
        return "cancelled"

    def _sync_status_id(self) -> None:
        """Remember the progress line so a resumed turn can reuse it."""
        msg_id = getattr(self.notifier, "status_id", None)
        if msg_id is None or msg_id == self._status_synced:
            return
        self._status_synced = msg_id
        try:
            self.store.update(self.turn_id, meta=json.dumps({"status_msg_id": msg_id}))
        except Exception:
            pass

    async def _refresh_status(self, *, force: bool, note: str | None = None) -> None:
        now = time.monotonic()
        if not force and now - self._last_status_edit < STATUS_EDIT_INTERVAL_S:
            return
        if (
            not self._status_visible
            and not force
            and self.view.activity_text is None
            and now - self._started_at < FIRST_STATUS_DELAY_S
        ):
            # Fast turn: stay quiet until it is clear this is not a quick answer.
            return
        self._last_status_edit = now
        bits: list[str] = []
        text_now = self.view.activity_text
        if text_now and text_now.strip().lower() not in ("online", "idle"):
            bits.append(text_now)
        else:
            bits.append("已提交")
        if note:
            bits.append(note)
        chars = sum(len(r.text) for r in self.view.replies.values())
        if chars:
            bits.append(f"已收到 {chars} 字")
        text = " · ".join(bits)
        if text == self._last_status_text:
            return
        self._last_status_text = text
        try:
            if self._status_visible:
                await self.notifier.set_status(text)
            else:
                await self.notifier.ensure_status(text)
                log.info("[%s] turn %s status line %s",
                         self.account, self.turn_id[:8],
                         getattr(self.notifier, "status_id", None))
            self._status_visible = True
            self._sync_status_id()
        except Exception:
            pass

    async def _finalize(self, reason: str, started: float) -> str:
        if self._is_cancel_requested():
            return await self._finalize_cancelled(started)
        status = "finished" if reason in ("finished", "empty") else reason
        task = self.view.task_result or ("completed" if status == "finished" else "")
        elapsed = int(time.monotonic() - started)
        self.store.update(
            self.turn_id,
            status=status,
            task_result=task,
            reply_text=self.view.joined_text()[:60000],
        )
        await self._deliver_ready(final=True)

        if reason == "empty":
            await self.notifier.publish("Muse 已结束这次任务，但没有返回可展示的文本。", first=True)
        elif reason == "finished" and not self.view.replies and not self.view.media_attachments:
            await self.notifier.publish("Muse 结束了这次会话，没有返回文本。", first=True)
        elif reason == "abandoned":
            await self.notifier.publish(
                f"⚠️ 这个任务已超过 {self.turn_max_sec // 3600} 小时没有结束，停止跟踪。"
                "已经收到并保存的内容在上方，未完成部分需要重新发起。",
                first=not self._first_published,
            )

        marker = {
            "finished": f"✅ 完成 · {elapsed // 60}分{elapsed % 60:02d}秒 · 任务终态 {task or 'completed'}",
            "empty": "✅ 完成 · 无文本输出",
            "abandoned": "⏹ 已停止跟踪",
        }.get(reason, f"⏹ {reason}")
        if self._status_visible:
            try:
                await self.notifier.set_status(marker)
            except Exception:
                pass

        self.store.event(
            self.turn_id, "settled",
            {"reason": reason, "task": task, "elapsed": elapsed},
        )
        log.info(
            "[%s] turn %s %s after %ds (task=%s)",
            self.account, self.turn_id[:8], reason, elapsed, task or "-",
        )
        if self.tail_sec > 0 and not self._is_cancel_requested():
            self._tail_task = asyncio.create_task(self._tail())
            if hasattr(self.hub, "register_tail"):
                self.hub.register_tail(self._tail_task)
        return status
