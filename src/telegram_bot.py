"""Interactive Telegram bot commands (/top, /stats, /hide, /fav) and inline callbacks."""
import html
import logging
import threading
from typing import Optional

import httpx

from .config import Settings
from .database import Database
from .notifier import TelegramNotifier

logger = logging.getLogger(__name__)


_STATUS_CMDS = {
    "/hide": ("HIDDEN", "🙈 تم إخفاء الإعلان <code>{id}</code> وإيقاف تنبيهاته."),
    "/fav": ("FAVOURITE", "❤️ تم حفظ الإعلان <code>{id}</code> في المفضلة."),
    "/visited": ("VISITED", "👀 تم تعليم الإعلان <code>{id}</code> كـ تمت زيارته."),
}


def _format_listing_line(p) -> str:
    deal = " 🔥" if p.below_market else ""
    walk = f"{p.univ_walk_min}m" if p.univ_walk_min is not None else "?"
    return (
        f"• <b>[{p.id}]</b> {p.score}/100{deal} | {p.effective_cost:,.0f} TL | "
        f"{html.escape(p.rooms or '?')} | 🎓 {walk} | {html.escape(p.neighborhood or 'Istanbul')}\n"
        f'  <a href="{html.escape(p.url, quote=True)}">{html.escape(p.title[:55])}</a>'
    )


