"""Minimalist, zero-icon two-way Telegram Bot controller for OCI Catcher Pro v2.

Design principles:
- Strictly ZERO icons/emojis anywhere in messages, menus, or inline buttons.
- Pixel-aligned `<pre>` status cards per account so labels align cleanly on mobile & desktop.
- Multi-account Scope Selector buttons (`*ALL*`, `acc1`, `acc2`, ...) when running 2+ accounts,
  allowing per-account or global control directly from inline buttons.
- Short, crisp button labels (never truncated on narrow mobile screens) + dismissible `[Close]` sub-cards.
"""

from __future__ import annotations

import asyncio
import html
import logging
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

import requests

from oci_catcher import timeutil
from oci_catcher.catcher import CatcherWorker
from oci_catcher.config import (
    ConfigError,
    TelegramConfig,
    parse_speed_mode,
    parse_tier,
    persist_timezone,
)
from oci_catcher.log_utils import get_recent_logs
from oci_catcher.models import (
    CaughtInstance,
    ClassifiedError,
    QuotaLimits,
    WorkerStats,
)
from oci_catcher.oci_service import ResolvedLaunchPlan
from oci_catcher.state import StateLockStore

logger = logging.getLogger("oci_catcher.telegram")


def _format_duration(seconds: float) -> str:
    sec = max(0, int(seconds))
    days, rem = divmod(sec, 86400)
    hours, rem = divmod(rem, 3600)
    mins, secs = divmod(rem, 60)
    if days > 0:
        return f"{days}d {hours:02d}:{mins:02d}"
    return f"{hours:02d}:{mins:02d}:{secs:02d}"


def _esc(text: Any) -> str:
    return html.escape(str(text) if text is not None else "")


def _close_keyboard() -> Dict[str, Any]:
    return {"inline_keyboard": [[{"text": "Close", "callback_data": "cb:close"}]]}


