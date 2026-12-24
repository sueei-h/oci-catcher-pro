"""Two-way Interactive Telegram Bot & Zero-Spam Live Dashboard Controller.

Uses the official Telegram Bot HTTP API directly via `requests.Session` (in worker threads)
for maximum stability, zero dependency version conflicts on Python 3.10–3.14+, and clean HTML formatting.
"""

from __future__ import annotations

import asyncio
import datetime
import html
import logging
import time
from typing import Any, Dict, List, Optional

import requests

from oci_catcher.catcher import CatcherWorker
from oci_catcher.config import ConfigError, TelegramConfig
from oci_catcher.log_utils import get_recent_logs
from oci_catcher.models import CaughtInstance, ClassifiedError, WorkerStats
from oci_catcher.oci_service import ResolvedLaunchPlan

logger = logging.getLogger("oci_catcher.telegram")


def _format_duration(seconds: float) -> str:
    sec = max(0, int(seconds))
    days, rem = divmod(sec, 86400)
    hours, rem = divmod(rem, 3600)
    mins, secs = divmod(rem, 60)
    if days > 0:
        return f"{days}d {hours:02d}h {mins:02d}m"
    return f"{hours:02d}:{mins:02d}:{secs:02d}"


def _esc(text: Any) -> str:
    return html.escape(str(text) if text is not None else "")


