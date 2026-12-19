"""Replay only eligible events and unsent WeChat replies after restart."""
import json
import logging

from muse_delivery import submit_outcome
from .notifier import WeChatNotifier

log = logging.getLogger(__name__)


class WeChatRecovery:
    def _schedule_pending(self, runtime, limit):
        account = runtime.cfg.muse_account
        # Already scheduled events may remain pending during coalescing.
        rows = self.store.pending_inbound_events(
            limit=limit + len(self._scheduled_events), channel="wechat", account=account
        )
        for row in rows:
            event_id = row["external_event_id"]
            if (account, event_id) in self._scheduled_events:
                continue
            try:
                payload = json.loads(row["payload_json"])
                sender = payload.get("from_user_id") if isinstance(payload, dict) else None
                valid = (isinstance(sender, str) and sender and payload.get("event_id") == event_id
                         and self._authorized(runtime, sender))
            except (TypeError, ValueError):
                valid = False
            if not valid:
                self.store.mark_inbound_failed("wechat", account, event_id)
                continue
            if self._schedule_batch(runtime, payload):
                limit -= 1
                if not limit:
                    break

    async def _recover(self) -> None:
        assert self.store is not None
        for runtime in self.runtimes.values():
            self.store.reset_inbound_processing(
                channel="wechat", account=runtime.cfg.muse_account
            )
        for row in self.store.open_turns(channel="wechat"):
            if row.get("channel") != "wechat":
                continue
            runtime = self.runtimes.get(row["account"])
            if runtime is None:
                continue
            destination = row.get("external_chat_id")
            if not destination or not self._authorized(runtime, str(destination)):
                self.store.recover_turn_status(row, "failed")
                continue
            outcome = submit_outcome(row.get("submit_state"), row.get("status"))
            if outcome == "acked":
                self._recovery_queue.append((runtime, row))
            elif outcome == "rejected":
                self.store.recover_turn_status(row, "failed")
            else:
                self.store.recover_turn_status(row, "unknown")
                destination = row.get("external_chat_id")
                if destination:
                    await self._send_notice(
                        runtime,
                        str(destination),
                        "⚠️ 服务重启时上一条消息尚未确认送达 Muse，可能已经丢失，请重新发送。",
                        key=f"unknown:{row['turn_id']}",
                        turn_id=row["turn_id"],
                    )
        self._drain_recovery()
        for runtime in self.runtimes.values():
            self._schedule_pending(runtime, 1000)
        await self._redeliver_finished()

    async def _redeliver_finished(self) -> None:
        assert self.store is not None
        assert self.outbox is not None
        for row in self.store.undelivered_channel_replies("wechat"):
            runtime = self.runtimes.get(row["account"])
            destination = row.get("external_chat_id")
            if runtime is None or not destination or not self._authorized(runtime, str(destination)):
                continue
            full = row.get("text") or ""
            prefix = row.get("sent_prefix") or ""
            text = full[len(prefix):].strip() if full.startswith(prefix) else full.strip()
            notifier = WeChatNotifier(
                self.outbox,
                account=row["account"],
                destination=str(destination),
                turn_id=row["turn_id"],
            )
            if not text:
                if row.get("done"):
                    self.store.note_delivered(
                        row["account"], row["muse_msg_id"], row["turn_id"], channel="wechat"
                    )
                continue
            delivered = await notifier.publish(text, first=True, message_id=row["muse_msg_id"])
            if delivered is False:
                continue
            if row.get("done"):
                self.store.note_delivered(
                    row["account"], row["muse_msg_id"], row["turn_id"], channel="wechat"
                )
            else:
                self.store.note_partial_sent(
                    row["account"], row["muse_msg_id"], full, channel="wechat"
                )