class TelegramController:
    """Manages minimalist Live Dashboard, multi-account scope controls, alerts, and commands."""

    def __init__(
        self,
        config: TelegramConfig,
        workers: List[CatcherWorker],
        state_store: Optional[StateLockStore] = None,
        shutdown_callback: Optional[Callable[[], None]] = None,
        config_path: Optional[Path] = None,
    ) -> None:
        self.cfg = config
        self.workers: Dict[str, CatcherWorker] = {w.cfg.name: w for w in workers}
        self.state_store = state_store
        self._shutdown_callback = shutdown_callback
        self._config_path = config_path
        self._selected_scope: str = "ALL"

        self._session = requests.Session()
        self._dashboard_msg_id: Optional[int] = None
        self._last_dashboard_text: str = ""
        self._last_update_id: int = 0
        self._running = False
        self._tasks: List[asyncio.Task[Any]] = []
        self._started_at = time.monotonic()

    @property
    def enabled(self) -> bool:
        return self.cfg.enabled

    def _api_url(self, method: str) -> str:
        return f"https://api.telegram.org/bot{self.cfg.bot_token}/{method}"

    def _post_sync(
        self, method: str, payload: Dict[str, Any], timeout: float = 20.0
    ) -> Optional[Dict[str, Any]]:
        if not self.enabled:
            return None
        try:
            resp = self._session.post(self._api_url(method), json=payload, timeout=timeout)
            data = resp.json()
            if not data.get("ok"):
                desc = str(data.get("description", ""))
                if "message is not modified" not in desc.lower():
                    logger.debug("Telegram API (%s): %s", method, desc)
                return None
            return data.get("result")
        except Exception as exc:
            logger.debug("Telegram connection warning (%s): %s", method, exc)
            return None

    async def _call_api(
        self, method: str, payload: Dict[str, Any], timeout: float = 20.0
    ) -> Optional[Dict[str, Any]]:
        return await asyncio.to_thread(self._post_sync, method, payload, timeout)

    async def _post_webhook(self, title: str, text: str) -> None:
        url = (self.cfg.webhook_url or "").strip()
        if not url:
            return

        def _send() -> None:
            try:
                self._session.post(url, json={"title": title, "content": text}, timeout=12.0)
            except Exception:
                pass

        await asyncio.to_thread(_send)

    def _build_dashboard_keyboard(self) -> Dict[str, Any]:
        if not self.cfg.interactive_commands:
            return {"inline_keyboard": []}

        rows: List[List[Dict[str, str]]] = []

        # Multi-account scope selector row(s) when managing 2+ accounts
        if len(self.workers) > 1:
            scope_btns: List[Dict[str, str]] = [
                {
                    "text": "[ALL]" if self._selected_scope == "ALL" else "ALL",
                    "callback_data": "cb:scope:ALL",
                }
            ]
            for name in self.workers:
                short_name = name[:10]
                label = f"[{short_name}]" if self._selected_scope == name else short_name
                scope_btns.append({"text": label, "callback_data": f"cb:scope:{name[:48]}"})

            for i in range(0, len(scope_btns), 4):
                rows.append(scope_btns[i : i + 4])

        rows.extend(
            [
                [
                    {"text": "Refresh", "callback_data": "cb:refresh"},
                    {"text": "Try Now", "callback_data": "cb:now"},
                    {"text": "Pause", "callback_data": "cb:pause"},
                    {"text": "Resume", "callback_data": "cb:resume"},
                ],
                [
                    {"text": "Turbo", "callback_data": "cb:mode:turbo"},
                    {"text": "Adaptive", "callback_data": "cb:mode:adaptive"},
                    {"text": "Balanced", "callback_data": "cb:mode:balanced"},
                    {"text": "Safe", "callback_data": "cb:mode:safe"},
                ],
                [
                    {"text": "Quota", "callback_data": "cb:quota"},
                    {"text": "VMs", "callback_data": "cb:instances"},
                    {"text": "Unlock", "callback_data": "cb:unlock"},
                    {"text": "Logs", "callback_data": "cb:logs"},
                ],
            ]
        )
        return {"inline_keyboard": rows}

    async def send_message(
        self,
        html_text: str,
        silent: bool = False,
        pin: bool = False,
        reply_markup: Optional[Dict[str, Any]] = None,
        chat_id: Optional[str] = None,
    ) -> Optional[int]:
        if not self.enabled:
            return None
        target_chat = chat_id or self.cfg.primary_chat_id
        if not target_chat:
            return None
        payload: Dict[str, Any] = {
            "chat_id": target_chat,
            "text": html_text,
            "parse_mode": "HTML",
            "disable_web_page_preview": True,
            "disable_notification": silent,
        }
        if reply_markup and reply_markup.get("inline_keyboard"):
            payload["reply_markup"] = reply_markup

        res = await self._call_api("sendMessage", payload)
        msg_id = res.get("message_id") if isinstance(res, dict) else None
        if pin and msg_id:
            await self._call_api(
                "pinChatMessage",
                {
                    "chat_id": target_chat,
                    "message_id": msg_id,
                    "disable_notification": True,
                },
            )
        return msg_id

    async def send_alert(self, html_text: str, silent: bool = False, pin: bool = False) -> Optional[int]:
        return await self.send_message(html_text=html_text, silent=silent, pin=pin)

    # ── Lifecycle ─────────────────────────────────────────────────────────────

    async def start(self) -> None:
        if not self.enabled:
            logger.info("Telegram Bot chua cau hinh - chi ghi log tai may.")
            return

        self._running = True
        await self._call_api(
            "setMyCommands",
            {
                "commands": [
                    {"command": "status", "description": "Bang trang thai va dieu khien"},
                    {"command": "now", "description": "Thu san ngay lap tuc (/now [profile])"},
                    {"command": "pause", "description": "Tam dung (/pause [profile])"},
                    {"command": "resume", "description": "Tiep tuc hoac chay lai (/resume [profile])"},
                    {"command": "mode", "description": "Doi toc do (/mode turbo|adaptive|balanced|safe)"},
                    {"command": "interval", "description": "Chu ky tuy chinh (/interval min max [profile])"},
                    {"command": "shape", "description": "Doi OCPU RAM (/shape 2 12 [fb] [profile])"},
                    {"command": "name", "description": "Doi ten may (/name ten-moi [profile])"},
                    {"command": "unlock", "description": "Xoa khoa .caught.lock (/unlock [profile])"},
                    {"command": "quota", "description": "Xem han muc Free Tier hien tai"},
                    {"command": "instances", "description": "Danh sach VPS dang chay tren OCI"},
                    {"command": "log", "description": "Xem log gan nhat (/log [so_dong])"},
                    {"command": "tz", "description": "Mui gio hien thi (/tz vn | sg | utc | +7)"},
                    {"command": "help", "description": "Danh sach lenh"},
                ]
            },
        )

        initial_text = self.render_dashboard()
        self._dashboard_msg_id = await self.send_message(
            initial_text,
            silent=True,
            pin=True,
            reply_markup=self._build_dashboard_keyboard(),
        )
        self._last_dashboard_text = initial_text

        self._tasks.append(asyncio.create_task(self._dashboard_refresh_loop()))
        if self.cfg.interactive_commands:
            self._tasks.append(asyncio.create_task(self._update_polling_loop()))

    async def stop(self) -> None:
        self._running = False
        await self.refresh_dashboard(force=True)
        for task in self._tasks:
            task.cancel()
        for task in self._tasks:
            try:
                await task
            except asyncio.CancelledError:
                pass
        self._tasks.clear()

    async def _dashboard_refresh_loop(self) -> None:
        interval = max(10, self.cfg.dashboard_update_seconds)
        while self._running:
            await asyncio.sleep(interval)
            await self.refresh_dashboard()

    async def refresh_dashboard(self, force: bool = False) -> None:
        if not self.enabled or not self._dashboard_msg_id or not self.cfg.primary_chat_id:
            return
        text = self.render_dashboard()
        if not force and text == self._last_dashboard_text:
            return
        self._last_dashboard_text = text
        payload: Dict[str, Any] = {
            "chat_id": self.cfg.primary_chat_id,
            "message_id": self._dashboard_msg_id,
            "text": text,
            "parse_mode": "HTML",
            "disable_web_page_preview": True,
        }
        kb = self._build_dashboard_keyboard()
        if kb.get("inline_keyboard"):
            payload["reply_markup"] = kb
        await self._call_api("editMessageText", payload)

    def render_dashboard(self) -> str:
        """Render clean, pixel-aligned, zero-icon dashboard supporting 1 to N accounts."""
        uptime = _format_duration(time.monotonic() - self._started_at)
        now_label = f"{timeutil.fmt_clock()} {timeutil.offset_label()}"
        now_ts = time.time()

        total = len(self.workers)
        active = sum(1 for w in self.workers.values() if w.stats.status in ("RUNNING", "THROTTLED", "INIT"))
        caught_cnt = sum(1 for w in self.workers.values() if w.stats.status == "CAUGHT")

        lines: List[str] = [
            f"<b>OCI CATCHER</b> | <code>{now_label}</code> | Up <code>{uptime}</code>",
        ]
        if total > 1:
            lines.append(
                f"Accounts: <b>{total}</b> (Running <b>{active}</b>, Caught <b>{caught_cnt}</b>) | "
                f"Scope: <code>{_esc(self._selected_scope)}</code>"
            )
        lines.append("")

        compact_mode = total > 8

        for idx, (name, worker) in enumerate(self.workers.items(), start=1):
            st = worker.stats
            mode_tag = f" ({_esc(st.speed_mode)})" if st.status in ("RUNNING", "THROTTLED") else ""
            prefix = f"{idx}. " if total > 1 else ""
            lines.append(f"<b>{prefix}[{_esc(name)}] {_esc(st.status)}</b>{mode_tag}")

            if compact_mode:
                ip_or_wait = (
                    f"IP {st.caught.public_ip or 'pending'}"
                    if st.caught
                    else f"Wait {st.next_wait_seconds:g}s"
                )
                lines.append(
                    f"<code>{_esc(st.display_name)} | {_esc(st.current_shape)} | "
                    f"Tries {st.attempts} | {_esc(ip_or_wait)}</code>"
                )
                continue

            card: List[str] = []
            if st.tenancy_name or st.region:
                acc_str = " / ".join(p for p in (st.tenancy_name, st.region) if p)
                card.append(f"Account : {acc_str}")

            fb_note = f" (fb {st.fallback_summary})" if st.fallback_summary else ""
            card.append(f"Target  : {st.display_name} | {st.current_shape}{fb_note}")

            if st.caught:
                ip_str = st.caught.public_ip or "pending"
                priv_str = f" (priv {st.caught.private_ip})" if st.caught.private_ip else ""
                card.append(f"IP      : {ip_str}{priv_str}")
                card.append(f"Result  : {st.caught.attempts} tries ({_format_duration(st.caught.elapsed_seconds)})")
                if st.caught.caught_at:
                    card.append(f"Caught  : {timeutil.fmt_full(st.caught.caught_at)}")
            elif st.status == "STOPPED":
                reason = (st.fatal_reason or st.last_error)[:95]
                card.append(f"Tries   : {st.attempts}")
                card.append(f"Reason  : {reason}")
            else:
                cycle_part = f" (cycle {st.cycles})" if st.ad_count > 1 else ""
                wait_str = (
                    f"{st.next_wait_seconds:g}s"
                    if st.next_wait_seconds > 0
                    else f"~{st.current_base_delay:g}s"
                )
                card.append(f"Tries   : {st.attempts}{cycle_part} | Wait {wait_str}")
                card.append(
                    f"Errors  : Cap {st.capacity_errors} | 429 {st.throttle_429_errors} | Net {st.network_errors}"
                )
                if st.last_attempt_ts:
                    ad_tag = f" | {st.current_ad}" if st.current_ad and st.ad_count > 1 else ""
                    ago = timeutil.fmt_ago(now_ts - st.last_attempt_ts)
                    card.append(f"Check   : {timeutil.fmt_clock(st.last_attempt_ts)} ({ago} ago){ad_tag}")
                short_err = st.last_error[:64] + ("..." if len(st.last_error) > 64 else "")
                card.append(f"Last    : {short_err}")

            lines.append("<pre>" + _esc("\n".join(card)) + "</pre>")

        return "\n".join(lines).rstrip()

    # ── EventCallbacks ────────────────────────────────────────────────────────

    async def on_worker_started(self, stats: WorkerStats, plan: ResolvedLaunchPlan) -> None:
        await self.refresh_dashboard(force=True)

    async def on_instance_caught(self, caught: CaughtInstance, lock_path: str) -> None:
        await self.refresh_dashboard(force=True)
        ip_display = caught.public_ip or "pending (check OCI Console)"
        detail_rows = [
            f"Profile : {caught.profile_name}",
            f"Account : {caught.tenancy_name}" + (f" ({caught.account_email})" if caught.account_email else ""),
            f"Region  : {caught.region} | {caught.availability_domain}",
            f"Name    : {caught.display_name}",
            f"Shape   : {caught.shape_label}",
            f"Public  : {ip_display}",
            f"Private : {caught.private_ip or '-'}",
            f"OCID    : {caught.instance_id}",
            f"Tries   : {caught.attempts} ({_format_duration(caught.elapsed_seconds)})",
            f"Time    : {timeutil.fmt_full(caught.caught_at or None)}",
        ]
        lines = [
            "<b>INSTANCE CREATED</b>",
            "<pre>" + _esc("\n".join(detail_rows)) + "</pre>",
        ]
        if caught.public_ip:
            lines.append(f"SSH: <code>ssh ubuntu@{_esc(caught.public_ip)}</code>")
        lines.append(f"<a href=\"{_esc(caught.console_url)}\">Open OCI Console</a>")

        await self.send_message("\n".join(lines), silent=False)
        await self._post_webhook(
            title=f"OCI Instance Created: {caught.display_name}",
            text=f"IP: {ip_display} | Shape: {caught.shape_label} | Region: {caught.region}",
        )

    async def on_worker_fatal(self, stats: WorkerStats, error: ClassifiedError) -> None:
        await self.refresh_dashboard(force=True)
        detail_rows = [
            f"Profile : {stats.profile_name} ({stats.display_name})",
            f"Error   : {error.short_line()}",
            f"Time    : {timeutil.fmt_full()}",
        ]
        lines = [
            "<b>WORKER STOPPED</b>",
            "<pre>" + _esc("\n".join(detail_rows)) + "</pre>",
        ]
        if error.hint:
            lines.append(_esc(error.hint))
        await self.send_message("\n".join(lines), silent=False)
        await self._post_webhook(
            title=f"OCI Worker Stopped: {stats.profile_name}",
            text=error.short_line(),
        )

    # ── Two-Way Polling (Commands & Inline Button Callbacks) ──────────────────

    def _is_authorized(self, chat_id: str) -> bool:
        return chat_id.strip() in self.cfg.allowed_chat_ids

    def _scoped_workers(self) -> List[CatcherWorker]:
        if self._selected_scope == "ALL" or self._selected_scope not in self.workers:
            return list(self.workers.values())
        return [self.workers[self._selected_scope]]

    async def _update_polling_loop(self) -> None:
        init = await self._call_api("getUpdates", {"offset": -1, "timeout": 1}, timeout=10.0)
        if isinstance(init, list) and init:
            self._last_update_id = int(init[-1]["update_id"]) + 1

        while self._running:
            updates = await self._call_api(
                "getUpdates",
                {
                    "offset": self._last_update_id,
                    "timeout": 15,
                    "allowed_updates": ["message", "callback_query"],
                },
                timeout=25.0,
            )
            if not isinstance(updates, list):
                await asyncio.sleep(3)
                continue

            for upd in updates:
                self._last_update_id = max(self._last_update_id, int(upd.get("update_id", 0)) + 1)

                if "callback_query" in upd:
                    await self._handle_callback_query(upd["callback_query"])
                    continue

                msg = upd.get("message") or {}
                chat = msg.get("chat") or {}
                sender_chat_id = str(chat.get("id", ""))
                if not self._is_authorized(sender_chat_id):
                    logger.warning("Tu choi lenh Telegram tu chat_id=%s", sender_chat_id)
                    continue

                text = (msg.get("text") or "").strip()
                if text.startswith("/"):
                    await self._dispatch_command(text, reply_chat_id=sender_chat_id)

    async def _answer_cb(self, cb_id: str, notice: str = "") -> None:
        payload: Dict[str, Any] = {"callback_query_id": cb_id}
        if notice:
            payload["text"] = notice[:180]
        await self._call_api("answerCallbackQuery", payload, timeout=10.0)

    async def _handle_callback_query(self, cb: Dict[str, Any]) -> None:
        cb_id = str(cb.get("id", ""))
        msg = cb.get("message") or {}
        chat = msg.get("chat") or {}
        chat_id = str(chat.get("id", ""))
        msg_id = msg.get("message_id")
        data = str(cb.get("data", ""))

        if not self._is_authorized(chat_id):
            await self._answer_cb(cb_id, "Unauthorized")
            return

        if data == "cb:close":
            await self._answer_cb(cb_id)
            if msg_id:
                await self._call_api("deleteMessage", {"chat_id": chat_id, "message_id": msg_id})
            return

        if data.startswith("cb:scope:"):
            req_scope = data.split(":", 2)[2]
            if req_scope == "ALL":
                self._selected_scope = "ALL"
            else:
                matched = next((k for k in self.workers if k.startswith(req_scope)), "ALL")
                self._selected_scope = matched
            await self.refresh_dashboard(force=True)
            await self._answer_cb(cb_id, f"Scope: {self._selected_scope}")
            return

        targets = self._scoped_workers()
        scope_label = self._selected_scope if len(self.workers) > 1 else "default"

        if data == "cb:refresh":
            await self.refresh_dashboard(force=True)
            await self._answer_cb(cb_id, "Updated")
            return

        if data == "cb:now":
            for w in targets:
                w.trigger_now()
            await self.refresh_dashboard(force=True)
            await self._answer_cb(cb_id, f"Try Now ({scope_label})")
            return

        if data == "cb:pause":
            for w in targets:
                w.pause()
            await self.refresh_dashboard(force=True)
            await self._answer_cb(cb_id, f"Paused ({scope_label})")
            return

        if data == "cb:resume":
            for w in targets:
                w.resume()
            await asyncio.sleep(0.1)
            await self.refresh_dashboard(force=True)
            await self._answer_cb(cb_id, f"Resumed ({scope_label})")
            return

        if data.startswith("cb:mode:"):
            mode_str = data.split(":", 2)[2]
            mode = parse_speed_mode(mode_str)
            for w in targets:
                w.set_speed_mode(mode)
            await self.refresh_dashboard(force=True)
            await self._answer_cb(cb_id, f"Mode: {mode.value} ({scope_label})")
            return

        if data == "cb:unlock":
            cleared = 0
            if self.state_store:
                for w in targets:
                    if self.state_store.clear_lock(w.cfg.name, w.cfg.display_name):
                        cleared += 1
            await self._answer_cb(cb_id, f"Unlocked {cleared} lock(s)")
            return

        if data == "cb:quota":
            await self._answer_cb(cb_id, "Loading quota...")
            text = await self._render_quota_report(targets)
            await self.send_message(text, silent=True, reply_markup=_close_keyboard(), chat_id=chat_id)
            return

        if data == "cb:instances":
            await self._answer_cb(cb_id, "Loading instances...")
            text = await self._render_instances_report(targets)
            await self.send_message(text, silent=True, reply_markup=_close_keyboard(), chat_id=chat_id)
            return

        if data == "cb:logs":
            await self._answer_cb(cb_id)
            text = self._render_logs_report(15)
            await self.send_message(text, silent=True, reply_markup=_close_keyboard(), chat_id=chat_id)
            return

        await self._answer_cb(cb_id)

    def _resolve_targets(self, profile_arg: Optional[str]) -> List[CatcherWorker]:
        if not profile_arg:
            return self._scoped_workers()
        if profile_arg.lower() == "all":
            return list(self.workers.values())
        w = self.workers.get(profile_arg)
        return [w] if w else []

    @staticmethod
    def _render_help_text() -> str:
        return (
            "<b>COMMANDS</b>\n\n"
            "<code>/status</code> - Bang trang thai va nut dieu khien\n"
            "<code>/now [profile|all]</code> - Thu san ngay lap tuc\n"
            "<code>/pause [profile|all]</code> - Tam dung san\n"
            "<code>/resume [profile|all]</code> - Tiep tuc hoac khoi dong lai\n"
            "<code>/mode &lt;turbo|adaptive|balanced|safe&gt; [profile]</code> - Doi che do toc do\n"
            "<code>/interval &lt;min&gt; &lt;max&gt; [profile]</code> - Doi chu ky giay\n"
            "<code>/shape &lt;ocpu&gt; &lt;ram_gb&gt; [fb] [profile]</code> - Doi OCPU/RAM (vd: <code>/shape 2 12 1:6</code>)\n"
            "<code>/name &lt;ten_may&gt; [profile]</code> - Doi DISPLAY_NAME de san may moi\n"
            "<code>/tier &lt;free_new|payg_free_guard|unlimited&gt; [profile]</code> - Doi goi Quota Guard\n"
            "<code>/unlock [profile|all]</code> - Xoa khoa .caught.lock\n"
            "<code>/quota [profile|all]</code> - Kiem tra han muc tai khoan OCI\n"
            "<code>/instances [profile|all]</code> - Xem danh sach VPS va IP tren OCI\n"
            "<code>/log [so_dong]</code> - Xem log gan nhat\n"
            "<code>/tz [vn|sg|utc|+7|Asia/Ho_Chi_Minh]</code> - Xem / doi mui gio hien thi\n"
            "<code>/stopbot</code> - Tat hoan toan tien trinh"
        )

    @staticmethod
    def _render_logs_report(count: int = 15) -> str:
        recent = get_recent_logs(count)
        body = "\n".join(recent) if recent else "(No logs)"
        if len(body) > 3500:
            body = body[-3500:]
        return f"<b>RECENT LOGS ({len(recent)}, {timeutil.offset_label()})</b>\n<pre>{_esc(body)}</pre>"

    async def _render_quota_report(self, targets: List[CatcherWorker]) -> str:
        lines = ["<b>OCI QUOTA</b>", ""]
        for w in targets:
            try:
                snap = await w.fetch_live_snapshot(include_ips=False)
                lim = QuotaLimits.for_tier(w.cfg.account_tier)
                free_storage = max(0, lim.max_total_storage_gb - snap.used_storage_gb)
                rows = [
                    f"Account : {snap.tenancy_name} ({snap.region})",
                    f"Tier    : {w.cfg.account_tier.value}",
                    f"ARM A1  : {snap.active_a1_ocpus:g}/{lim.max_a1_ocpus:g} OCPU | {snap.active_a1_memory_gb:g}/{lim.max_a1_memory_gb:g} GB",
                    f"AMD E2  : {snap.active_e2_micro_count}/{lim.max_e2_micro_instances}",
                    f"Storage : {snap.used_storage_gb}/{lim.max_total_storage_gb} GB (free {free_storage} GB)",
                ]
                lines.append(f"<b>[{_esc(w.cfg.name)}]</b>")
                lines.append("<pre>" + _esc("\n".join(rows)) + "</pre>")
            except Exception as exc:
                lines.append(f"<b>[{_esc(w.cfg.name)}]</b> Error: <code>{_esc(str(exc)[:140])}</code>")
        return "\n".join(lines).rstrip()

    async def _render_instances_report(self, targets: List[CatcherWorker]) -> str:
        lines = ["<b>OCI INSTANCES</b>", ""]
        for w in targets:
            try:
                snap = await w.fetch_live_snapshot(include_ips=True)
                lines.append(f"<b>[{_esc(w.cfg.name)}]</b> <code>{_esc(snap.tenancy_name)}</code> ({len(snap.instances)})")
                if not snap.instances:
                    lines.append("<pre>None</pre>")
                else:
                    rows = []
                    for inst in snap.instances:
                        short_shape = inst.shape.replace("VM.Standard.", "")
                        ip_part = f" | {inst.public_ip}" if inst.public_ip else ""
                        rows.append(
                            f"{inst.display_name} | {short_shape} {inst.ocpus:g}C/{inst.memory_gb:g}G | {inst.lifecycle_state}{ip_part}"
                        )
                    lines.append("<pre>" + _esc("\n".join(rows)) + "</pre>")
            except Exception as exc:
                lines.append(f"<b>[{_esc(w.cfg.name)}]</b> Error: <code>{_esc(str(exc)[:140])}</code>")
        return "\n".join(lines).rstrip()

    async def _dispatch_command(self, raw_text: str, reply_chat_id: Optional[str] = None) -> None:
        parts = raw_text.split()
        cmd = parts[0].split("@")[0].lower()
        args = parts[1:]

        async def _reply(text: str, with_close: bool = True) -> None:
            kb = _close_keyboard() if with_close else None
            await self.send_message(text, silent=True, reply_markup=kb, chat_id=reply_chat_id)

        if cmd in ("/start", "/help"):
            await _reply(self._render_help_text())

        elif cmd in ("/status", "/panel"):
            new_text = self.render_dashboard()
            new_id = await self.send_message(
                new_text,
                silent=True,
                reply_markup=self._build_dashboard_keyboard(),
                chat_id=reply_chat_id,
            )
            if new_id and (not reply_chat_id or reply_chat_id == self.cfg.primary_chat_id):
                self._dashboard_msg_id = new_id
                self._last_dashboard_text = new_text

        elif cmd == "/now":
            targets = self._resolve_targets(args[0] if args else None)
            if not targets:
                await _reply("Profile khong ton tai.")
                return
            for w in targets:
                w.trigger_now()
            await self.refresh_dashboard(force=True)
            await _reply("Try Now: " + ", ".join(f"<code>{_esc(w.cfg.name)}</code>" for w in targets))

        elif cmd == "/pause":
            targets = self._resolve_targets(args[0] if args else None)
            if not targets:
                await _reply("Profile khong ton tai.")
                return
            for w in targets:
                w.pause()
            await self.refresh_dashboard(force=True)
            await _reply("Paused: " + ", ".join(f"<code>{_esc(w.cfg.name)}</code>" for w in targets))

        elif cmd == "/resume":
            targets = self._resolve_targets(args[0] if args else None)
            if not targets:
                await _reply("Profile khong ton tai.")
                return
            for w in targets:
                w.resume()
            await asyncio.sleep(0.1)
            await self.refresh_dashboard(force=True)
            await _reply("Resumed: " + ", ".join(f"<code>{_esc(w.cfg.name)}</code>" for w in targets))

        elif cmd == "/mode":
            if not args:
                await _reply("Cu phap: <code>/mode &lt;turbo|adaptive|balanced|safe&gt; [profile]</code>")
                return
            try:
                mode = parse_speed_mode(args[0])
                targets = self._resolve_targets(args[1] if len(args) >= 2 else None)
                if not targets:
                    await _reply("Profile khong ton tai.")
                    return
                for w in targets:
                    w.set_speed_mode(mode)
                await self.refresh_dashboard(force=True)
                min_s, max_s, step_s = mode.preset_bounds()
                await _reply(
                    f"Mode: <code>{mode.value}</code> (<code>{min_s:g}s-{max_s:g}s</code>, step <code>{step_s:g}s</code>)"
                )
            except ConfigError as exc:
                await _reply(f"Loi: <code>{_esc(exc)}</code>")

        elif cmd == "/interval":
            if len(args) < 2:
                await _reply("Cu phap: <code>/interval &lt;min_s&gt; &lt;max_s&gt; [profile]</code>")
                return
            try:
                min_s = float(args[0])
                max_s = float(args[1])
                targets = self._resolve_targets(args[2] if len(args) >= 3 else None)
                if not targets:
                    await _reply("Profile khong ton tai.")
                    return
                for w in targets:
                    w.set_interval(min_s, max_s)
                await self.refresh_dashboard(force=True)
                await _reply(f"Interval: <code>{min_s:g}s - {max_s:g}s</code>")
            except ValueError as exc:
                await _reply(f"Loi gia tri: <code>{_esc(exc)}</code>")

        elif cmd == "/shape":
            if len(args) < 2:
                await _reply("Cu phap: <code>/shape &lt;ocpus&gt; &lt;ram_gb&gt; [fallback] [profile]</code>")
                return
            try:
                ocpus = float(args[0])
                mem = float(args[1])
                fb_raw: Optional[str] = None
                prof_arg: Optional[str] = None
                if len(args) >= 3:
                    if ":" in args[2]:
                        fb_raw = args[2]
                        prof_arg = args[3] if len(args) >= 4 else None
                    else:
                        prof_arg = args[2]
                targets = self._resolve_targets(prof_arg)
                if not targets:
                    await _reply("Profile khong ton tai.")
                    return
                updated = []
                for w in targets:
                    spec = w.set_shape(ocpus, mem, fallback_raw=fb_raw)
                    updated.append(f"{w.cfg.name}: {spec.compact_label()}")
                await self.refresh_dashboard(force=True)
                await _reply("Updated shape:\n<pre>" + _esc("\n".join(updated)) + "</pre>")
            except (ValueError, ConfigError) as exc:
                await _reply(f"Quota Guard / Loi: <code>{_esc(exc)}</code>")

        elif cmd == "/name":
            if not args:
                await _reply("Cu phap: <code>/name &lt;ten_may_moi&gt; [profile]</code>")
                return
            try:
                new_name = args[0]
                targets = self._resolve_targets(args[1] if len(args) >= 2 else None)
                if not targets:
                    await _reply("Profile khong ton tai.")
                    return
                if len(targets) > 1:
                    for idx, w in enumerate(targets, start=1):
                        w.set_display_name(f"{new_name}-{idx}")
                else:
                    targets[0].set_display_name(new_name)
                await self.refresh_dashboard(force=True)
                await _reply(
                    "Updated DISPLAY_NAME: "
                    + ", ".join(f"<code>{_esc(w.cfg.display_name)}</code>" for w in targets)
                )
            except ConfigError as exc:
                await _reply(f"Loi: <code>{_esc(exc)}</code>")

        elif cmd == "/tier":
            if not args:
                await _reply("Cu phap: <code>/tier &lt;free_new|payg_free_guard|unlimited&gt; [profile]</code>")
                return
            try:
                tier = parse_tier(args[0])
                targets = self._resolve_targets(args[1] if len(args) >= 2 else None)
                if not targets:
                    await _reply("Profile khong ton tai.")
                    return
                for w in targets:
                    w.set_account_tier(tier)
                await _reply(f"Tier: <code>{tier.value}</code>")
            except ConfigError as exc:
                await _reply(f"Loi: <code>{_esc(exc)}</code>")

        elif cmd == "/unlock":
            targets = self._resolve_targets(args[0] if args else None)
            if not targets:
                await _reply("Profile khong ton tai.")
                return
            cleared = []
            if self.state_store:
                for w in targets:
                    if self.state_store.clear_lock(w.cfg.name, w.cfg.display_name):
                        cleared.append(f"{w.cfg.name} ({w.cfg.display_name})")
            if cleared:
                await _reply("Unlocked: <code>" + _esc(", ".join(cleared)) + "</code>")
            else:
                await _reply("Khong co file .caught.lock nao can mo.")

        elif cmd == "/quota":
            targets = self._resolve_targets(args[0] if args else None)
            if not targets:
                await _reply("Profile khong ton tai.")
                return
            await _reply(await self._render_quota_report(targets))

        elif cmd == "/instances":
            targets = self._resolve_targets(args[0] if args else None)
            if not targets:
                await _reply("Profile khong ton tai.")
                return
            await _reply(await self._render_instances_report(targets))

        elif cmd == "/log":
            count = 15
            if args:
                try:
                    count = max(5, min(50, int(args[0])))
                except ValueError:
                    pass
            await _reply(self._render_logs_report(count))

        elif cmd == "/tz":
            if not args:
                await _reply(
                    f"Timezone: <code>{_esc(timeutil.get_timezone_name())}</code> "
                    f"(<code>{timeutil.offset_label()}</code>)\n"
                    f"Now: <code>{timeutil.fmt_full()}</code>\n"
                    "Doi: <code>/tz vn</code> | <code>/tz sg</code> | <code>/tz utc</code> | <code>/tz +7</code>"
                )
                return
            try:
                new_tz = timeutil.set_timezone(" ".join(args))
            except ValueError as exc:
                await _reply(f"Loi: <code>{_esc(exc)}</code>")
                return
            saved = persist_timezone(self._config_path, new_tz)
            await self.refresh_dashboard(force=True)
            await _reply(
                f"Timezone: <code>{_esc(new_tz)}</code> (<code>{timeutil.offset_label()}</code>)\n"
                f"Now: <code>{timeutil.fmt_full()}</code>"
                + ("" if saved else "\n(Chi ap dung tam thoi, khong ghi duoc file cau hinh)")
            )

        elif cmd == "/stopbot":
            await _reply("Dang tat tien trinh OCI Catcher...", with_close=False)
            for w in self.workers.values():
                w.stop()
            if self._shutdown_callback:
                self._shutdown_callback()

        else:
            await _reply("Lenh khong hop le. Go <code>/help</code> de xem danh sach lenh.")