class TelegramController:
    """Manages silent Live Dashboard message editing, high-priority push alerts, and `/command` polling."""

    def __init__(self, config: TelegramConfig, workers: List[CatcherWorker]) -> None:
        self.cfg = config
        self.workers: Dict[str, CatcherWorker] = {w.cfg.name: w for w in workers}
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

    def _post_sync(self, method: str, payload: Dict[str, Any], timeout: float = 20.0) -> Optional[Dict[str, Any]]:
        if not self.enabled:
            return None
        try:
            resp = self._session.post(self._api_url(method), json=payload, timeout=timeout)
            data = resp.json()
            if not data.get("ok"):
                desc = data.get("description", "")
                if "message is not modified" not in desc.lower():
                    logger.debug("Telegram API (%s) warning: %s", method, desc)
                return None
            return data.get("result")
        except Exception as exc:
            logger.debug("Telegram connection error (%s): %s", method, exc)
            return None

    async def _call_api(self, method: str, payload: Dict[str, Any], timeout: float = 20.0) -> Optional[Dict[str, Any]]:
        return await asyncio.to_thread(self._post_sync, method, payload, timeout)

    async def send_alert(self, html_text: str, silent: bool = False, pin: bool = False) -> Optional[int]:
        """Send a new Telegram message (audible by default for Caught / Fatal events)."""
        if not self.enabled:
            return None
        res = await self._call_api(
            "sendMessage",
            {
                "chat_id": self.cfg.chat_id,
                "text": html_text,
                "parse_mode": "HTML",
                "disable_web_page_preview": True,
                "disable_notification": silent,
            },
        )
        msg_id = res.get("message_id") if isinstance(res, dict) else None
        if pin and msg_id:
            await self._call_api(
                "pinChatMessage",
                {
                    "chat_id": self.cfg.chat_id,
                    "message_id": msg_id,
                    "disable_notification": True,
                },
            )
        return msg_id

    # ── Lifecycle & Background Loops ──────────────────────────────────────────

    async def start(self) -> None:
        if not self.enabled:
            logger.info("Telegram Bot chưa cấu hình — chỉ ghi log tại VPS.")
            return

        self._running = True
        # Register Bot command menu on Telegram client UI
        await self._call_api(
            "setMyCommands",
            {
                "commands": [
                    {"command": "status", "description": "Xem bảng trạng thái săn trực tiếp"},
                    {"command": "pause", "description": "Tạm dừng săn (/pause [profile])"},
                    {"command": "resume", "description": "Tiếp tục săn (/resume [profile])"},
                    {"command": "interval", "description": "Đổi chu kỳ giây (/interval 60 120 [profile])"},
                    {"command": "shape", "description": "Đổi OCPU & RAM (/shape 2 12 [profile])"},
                    {"command": "log", "description": "Xem 15 dòng log mới nhất trên VPS"},
                    {"command": "help", "description": "Hướng dẫn các lệnh điều khiển"},
                ]
            },
        )

        # Create & pin initial silent Live Dashboard message
        initial_text = self.render_dashboard()
        self._dashboard_msg_id = await self.send_alert(initial_text, silent=True, pin=True)
        self._last_dashboard_text = initial_text

        self._tasks.append(asyncio.create_task(self._dashboard_refresh_loop()))
        if self.cfg.interactive_commands:
            self._tasks.append(asyncio.create_task(self._command_polling_loop()))

    async def stop(self) -> None:
        self._running = False
        # Final dashboard refresh before exiting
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
        if not self.enabled or not self._dashboard_msg_id:
            return
        text = self.render_dashboard()
        if not force and text == self._last_dashboard_text:
            return
        self._last_dashboard_text = text
        await self._call_api(
            "editMessageText",
            {
                "chat_id": self.cfg.chat_id,
                "message_id": self._dashboard_msg_id,
                "text": text,
                "parse_mode": "HTML",
                "disable_web_page_preview": True,
            },
        )

    def render_dashboard(self) -> str:
        uptime = _format_duration(time.monotonic() - self._started_at)
        now_utc = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")

        status_icons = {
            "INITIALIZING": "⏳",
            "RUNNING": "🟢",
            "PAUSED": "⏸️",
            "COOLDOWN_429": "🟠",
            "CAUGHT": "🎉",
            "STOPPED_FATAL": "🔴",
        }

        lines = [
            "🛰️ <b>OCI CATCHER PRO — LIVE DASHBOARD</b>",
            f"⏱️ Uptime: <code>{uptime}</code> | 🕒 <code>{now_utc}</code>",
            "────────────────────────",
        ]

        for name, worker in self.workers.items():
            st = worker.stats
            icon = status_icons.get(st.status, "🔹")
            lines.append(f"{icon} <b>Profile:</b> <code>{_esc(name)}</code> — <b>{_esc(st.status)}</b>")
            if st.tenancy_name or st.region:
                lines.append(f"  ├ ☁️ Tenancy: <code>{_esc(st.tenancy_name)}</code> (<code>{_esc(st.region)}</code>)")
            lines.append(f"  ├ 🖥️ Máy: <code>{_esc(st.display_name)}</code> | <code>{_esc(st.current_shape)}</code>")
            lines.append(
                f"  ├ 🔄 Lần thử: <b>{st.attempts}</b> "
                f"(Cap: <code>{st.capacity_errors}</code> | 429: <code>{st.throttle_429_errors}</code> | Net: <code>{st.network_errors}</code>)"
            )
            lines.append(
                f"  ├ ⏲️ Nhịp săn: <code>{worker.cfg.retry_min_seconds:g}s–{worker.cfg.retry_max_seconds:g}s</code> "
                f"(chờ kế: <code>{st.next_wait_seconds:g}s</code>)"
            )
            if st.caught:
                lines.append(f"  └ 🎯 <b>IP:</b> <code>{_esc(st.caught.public_ip or 'Xem Console')}</code>")
            else:
                short_err = st.last_error[:90] + ("…" if len(st.last_error) > 90 else "")
                lines.append(f"  └ 📡 Gần nhất: <code>{_esc(short_err)}</code>")
            lines.append("")

        lines.append("💡 <i>Gõ /help để điều khiển trực tiếp từ Telegram.</i>")
        return "\n".join(lines)

    # ── EventCallbacks Implementation ─────────────────────────────────────────

    async def on_worker_started(self, stats: WorkerStats, plan: ResolvedLaunchPlan) -> None:
        await self.refresh_dashboard(force=True)

    async def on_instance_caught(self, caught: CaughtInstance, lock_path: str) -> None:
        await self.refresh_dashboard(force=True)
        ip_display = caught.public_ip or "Đang cấp phát (xem trên OCI Console)"
        ssh_hint = (
            f"<code>ssh -i ~/.ssh/your_private_key ubuntu@{_esc(caught.public_ip)}</code>"
            if caught.public_ip
            else "<i>Đợi vài giây rồi lấy Public IP trên OCI Console</i>"
        )
        alert = (
            "🎉🎉 <b>SĂN THÀNH CÔNG VPS ORACLE CLOUD!</b> 🎉🎉\n"
            "━━━━━━━━━━━━━━━━━━━━━━━━\n"
            f"👤 <b>Profile:</b> <code>{_esc(caught.profile_name)}</code>\n"
            f"🖥️ <b>Tên máy:</b> <code>{_esc(caught.display_name)}</code>\n"
            f"⚙️ <b>Cấu hình:</b> <code>{_esc(caught.shape_label)}</code>\n"
            f"🌍 <b>Region / AD:</b> <code>{_esc(caught.region)}</code> | <code>{_esc(caught.availability_domain)}</code>\n"
            f"🌐 <b>Public IP:</b> <code>{_esc(ip_display)}</code>\n"
            f"🏠 <b>Private IP:</b> <code>{_esc(caught.private_ip or '—')}</code>\n"
            f"🆔 <b>OCID:</b> <code>{_esc(caught.instance_id)}</code>\n"
            f"🔄 <b>Tổng số lần thử:</b> <b>{caught.attempts}</b> (trong <code>{_format_duration(caught.elapsed_seconds)}</code>)\n"
            "━━━━━━━━━━━━━━━━━━━━━━━━\n"
            f"🔑 <b>Lệnh SSH mẫu:</b>\n{ssh_hint}\n\n"
            f"🔗 <a href=\"{_esc(caught.console_url)}\">Mở trong Oracle Cloud Console</a>\n"
            "🛡️ <i>Đã khóa trạng thái an toàn (.caught.lock) — cam kết tuyệt đối không tạo trùng máy thứ 2!</i>"
        )
        # Audible notification!
        await self.send_alert(alert, silent=False)

    async def on_worker_fatal(self, stats: WorkerStats, error: ClassifiedError) -> None:
        await self.refresh_dashboard(force=True)
        hint_block = f"\n💡 <b>Cách xử lý:</b>\n{_esc(error.hint)}\n" if error.hint else ""
        alert = (
            "🚨 <b>CẢNH BÁO: DỪNG SĂN DO LỖI CẤU HÌNH / HẠN MỨC</b>\n"
            "━━━━━━━━━━━━━━━━━━━━━━━━\n"
            f"👤 <b>Profile:</b> <code>{_esc(stats.profile_name)}</code> (<code>{_esc(stats.display_name)}</code>)\n"
            f"❌ <b>Mã lỗi:</b> <code>{_esc(error.short_line())}</code>\n"
            f"{hint_block}"
            "🛑 <i>Worker này đã dừng chủ động để bảo vệ tài khoản OCI không bị spam lỗi.</i>"
        )
        await self.send_alert(alert, silent=False)

    # ── Two-Way Interactive Command Polling ───────────────────────────────────

    async def _command_polling_loop(self) -> None:
        # Flush stale updates queued while bot was offline
        init = await self._call_api("getUpdates", {"offset": -1, "timeout": 1}, timeout=10.0)
        if isinstance(init, list) and init:
            self._last_update_id = int(init[-1]["update_id"]) + 1

        while self._running:
            updates = await self._call_api(
                "getUpdates",
                {
                    "offset": self._last_update_id,
                    "timeout": 15,
                    "allowed_updates": ["message"],
                },
                timeout=25.0,
            )
            if not isinstance(updates, list):
                await asyncio.sleep(3)
                continue

            for upd in updates:
                self._last_update_id = max(self._last_update_id, int(upd.get("update_id", 0)) + 1)
                msg = upd.get("message") or {}
                chat = msg.get("chat") or {}
                sender_chat_id = str(chat.get("id", ""))

                # Strict authorization check: ONLY accept commands from the configured owner CHAT_ID!
                if sender_chat_id != str(self.cfg.chat_id).strip():
                    logger.warning("Từ chối lệnh Telegram trái phép từ chat_id=%s", sender_chat_id)
                    continue

                text = (msg.get("text") or "").strip()
                if text.startswith("/"):
                    await self._dispatch_command(text)

    def _resolve_targets(self, profile_arg: Optional[str]) -> List[CatcherWorker]:
        if not profile_arg or profile_arg.lower() == "all":
            return list(self.workers.values())
        w = self.workers.get(profile_arg)
        return [w] if w else []

    async def _dispatch_command(self, raw_text: str) -> None:
        parts = raw_text.split()
        cmd = parts[0].split("@")[0].lower()
        args = parts[1:]

        if cmd in ("/start", "/help"):
            help_msg = (
                "🤖 <b>TRUNG TÂM ĐIỀU KHIỂN OCI CATCHER PRO</b>\n\n"
                "• <code>/status</code> — Xem & làm mới bảng trạng thái săn\n"
                "• <code>/pause [profile]</code> — Tạm dừng săn (mặc định tất cả)\n"
                "• <code>/resume [profile]</code> — Tiếp tục săn ngay lập tức\n"
                "• <code>/interval &lt;min&gt; &lt;max&gt; [profile]</code> — Đổi chu kỳ giây nóng (vd: <code>/interval 45 90</code>)\n"
                "• <code>/shape &lt;ocpu&gt; &lt;ram_gb&gt; [profile]</code> — Đổi cấu hình máy nóng có kiểm tra Quota Guard (vd: <code>/shape 2 12</code> hoặc <code>/shape 1 6</code>)\n"
                "• <code>/log [số_dòng]</code> — Xem nhật ký chạy gần nhất trên VPS"
            )
            await self.send_alert(help_msg, silent=True)

        elif cmd == "/status":
            await self.refresh_dashboard(force=True)
            await self.send_alert(self.render_dashboard(), silent=True)

        elif cmd == "/pause":
            targets = self._resolve_targets(args[0] if args else None)
            if not targets:
                await self.send_alert("❌ Không tìm thấy tên profile yêu cầu.", silent=True)
                return
            for w in targets:
                w.pause()
            await self.refresh_dashboard(force=True)
            names = ", ".join(w.cfg.name for w in targets)
            await self.send_alert(f"⏸️ Đã tạm dừng săn cho: <code>{_esc(names)}</code>", silent=True)

        elif cmd == "/resume":
            targets = self._resolve_targets(args[0] if args else None)
            if not targets:
                await self.send_alert("❌ Không tìm thấy tên profile yêu cầu.", silent=True)
                return
            for w in targets:
                w.resume()
            await self.refresh_dashboard(force=True)
            names = ", ".join(w.cfg.name for w in targets)
            await self.send_alert(f"▶️ Đã tiếp tục săn cho: <code>{_esc(names)}</code>", silent=True)

        elif cmd == "/interval":
            if len(args) < 2:
                await self.send_alert("⚠️ Cú pháp: <code>/interval &lt;min_giây&gt; &lt;max_giây&gt; [profile]</code>\nVí dụ: <code>/interval 45 90</code>", silent=True)
                return
            try:
                min_s = float(args[0])
                max_s = float(args[1])
                targets = self._resolve_targets(args[2] if len(args) >= 3 else None)
                if not targets:
                    await self.send_alert("❌ Không tìm thấy tên profile yêu cầu.", silent=True)
                    return
                for w in targets:
                    w.set_interval(min_s, max_s)
                await self.refresh_dashboard(force=True)
                await self.send_alert(
                    f"✅ Đã cập nhật nhịp săn sang <code>{min_s:g}s – {max_s:g}s</code>.",
                    silent=True,
                )
            except ValueError as exc:
                await self.send_alert(f"❌ Lỗi giá trị: <code>{_esc(exc)}</code>", silent=True)

        elif cmd == "/shape":
            if len(args) < 2:
                await self.send_alert("⚠️ Cú pháp: <code>/shape &lt;ocpus&gt; &lt;memory_gb&gt; [profile]</code>\nVí dụ: <code>/shape 1 6</code> hoặc <code>/shape 2 12</code>", silent=True)
                return
            try:
                ocpus = float(args[0])
                mem = float(args[1])
                targets = self._resolve_targets(args[2] if len(args) >= 3 else None)
                if not targets:
                    await self.send_alert("❌ Không tìm thấy tên profile yêu cầu.", silent=True)
                    return
                updated_labels = []
                for w in targets:
                    spec = w.set_shape(ocpus, mem)
                    updated_labels.append(f"{w.cfg.name}: {spec.label()}")
                await self.refresh_dashboard(force=True)
                await self.send_alert(
                    "✅ Đã đổi cấu hình săn nóng:\n<code>" + _esc("\n".join(updated_labels)) + "</code>",
                    silent=True,
                )
            except (ValueError, ConfigError) as exc:
                await self.send_alert(f"🛡️ <b>Quota Guard từ chối:</b>\n<code>{_esc(exc)}</code>", silent=True)

        elif cmd == "/log":
            count = 15
            if args:
                try:
                    count = max(5, min(40, int(args[0])))
                except ValueError:
                    pass
            recent = get_recent_logs(count)
            body = "\n".join(recent) if recent else "(Chưa có log)"
            if len(body) > 3500:
                body = body[-3500:]
            await self.send_alert(f"📜 <b>Log mới nhất trên VPS:</b>\n<pre>{_esc(body)}</pre>", silent=True)

        else:
            await self.send_alert("❓ Lệnh không hợp lệ. Gõ <code>/help</code> để xem danh sách lệnh.", silent=True)
