"""Admin panel inside Telegram (inline keyboards). Access: Telegram IDs listed in ADMIN_IDS only.
Every sensitive action writes an audit log entry."""
from __future__ import annotations

import csv
import io
import logging
import time
from typing import Any, Awaitable, Callable

from ..version import VERSION as __version__
from ..config import Settings
from ..payments.engine import PaymentEngine
from ..payments.states import PaymentStatus as S, label
from ..security.crypto import SecretBox
from ..store.base import DuplicateError, Store
from ..store.models import Intent, User
from ..telegram.client import BotApi
from ..ton.providers import registry
from ..ton.units import format_ton
from . import texts as T
from .keyboards import btn, kb

log = logging.getLogger(__name__)
PAGE = 8
HOME = kb([btn("👥 کاربران", "ad:u"), btn("💳 پرداخت‌ها", "ad:p")],
          [btn("🔌 Providerها و Token", "ad:pr"), btn("⚙️ سیستم", "ad:sys")],
          [btn("📜 Audit Log", "ad:au")])


class AdminPanel:
    def __init__(self, api: BotApi, store: Store, engine: PaymentEngine, settings: Settings, box: SecretBox,
                 *, started_at: float | None = None, backup_runner: Callable[[], Awaitable[str]] | None = None,
                 clock: Callable[[], float] = time.time) -> None:
        self.api = api
        self.store = store
        self.engine = engine
        self.s = settings
        self.box = box
        self.started_at = started_at or time.time()
        self.backup_runner = backup_runner
        self.clock = clock

    def is_admin(self, user_id: int) -> bool:
        return user_id in self.s.admin_ids

    async def send(self, cid: int, text: str, markup: dict[str, Any] | None = None) -> None:
        if len(text) > 4000:
            text = text[:3990] + "\n…"
        await self.api.send_message(cid, text, reply_markup=markup)

    async def deny(self, user: User, cid: int, what: str) -> None:
        await self.store.audit(user.telegram_id, "admin.denied", "admin", None, {"what": what[:64]})
        await self.api.send_message(cid, "دسترسی مجاز نیست.")

    async def open(self, user: User, cid: int) -> None:
        if not self.is_admin(user.telegram_id):
            await self.deny(user, cid, "/admin")
            return
        await self.send(cid, f"🛠 <b>پنل مدیریت</b> · نسخه {__version__}", HOME)

    # ---------------------------------------------------------------- callbacks
    async def on_callback(self, user: User, cid: int, data: str, msg: dict[str, Any]) -> None:
        if not self.is_admin(user.telegram_id):
            await self.deny(user, cid, data)
            return
        p = data.split(":")
        a = p[1] if len(p) > 1 else "home"
        arg = p[2] if len(p) > 2 else ""
        arg2 = p[3] if len(p) > 3 else ""
        uid = user.telegram_id
        if a == "home":
            await self.open(user, cid)
        # users
        elif a == "u":
            await self.send(cid, "👥 <b>مدیریت کاربران</b>", kb(
                [btn("🔎 جستجو (ID یا Username)", "ad:us")],
                [btn("⚠️ مشکوک‌ها", "ad:ul:suspicious"), btn("⛔ مسدودها", "ad:ul:blocked")], [btn("🏠", "ad:home")]))
        elif a == "us":
            await self.store.set_user_state(uid, "ad_search_user")
            await self.send(cid, "Telegram ID یا @username را بفرستید:")
        elif a == "ul":
            users = await self.store.admin_list_users(arg, 0, 20)
            await self.user_list(cid, users, f"کاربران {arg}")
        elif a == "uv":
            await self.user_view(cid, int(arg))
        elif a in ("ub", "ua", "uf"):
            status = {"ub": "blocked", "ua": "active", "uf": "suspicious"}[a]
            target = int(arg)
            if target in self.s.admin_ids and status == "blocked":
                await self.send(cid, "مسدودسازی مدیر مجاز نیست.")
                return
            await self.store.set_user_status(target, status)
            await self.store.audit(uid, f"user.set_status.{status}", "user", arg)
            await self.send(cid, f"وضعیت کاربر <code>{target}</code> → {status}")
            await self.user_view(cid, target)
        elif a == "up":
            items = await self.store.admin_find_payments("user", arg, 20)
            await self.pay_list(cid, items, f"پرداخت‌های کاربر {arg}")
        # payments
        elif a == "p":
            rows = [[btn("🔎 Tracking", "ad:ps:tracking"), btn("🔎 tx_hash", "ad:ps:tx")],
                    [btn("🔎 msg_hash", "ad:ps:msg"), btn("🔎 Telegram ID", "ad:ps:user")]]
            sts = [s for s in S]
            for i in range(0, len(sts), 3):
                rows.append([btn(label(s.value), f"ad:pf:{s.value}:0") for s in sts[i:i + 3]])
            rows.append([btn("همه", "ad:pf:all:0"), btn("🏠", "ad:home")])
            await self.send(cid, "💳 <b>مدیریت پرداخت‌ها</b>\nجستجو یا فیلتر وضعیت:", kb(*rows))
        elif a == "ps":
            await self.store.set_user_state(uid, "ad_search_pay", {"field": arg})
            await self.send(cid, f"مقدار {arg} را بفرستید:")
        elif a == "pf":
            off = int(arg2 or 0)
            items, total = await self.store.admin_list_payments(None if arg == "all" else arg, off, PAGE)
            nav = []
            if off > 0:
                nav.append(btn("◀️ قبلی", f"ad:pf:{arg}:{max(0, off - PAGE)}"))
            if off + PAGE < total:
                nav.append(btn("بعدی ▶️", f"ad:pf:{arg}:{off + PAGE}"))
            await self.pay_list(cid, items, f"{label(arg) if arg != 'all' else 'همه'} ({total})", nav)
        elif a == "pv":
            await self.pay_view(cid, arg)
        elif a == "prc":
            res = await self.engine.recheck_intent(arg, uid)
            await self.send(cid, f"🔁 بررسی مجدد: {res}")
        elif a == "pmr":
            it = await self.store.transition(arg, S.MANUAL_REVIEW.value, "marked for manual review by admin",
                                             f"admin:{uid}")
            await self.store.audit(uid, "payment.mark_review", "payment", arg)
            await self.send(cid, "علامت‌گذاری شد." if it else "تغییر وضعیت ممکن نیست.")
        elif a == "pap":
            await self.send(cid, "⚠️ تأیید دستی فقط برای پرداختی است که تراکنش روی بلاکچین آن تطبیق و ثبت شده است. "
                                 "ادامه؟", kb([btn("✅ بله، تأیید", f"ad:papok:{arg}")]))
        elif a == "papok":
            await self.approve(uid, cid, arg)
        elif a == "prj":
            it = await self.store.transition(arg, S.FAILED.value, f"rejected by admin {uid}", f"admin:{uid}",
                                             expected={S.MANUAL_REVIEW.value})
            await self.store.audit(uid, "payment.reject", "payment", arg)
            await self.send(cid, "رد شد." if it else "فقط پرداخت‌های «بررسی دستی» قابل رد هستند.")
        # providers
        elif a == "pr":
            await self.providers(cid)
        elif a == "prv":
            await self.provider_view(cid, int(arg))
        elif a == "pra":
            await self.send(cid, "نوع Provider:", kb([btn("Toncenter v3 (پیشنهادی)", "ad:prak:toncenter_v3")],
                                                     [btn("TonAPI v2 (فقط کمکی)", "ad:prak:tonapi_v2")]))
        elif a == "prak":
            await self.store.set_user_state(uid, "ad_prov_name", {"kind": arg})
            await self.send(cid, "نام یکتا (حروف/اعداد/-/_) را بفرستید:")
        elif a == "prk":
            await self.store.set_user_state(uid, "ad_prov_key", {"id": int(arg)})
            await self.send(cid, "Token جدید را بفرستید (پیام شما بلافاصله حذف می‌شود). برای حذف Token: <code>-</code>")
        elif a == "prt":
            await self.provider_test(uid, cid, int(arg))
        elif a in ("prp", "prf"):
            await self.store.update_provider(int(arg), role="primary" if a == "prp" else "fallback")
            await self.store.audit(uid, f"provider.role.{'primary' if a == 'prp' else 'fallback'}", "provider", arg)
            await self.bump_providers()
            await self.provider_view(cid, int(arg))
        elif a == "pre":
            row = await self.store.get_provider(int(arg))
            if row:
                await self.store.update_provider(row.id, enabled=not row.enabled)
                await self.store.audit(uid, "provider.toggle", "provider", arg, {"enabled": not row.enabled})
                await self.bump_providers()
                await self.provider_view(cid, row.id)
        elif a == "prd":
            await self.send(cid, "حذف این Provider؟", kb([btn("🗑 بله", f"ad:prdok:{arg}")]))
        elif a == "prdok":
            await self.store.delete_provider(int(arg))
            await self.store.audit(uid, "provider.delete", "provider", arg)
            await self.bump_providers()
            await self.send(cid, "حذف شد.")
        # system
        elif a == "sys":
            await self.system(cid)
        elif a == "sl":
            ev = await self.store.list_system_events(20)
            lines = ["📜 <b>آخرین رویدادهای خطا/هشدار</b>"] + [
                f"{T.ts(x['at'])} [{x['level']}] {T.e(x['source'])}: {T.e(str(x['message'])[:200])}" for x in ev]
            await self.send(cid, "\n".join(lines) if ev else "رویدادی ثبت نشده است.")
        elif a == "sq":
            jobs = await self.store.admin_list_jobs(15)
            lines = ["🔁 <b>صف Retry / کارهای در انتظار</b>"] + [
                f"#{j.id} {j.kind}({T.e(j.ref)}) · {j.status} · تلاش {j.attempts} · بعدی {T.ts(j.next_run_at)}"
                + (f"\n   {T.e((j.last_error or '')[:120])}" if j.last_error else "") for j in jobs]
            await self.send(cid, "\n".join(lines) if jobs else "صف خالی است.")
        elif a == "sn":
            ns = await self.store.admin_failed_notifications(15)
            lines = ["📨 <b>اعلان‌های ناموفق</b>"] + [
                f"{n.kind} → <code>{n.user_id}</code> · {n.status} · {T.e((n.last_error or '')[:100])}" for n in ns]
            await self.send(cid, "\n".join(lines) if ns else "اعلان ناموفقی نیست.")
        elif a == "se":
            await self.export(uid, cid)
        elif a == "sb":
            await self.backup(uid, cid)
        elif a == "spr":
            await self.bump_providers()
            await self.send(cid, "درخواست بازخوانی Providerها ثبت شد (Worker ظرف چند ثانیه اعمال می‌کند).")
        elif a == "au":
            rows = await self.store.list_audit(20)
            lines = ["📜 <b>Audit Log</b>"] + [
                f"{T.ts(r['at'])} · <code>{r['actor']}</code> · {T.e(r['action'])} · {T.e(r['target_type'])}:"
                f"{T.e(r['target_id'])}" for r in rows]
            await self.send(cid, "\n".join(lines))

    # ---------------------------------------------------------------- text input
    async def on_text(self, user: User, cid: int, text: str, state: str, data: dict[str, Any],
                      m: dict[str, Any]) -> None:
        if not self.is_admin(user.telegram_id):
            await self.store.set_user_state(user.telegram_id, None)
            return
        uid = user.telegram_id
        await self.store.set_user_state(uid, None)
        if state == "ad_search_user":
            await self.user_list(cid, await self.store.admin_search_users(text), "نتیجهٔ جستجو")
        elif state == "ad_search_pay":
            await self.pay_list(cid, await self.store.admin_find_payments(data.get("field", ""), text), "نتیجهٔ جستجو")
        elif state == "ad_prov_name":
            await self.store.set_user_state(uid, "ad_prov_url", {"kind": data["kind"], "name": text.strip()})
            await self.send(cid, f"آدرس پایه (https) را بفرستید یا <code>-</code> برای پیش‌فرض "
                                 f"({registry.DEFAULT_URLS.get(data['kind'], '')}):")
        elif state == "ad_prov_url":
            await self.store.set_user_state(uid, "ad_prov_newkey", {**data, "url": None if text.strip() == "-" else text.strip()})
            await self.send(cid, "API Token را بفرستید (پیام بلافاصله حذف می‌شود) یا <code>-</code> برای بدون Token:")
        elif state == "ad_prov_newkey":
            await self.api.delete_message(cid, int(m["message_id"]))
            key = None if text.strip() == "-" else text.strip()
            try:
                row = await registry.add_provider(self.store, self.box, name=data["name"], kind=data["kind"],
                                                  base_url=data.get("url"), api_key=key)
            except (ValueError, DuplicateError) as exc:
                await self.send(cid, f"❌ {T.e(exc)}")
                return
            await self.store.audit(uid, "provider.add", "provider", str(row.id), {"name": row.name, "kind": row.kind})
            await self.bump_providers()
            await self.provider_view(cid, row.id)
        elif state == "ad_prov_key":
            await self.api.delete_message(cid, int(m["message_id"]))
            row = await self.store.get_provider(int(data["id"]))
            if row is None:
                await self.send(cid, "Provider یافت نشد.")
                return
            key = None if text.strip() == "-" else text.strip()
            await registry.set_provider_key(self.store, self.box, row, key)
            await self.store.audit(uid, "provider.set_token", "provider", str(row.id), {"removed": key is None})
            await self.bump_providers()
            await self.send(cid, "✅ Token ذخیره شد (رمزنگاری‌شده). پیام حاوی Token حذف شد.")

    # ---------------------------------------------------------------- views
    async def user_list(self, cid: int, users: list[User], title: str) -> None:
        if not users:
            await self.send(cid, "کاربری یافت نشد.")
            return
        rows = [[btn(f"{u.telegram_id} {('@' + u.username) if u.username else ''} [{u.status}]", f"ad:uv:{u.telegram_id}")]
                for u in users[:20]]
        await self.send(cid, f"<b>{T.e(title)}</b>", kb(*rows))

    async def user_view(self, cid: int, tg_id: int) -> None:
        u = await self.store.get_user(tg_id)
        if u is None:
            await self.send(cid, "یافت نشد.")
            return
        ws = await self.store.list_wallets(tg_id, include_removed=True)
        obs = await self.store.list_wallet_observations(tg_id)
        pays = await self.store.list_user_payments(tg_id, 5)
        lines = [f"👤 <b>{T.e(u.tg_name)}</b>", f"Telegram ID: <code>{u.telegram_id}</code>",
                 f"نام نمایشی: {T.e(u.display_name or '—')} (انتخابی)", f"ثبت‌نام: {T.ts(u.registered_at)}",
                 f"وضعیت: {u.status} · ربات بلاک شده: {'بله' if u.bot_blocked else 'خیر'}",
                 f"قوانین: {T.ts(u.terms_accepted_at) if u.terms_accepted_at else 'پذیرفته‌نشده'}", "", "<b>کیف پول‌ها:</b>"]
        lines += [T.wallet_line(w) for w in ws] or ["—"]
        if obs:
            lines.append("<b>کیف پول‌های مشاهده‌شده در Widget:</b>")
            lines += sorted({f"• <code>{T.e(T.friendly(o['address_raw'], False))}</code>" for o in obs})
        lines.append("<b>آخرین پرداخت‌ها:</b>")
        lines += [f"• {T.intent_short(x)}" for x in pays] or ["—"]
        await self.send(cid, "\n".join(lines), kb(
            [btn("⛔ مسدود", f"ad:ub:{tg_id}"), btn("✅ فعال", f"ad:ua:{tg_id}"), btn("⚠️ مشکوک", f"ad:uf:{tg_id}")],
            [btn("💳 پرداخت‌ها", f"ad:up:{tg_id}"), btn("🏠", "ad:home")]))

    async def pay_list(self, cid: int, items: list[Intent], title: str, nav: list[dict[str, Any]] | None = None) -> None:
        if not items:
            await self.send(cid, f"{T.e(title)}: موردی نیست.")
            return
        rows = [[btn(f"{x.tracking_code[:20]} · {format_ton(x.amount_nano)} · {label(x.status)}", f"ad:pv:{x.id}")]
                for x in items]
        if nav:
            rows.append(nav)
        await self.send(cid, f"<b>{T.e(title)}</b>", kb(*rows))

    async def pay_view(self, cid: int, intent_id: str) -> None:
        it = await self.store.get_intent(intent_id)
        if it is None:
            await self.send(cid, "یافت نشد.")
            return
        reps = await self.store.list_sent_reports(it.id)
        evs = await self.store.list_events(it.id)
        recon = await self.store.admin_recon_logs(it.id)
        lines = [f"💳 <b>{T.e(it.tracking_code)}</b> · <b>{T.e(label(it.status))}</b>",
                 f"شناسه سفارش: <code>{it.id}</code>" + (f"\nوالد: <code>{it.parent_id}</code>" if it.parent_id else ""),
                 f"پرداخت‌کننده: <code>{it.payer_user_id or '—'}</code> {T.e(it.payer_name_snapshot or '')}",
                 f"هویت: {T.IDENTITY.get(it.payer_identity, it.payer_identity)}",
                 f"دریافت‌کننده: <code>{it.recipient_user_id or '—'}</code>",
                 f"آدرس گیرنده: <code>{T.e(T.friendly(it.recipient_address_raw))}</code>",
                 f"فرستندهٔ واقعی: <code>{T.e(T.friendly(it.sender_address_raw, False))}</code>",
                 f"مبلغ: {format_ton(it.amount_nano)} {it.asset} · دریافتی: "
                 f"{format_ton(it.received_nano) if it.received_nano is not None else '—'}",
                 f"شبکه: {it.network} · Comment: <code>{T.e(it.comment)}</code>",
                 f"tx_hash: <code>{T.e(it.matched_tx_hash or '—')}</code>",
                 f"Provider: {T.e(it.provider or '—')} · زمان بلاکچین: {T.ts(it.chain_time)}",
                 f"ایجاد: {T.ts(it.created_at)} · ارسال: {T.ts(it.submitted_at)} · انقضا: {T.ts(it.expires_at)}",
                 f"علت/توضیح: {T.e(it.status_reason or '—')}", "", "<b>گزارش‌های sent_transaction:</b>"]
        lines += [f"• msg_hash <code>{r.msg_hash}</code>\n  wallet <code>{T.e(T.friendly(r.wallet_address_raw, False))}</code>"
                  f" · {r.status} · {T.ts(r.received_at)} {T.e(r.detail or '')}" for r in reps] or ["—"]
        lines.append("<b>زمان‌بندی رویدادها:</b>")
        lines += [f"• {T.ts(ev.at)} {ev.from_status or '∅'} → {ev.to_status} ({T.e(ev.actor)}) {T.e((ev.reason or '')[:90])}"
                  for ev in evs[-12:]]
        if recon:
            lines.append("<b>تطبیق/خطاها:</b>")
            lines += [f"• {T.e(r.get('action'))}: {T.e(r.get('result'))}" for r in recon]
        rows = [[btn("🔁 بررسی مجدد/Reconcile", f"ad:prc:{it.id}"), btn("🔎 بررسی دستی", f"ad:pmr:{it.id}")]]
        if it.status == S.MANUAL_REVIEW.value and it.matched_tx_hash:
            rows.append([btn("✅ تأیید", f"ad:pap:{it.id}"), btn("❌ رد", f"ad:prj:{it.id}")])
        elif it.status == S.MANUAL_REVIEW.value:
            rows.append([btn("❌ رد", f"ad:prj:{it.id}")])
        rows.append([btn("🏠", "ad:home")])
        await self.send(cid, "\n".join(lines), kb(*rows))

    async def approve(self, admin_id: int, cid: int, intent_id: str) -> None:
        it = await self.store.get_intent(intent_id)
        if it is None or it.status != S.MANUAL_REVIEW.value or not it.matched_tx_hash or it.received_nano is None:
            await self.send(cid, "❌ فقط پرداخت «بررسی دستی» با تراکنش تطبیق‌یافته و مبلغ دریافتی قابل تأیید است.")
            return
        tx = await self.store.get_tx(it.matched_tx_hash)
        if tx is None or tx.intent_id != it.id:
            await self.send(cid, "❌ تراکنش ثبت‌شده با این پرداخت یافت نشد.")
            return
        got = it.received_nano
        target = S.CONFIRMED if got == it.amount_nano else (S.OVERPAID if got > it.amount_nano else S.UNDERPAID)
        notify = ([("payer_receipt", it.payer_user_id, ""), ("recipient_receipt", it.recipient_user_id, ""),
                   ("widget_update", it.payer_user_id, "")] if target in (S.CONFIRMED, S.OVERPAID) else
                  [("payer_notice", it.payer_user_id, ""), ("recipient_notice", it.recipient_user_id, "")])
        res = await self.store.transition(it.id, target.value, f"approved by admin {admin_id} (on-chain tx verified)",
                                          f"admin:{admin_id}", expected={S.MANUAL_REVIEW.value},
                                          notify=[n for n in notify if n[1] is not None])
        await self.store.audit(admin_id, "payment.approve", "payment", it.id, {"status": target.value,
                                                                             "tx": it.matched_tx_hash})
        await self.send(cid, f"✅ وضعیت → {label(target.value)}" if res else "تغییر وضعیت ممکن نشد.")

    async def providers(self, cid: int) -> None:
        rows_db = await self.store.list_providers()
        lines = ["🔌 <b>Providerهای بلاکچین</b>"]
        rows = []
        for r in rows_db:
            health = "🟢" if r.consecutive_failures == 0 and r.last_success_at else ("🔴" if r.consecutive_failures >= 3 else "🟡")
            lines.append(f"{health} <b>{T.e(r.name)}</b> ({r.kind}) · {r.role} · {'فعال' if r.enabled else 'غیرفعال'} · "
                         f"Token {T.e(r.api_key_hint or '—')}")
            rows.append([btn(f"⚙️ {r.name}", f"ad:prv:{r.id}")])
        rows.append([btn("➕ افزودن Provider", "ad:pra"), btn("🏠", "ad:home")])
        await self.send(cid, "\n".join(lines) if rows_db else "Providerی تعریف نشده است.", kb(*rows))

    async def provider_view(self, cid: int, pid: int) -> None:
        r = await self.store.get_provider(pid)
        if r is None:
            await self.send(cid, "یافت نشد.")
            return
        lines = [f"🔌 <b>{T.e(r.name)}</b> ({r.kind})", f"URL: <code>{T.e(r.base_url)}</code>",
                 f"Token: {T.e(r.api_key_hint or 'ندارد')} (نمایش کامل ممکن نیست)",
                 f"نقش: {r.role} · اولویت: {r.priority} · وضعیت: {'فعال' if r.enabled else 'غیرفعال'} · RPS: {r.rps}",
                 f"آخرین موفقیت: {T.ts(r.last_success_at)}", f"آخرین خطا: {T.ts(r.last_error_at)} {T.e(r.last_error or '')}",
                 f"درخواست‌ها: {r.total_requests} · خطاها: {r.total_errors} · Rate-limit: {r.rate_limited} · "
                 f"خطای پیاپی: {r.consecutive_failures}",
                 "تأیید نهایی پرداخت فقط با Providerی انجام می‌شود که شمارهٔ بلوک Masterchain را گزارش کند (Toncenter)."
                 if r.kind == "tonapi_v2" else ""]
        await self.send(cid, "\n".join(x for x in lines if x), kb(
            [btn("🔑 تغییر/حذف Token", f"ad:prk:{pid}"), btn("🧪 آزمایش اتصال", f"ad:prt:{pid}")],
            [btn("⭐ اصلی", f"ad:prp:{pid}"), btn("↪️ جایگزین", f"ad:prf:{pid}"), btn("⏯ فعال/غیرفعال", f"ad:pre:{pid}")],
            [btn("🗑 حذف", f"ad:prd:{pid}"), btn("↩️ فهرست", "ad:pr")]))

    async def provider_test(self, uid: int, cid: int, pid: int) -> None:
        r = await self.store.get_provider(pid)
        if r is None:
            return
        try:
            adapter = registry.build_adapter(r, self.box)
            try:
                res = await adapter.ping()
            finally:
                await adapter.aclose()
            await self.store.provider_health(pid, True, None, False)
            await self.send(cid, f"🧪 {T.e(r.name)}: ✅ {T.e(res)}")
        except Exception as exc:  # noqa: BLE001
            await self.store.provider_health(pid, False, str(exc)[:200], "429" in str(exc))
            await self.send(cid, f"🧪 {T.e(r.name)}: ❌ {T.e(str(exc)[:200])}")
        await self.store.audit(uid, "provider.test", "provider", str(pid))

    async def bump_providers(self) -> None:
        await self.store.set_setting("providers_version", time.time())

    async def system(self, cid: int) -> None:
        try:
            db_ms = await self.store.ping()
            db = f"🟢 ({db_ms:.0f} ms)"
        except Exception as exc:  # noqa: BLE001
            db = f"🔴 {T.e(exc)}"
        hb = await self.store.get_setting("worker_heartbeat")
        hb_age = self.clock() - float(hb) if hb else None
        worker = "🔴 بدون Heartbeat" if hb_age is None else ("🟢" if hb_age < 60 else f"🔴 {hb_age:.0f}s پیش")
        lag = await self.store.get_setting("indexer_lag_seconds")
        lag_line = "Indexer: —"
        if isinstance(lag, dict) and isinstance(lag.get("lag"), int):
            icon = "🟢" if lag["lag"] <= 60 else "🔴"
            lag_line = f"Indexer ({T.e(lag.get('provider', '?'))}): {icon} عقب‌ماندگی {lag['lag']}s"
        c = await self.store.admin_counts()
        by = c.get("by_status", {})
        provs = await self.store.list_providers()
        lines = [f"⚙️ <b>وضعیت سیستم</b> · نسخه {__version__}",
                 f"Bot: 🟢 uptime {int(self.clock() - self.started_at)}s", f"Worker: {worker}", f"Database: {db}", lag_line,
                 "Providerها: " + (", ".join(f"{p.name}:{'🟢' if p.consecutive_failures == 0 else '🔴'}"
                                             for p in provs if p.enabled) or "—"),
                 f"در انتظار (باز): {sum(by.get(s, 0) for s in ('created', 'awaiting_payment', 'submitted', 'pending_verification'))}",
                 f"بررسی دستی: {by.get('manual_review', 0)} · ناشناس: {by.get('anonymous', 0)} · تکراری: {by.get('duplicate', 0)}",
                 f"گزارش‌های در حال تأیید: {c.get('pending_reports', 0)}",
                 f"صف کار: {c.get('jobs_queued', 0)} (Retry: {c.get('jobs_retrying', 0)}, Dead: {c.get('jobs_dead', 0)})",
                 f"اعلان در انتظار: {c.get('notif_pending', 0)} · ناموفق: {c.get('notif_failed', 0)}",
                 f"خطاهای ۲۴ ساعت اخیر: {c.get('errors_24h', 0)} · کاربران: {c.get('users', 0)}"]
        await self.send(cid, "\n".join(lines), kb(
            [btn("📜 Logها", "ad:sl"), btn("🔁 صف Retry", "ad:sq"), btn("📨 اعلان ناموفق", "ad:sn")],
            [btn("📤 Export CSV", "ad:se"), btn("💾 Backup", "ad:sb"), btn("🔄 Providerها", "ad:spr")],
            [btn("🏠", "ad:home")]))

    async def export(self, uid: int, cid: int) -> None:
        rows = await self.store.export_payments(self.clock() - 90 * 86400)
        cols = ["id", "tracking_code", "parent_id", "status", "payer_user_id", "recipient_user_id", "payer_identity",
                "sender_address_raw", "recipient_address_raw", "amount_nano", "received_nano", "asset", "network",
                "comment", "matched_tx_hash", "provider", "chain_time", "created_at", "confirmed_at", "status_reason"]
        buf = io.StringIO()
        w = csv.writer(buf)
        w.writerow(cols)
        for r in rows:
            w.writerow([_csv_safe(r.get(c)) for c in cols])
        await self.api.send_document(cid, f"payments-{time.strftime('%Y%m%d-%H%M%S')}.csv", buf.getvalue().encode("utf-8"),
                                     caption=f"{len(rows)} پرداخت (۹۰ روز اخیر)")
        await self.store.audit(uid, "export.payments", "system", None, {"rows": len(rows)})

    async def backup(self, uid: int, cid: int) -> None:
        if self.backup_runner is None:
            await self.send(cid, "Backup از داخل ربات در این استقرار فعال نیست؛ از scripts/backup.sh استفاده کنید.")
            return
        await self.store.audit(uid, "backup.start", "system", None)
        try:
            result = await self.backup_runner()
            await self.store.audit(uid, "backup.done", "system", None, {"result": result[:200]})
            await self.send(cid, f"💾 Backup رمزنگاری‌شده ساخته شد:\n<code>{T.e(result)}</code>")
        except Exception as exc:  # noqa: BLE001
            await self.store.audit(uid, "backup.failed", "system", None, {"error": str(exc)[:200]})
            await self.send(cid, f"❌ Backup ناموفق: {T.e(str(exc)[:300])}")


def _csv_safe(v: Any) -> Any:
    """Prevent CSV/formula injection when opened in spreadsheet software."""
    if isinstance(v, str) and v[:1] in ("=", "+", "-", "@"):
        return "'" + v
    return "" if v is None else v