class TelegramBot:
    def __init__(self, settings: Settings, db: Database, telegram: Optional[TelegramNotifier] = None,
                 http: Optional[httpx.Client] = None):
        self.settings = settings
        self.db = db
        self.telegram = telegram or TelegramNotifier(settings, http=http)
        self.http = http
        self.offset = 0
        self._last_poll_ok = True
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None

    def _authorized_chat(self, chat_id) -> bool:
        expected = str(self.settings.telegram_chat_id or "").strip()
        return bool(expected and str(chat_id) == expected)

    def handle_command(self, text: str) -> str:
        parts = (text or "").strip().split()
        if not parts:
            return ""
        cmd = parts[0].split("@", 1)[0].lower()

        if cmd in ("/start", "/help"):
            return (
                "🤖 <b>Hermes Bot Commands</b>\n"
                "• /top [N] — أفضل العروض النشطة\n"
                "• /deals [N] — عروض أقل من متوسط السوق (BELOW_MARKET)\n"
                "• /stats — إحصائيات قاعدة البيانات\n"
                "• /fav &lt;id&gt; — إضافة للمفضلة\n"
                "• /visited &lt;id&gt; — تعليم كـ تمت زيارته\n"
                "• /hide &lt;id&gt; — إخفاء وإيقاف التنبيهات\n"
                "• /note &lt;id&gt; &lt;text&gt; — حفظ ملاحظة على الإعلان"
            )

        if cmd == "/top":
            limit = 5
            if len(parts) > 1 and parts[1].isdigit():
                limit = max(1, min(10, int(parts[1])))
            top = self.db.active_listings(min_score=0, limit=limit, include_hidden=False)
            if not top:
                return "لا توجد شقق نشطة حالياً."
            lines = [f"🏆 <b>أفضل {len(top)} عروض حالياً:</b>", ""]
            lines.extend(_format_listing_line(p) for p in top)
            return "\n".join(lines)

        if cmd == "/deals":
            limit = 5
            if len(parts) > 1 and parts[1].isdigit():
                limit = max(1, min(10, int(parts[1])))
            deals = [
                p for p in self.db.active_listings(min_score=0, include_hidden=False)
                if p.below_market
            ][:limit]
            if not deals:
                return "لا توجد صفقات أقل من متوسط السوق حالياً."
            lines = [f"🔥 <b>أفضل {len(deals)} صفقات أقل من السوق:</b>", ""]
            lines.extend(_format_listing_line(p) for p in deals)
            return "\n".join(lines)

        if cmd == "/stats":
            s = self.db.statistics()
            return (
                "📊 <b>إحصائيات Hermes</b>\n"
                f"• نشط: <b>{s['active']}</b> (الإجمالي {s['total_tracked']}, أزيلت {s['removed']})\n"
                f"• جديدة (24س): <b>{s['new_recent']}</b> | انخفاضات (24س): <b>{s['price_drops_recent']}</b>\n"
                f"• أعلى تقييم: <b>{s['top_score']}/100</b>\n"
                f"• المتوسط: {s['average_cost']:,} TL | الأدنى: {s['lowest_cost']:,} TL"
            )

        if cmd in _STATUS_CMDS:
            if len(parts) < 2 or not parts[1].isdigit():
                return f"الاستخدام: <code>{cmd} &lt;listing_id&gt;</code>"
            listing_id = int(parts[1])
            listing = self.db.get_listing(listing_id)
            if not listing:
                return f"❌ لم يتم العثور على الإعلان رقم <code>{listing_id}</code>."
            status, tmpl = _STATUS_CMDS[cmd]
            self.db.set_user_status(listing_id, status)
            return tmpl.format(id=listing_id)

        if cmd == "/note":
            note_parts = (text or "").strip().split(maxsplit=2)
            if len(note_parts) < 3 or not note_parts[1].isdigit():
                return "الاستخدام: <code>/note &lt;listing_id&gt; &lt;text&gt;</code>"
            listing_id = int(note_parts[1])
            listing = self.db.get_listing(listing_id)
            if not listing:
                return f"❌ لم يتم العثور على الإعلان رقم <code>{listing_id}</code>."
            self.db.set_user_status(listing_id, listing.user_status or "NONE", note_parts[2])
            return f"📝 تم حفظ الملاحظة للإعلان <code>{listing_id}</code>."

        return "أمر غير معروف. اكتب /help لعرض الأوامر المتاحة."

    def handle_callback(self, data: str) -> str:
        if ":" not in (data or ""):
            return ""
        action, raw_id = data.split(":", 1)
        if not raw_id.isdigit():
            return "Invalid ID"
        listing_id = int(raw_id)
        listing = self.db.get_listing(listing_id)
        if not listing:
            return "Listing not found"
        if action == "fav":
            self.db.set_user_status(listing_id, "FAVOURITE")
            return f"❤️ Saved #{listing_id} as Favourite"
        if action == "hide":
            self.db.set_user_status(listing_id, "HIDDEN")
            return f"🙈 Hidden #{listing_id} (alerts muted)"
        return ""

    def poll_once(self, timeout: int = 10) -> int:
        if not self.telegram.enabled:
            return 0
        url = f"https://api.telegram.org/bot{self.settings.telegram_bot_token}/getUpdates"
        params = {"offset": self.offset, "timeout": timeout,
                  "allowed_updates": '["message","callback_query"]'}
        try:
            if self.http is not None:
                resp = self.http.get(url, params=params, timeout=timeout + 5)
            else:
                with httpx.Client(timeout=timeout + 5) as client:
                    resp = client.get(url, params=params)
        except httpx.HTTPError as e:
            self._last_poll_ok = False
            logger.debug("Telegram getUpdates failed: %s", e)
            return 0
        if resp.status_code != 200:
            self._last_poll_ok = False
            logger.warning("Telegram getUpdates HTTP %s", resp.status_code)
            return 0
        self._last_poll_ok = True

        updates = (resp.json() or {}).get("result") or []
        handled = 0
        for upd in updates:
            self.offset = max(self.offset, int(upd["update_id"]) + 1)
            msg = upd.get("message")
            if msg and self._authorized_chat((msg.get("chat") or {}).get("id")):
                text = msg.get("text") or ""
                if text.startswith("/"):
                    reply = self.handle_command(text)
                    if reply:
                        self.telegram.send(reply)
                        handled += 1
            cb = upd.get("callback_query")
            if cb:
                cb_chat = ((cb.get("message") or {}).get("chat") or {}).get("id") or (cb.get("from") or {}).get("id")
                if self._authorized_chat(cb_chat):
                    answer = self.handle_callback(cb.get("data") or "")
                    self.telegram.answer_callback(cb["id"], answer)
                    handled += 1
        return handled

    def _run_loop(self):
        while not self._stop.is_set():
            self.poll_once(timeout=15)
            if not self._last_poll_ok:
                self._stop.wait(5.0)  # avoid tight CPU/network spin on token or connectivity failure

    def start_background(self) -> Optional[threading.Thread]:
        if not self.telegram.enabled:
            return None
        self._stop.clear()
        self._thread = threading.Thread(target=self._run_loop, name="hermes-telegram-bot", daemon=True)
        self._thread.start()
        logger.info("Telegram bot polling started (/top, /stats, /hide, /fav)")
        return self._thread

    def stop(self):
        self._stop.set()
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=2)
