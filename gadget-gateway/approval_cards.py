"""Synchronization of cross-channel Telegram approval cards."""
import asyncio
import logging

from muse_delivery import STATE_APPROVAL_CONFIRMED, STATE_APPROVAL_DENIED

log = logging.getLogger(__name__)


class ApprovalCards:
    @staticmethod
    def _clean_approval_card_body(summary: str, *, header: str, footer: str) -> str:
        """Rewrite a stored read-only approval summary into an interactive or closed card body."""
        lines: list[str] = []
        for idx, raw_line in enumerate(str(summary or "").strip().splitlines()):
            line = raw_line.strip()
            if not line:
                continue
            if idx == 0 and ("正在等待原生审批" in line or "原生审批请求" in line):
                continue
            if "网关当前为只读提醒" in line:
                continue
            lines.append(line)
        out = [header, *lines]
        if footer:
            out.append(footer)
        return "\n".join(out)

    async def _dispatch_cross_channel_native_approvals(self) -> int:
        """Auto-push interactive Telegram approval cards for approvals originated on WeChat."""
        dispatched = 0
        for rt in self.runtimes:
            if not self._native_approvals_enabled(rt):
                continue
            users, _ = self._effective_acl(rt.cfg)
            eligible = {uid for uid in users if uid > 0}
            admin_chat_id = rt.cfg.cross_channel_admin_id
            if admin_chat_id is None:
                fallback = self._parse_int_id(rt.cfg.web_wake_admin_id)
                if fallback is not None and fallback in eligible:
                    admin_chat_id = fallback
                elif len(eligible) == 1:
                    admin_chat_id = next(iter(eligible))
            if admin_chat_id not in eligible:
                if len(eligible) > 1 and rt.cfg.cross_channel_admin_id is None:
                    log.warning(
                        "[%s] skipping cross-channel native approval cards: multiple allowed users "
                        "and neither cross_channel_admin_id nor allowlisted web_wake_admin_id is set",
                        rt.cfg.name,
                    )
                # Never rotate tokens or expose summaries to an arbitrary recipient.
                continue
            rows = self.store.list_undispatched_native_approvals(
                rt.cfg.name, exclude_channel="telegram"
            )
            for row in rows:
                aid = str(row.get("native_approval_id") or "").strip()
                rhash = str(row.get("request_hash") or "").strip()
                if not aid or not rhash:
                    continue
                refreshed, created, raw_token = self.store.upsert_native_approval(
                    account=rt.cfg.name,
                    native_approval_id=aid,
                    request_hash=rhash,
                    sanitized_summary=str(row.get("sanitized_summary") or ""),
                    channel=str(row.get("channel") or "wechat"),
                    turn_id=row.get("turn_id"),
                    session_id=row.get("session_id"),
                    expires_at=row.get("expires_at"),
                    is_sensitive_payment=bool(row.get("is_sensitive_payment")),
                    rotate_token=True,
                )
                if not created or not raw_token:
                    continue
                sensitive = bool(row.get("is_sensitive_payment"))
                src_channel = str(row.get("channel") or "other")
                if src_channel == "wechat":
                    src_label = "微信（跨通道联动审批卡）"
                elif src_channel == "muse_snapshot":
                    src_label = "Muse 实时审批同步"
                else:
                    src_label = f"{src_channel}（跨通道联动审批卡）"
                summary = str(row.get("sanitized_summary") or "").strip()
                if sensitive:
                    footer = (
                        "出于安全策略，支付类审批不在 Telegram 提供一键允许，请在 Muse App/Web 核对后处理，或点击下方拒绝。\n"
                        f"来源渠道：{src_label}"
                    )
                    buttons = [[{"text": "❌ 拒绝", "callback_data": f"ma:{raw_token}:d"}]]
                else:
                    footer = (
                        "请选择处理方式（单次消费，仅对本次请求有效）：\n"
                        f"来源渠道：{src_label}"
                    )
                    buttons = [
                        [
                            {"text": "✅ 仅此次允许", "callback_data": f"ma:{raw_token}:a"},
                            {"text": "❌ 拒绝", "callback_data": f"ma:{raw_token}:d"},
                        ]
                    ]
                card_text = self._clean_approval_card_body(
                    summary,
                    header=f"🔐 Muse「{rt.cfg.name}」原生审批请求",
                    footer=footer,
                )
                try:
                    sent = await rt.tg.send_message(
                        admin_chat_id,
                        card_text,
                        reply_markup={"inline_keyboard": buttons},
                    )
                except Exception as exc:
                    self.store.record_native_approval_card_failure(
                        rt.cfg.name, aid, f"{type(exc).__name__}: {exc}"
                    )
                    log.warning("[%s] cross-channel approval card send failed for %s: %s", rt.cfg.name, aid[:16], exc)
                    continue
                msg_id = sent.get("message_id") if isinstance(sent, dict) else None
                if isinstance(msg_id, int):
                    bound = self.store.bind_native_approval_card(
                        rt.cfg.name,
                        aid,
                        chat_id=admin_chat_id,
                        thread_id=None,
                        message_id=msg_id,
                        expected_callback_token_hash=str(refreshed["callback_token_hash"]),
                    )
                    if bound:
                        dispatched += 1
                    else:
                        log.warning(
                            "[%s] cross-channel approval card bind rejected for %s; clearing orphaned keyboard",
                            rt.cfg.name,
                            aid[:16],
                        )
                        try:
                            await rt.tg.clear_inline_keyboard(admin_chat_id, msg_id)
                        except Exception:
                            pass
        return dispatched

    async def _sync_resolved_native_approval_cards(self) -> int:
        """Update Telegram approval cards in-place once resolved via WeChat, Telegram, or Muse App/Web."""
        synced = 0
        for rt in self.runtimes:
            if not self._native_approvals_enabled(rt):
                continue
            rows = self.store.list_stale_native_approval_cards(rt.cfg.name)
            for row in rows:
                aid = str(row.get("native_approval_id") or "").strip()
                raw_chat = row.get("card_chat_id")
                msg_id = row.get("card_message_id")
                if not aid or raw_chat is None or not isinstance(msg_id, int):
                    continue
                try:
                    chat_id = int(str(raw_chat))
                except (TypeError, ValueError):
                    self.store.mark_native_approval_card_closed(rt.cfg.name, aid)
                    continue
                if not self._may_replay(rt, chat_id):
                    self.store.mark_native_approval_card_closed(rt.cfg.name, aid)
                    continue
                state = str(row.get("state") or "")
                decided_by = str(row.get("decided_by") or "").strip()
                if decided_by.startswith("wechat:"):
                    actor_src = "微信"
                elif decided_by:
                    actor_src = "Telegram"
                else:
                    actor_src = "Muse 官方端"
                if state == STATE_APPROVAL_CONFIRMED:
                    status_line = f"✅ 状态：已允许（处理渠道：{actor_src}）"
                elif state == STATE_APPROVAL_DENIED:
                    status_line = f"❌ 状态：已拒绝（处理渠道：{actor_src}）"
                else:
                    status_line = "⌛ 状态：已在其他端处理或过期"
                updated_text = self._clean_approval_card_body(
                    str(row.get("sanitized_summary") or ""),
                    header=f"🔐 Muse「{rt.cfg.name}」原生审批（已结束）",
                    footer=status_line,
                )
                try:
                    edited = await rt.tg.edit_message(
                        chat_id,
                        msg_id,
                        updated_text,
                        reply_markup={"inline_keyboard": []},
                    )
                except Exception as exc:
                    log.warning("[%s] approval edit failed (%s); will retry",
                                rt.cfg.name, type(exc).__name__)
                    continue
                if not edited:
                    log.warning(
                        "[%s] failed to edit resolved approval card %s (msg=%s); will retry",
                        rt.cfg.name,
                        aid[:16],
                        msg_id,
                    )
                    continue
                self.store.mark_native_approval_card_closed(rt.cfg.name, aid)
                synced += 1
        return synced

    async def _native_approval_card_loop(self) -> None:
        """Poll shared SQLite ledger for cross-channel native approvals and keep TG cards synced."""
        while not self.stop_event.is_set():
            try:
                await asyncio.wait_for(self.stop_event.wait(), timeout=5.0)
                break
            except asyncio.TimeoutError:
                pass
            try:
                await self._dispatch_cross_channel_native_approvals()
                await self._sync_resolved_native_approval_cards()
            except Exception:
                log.exception("Cross-channel native approval card sync failed")
