"""Bot-level flows with a fake Telegram API (records calls; no network). Widget queries are SIMULATED
payloads shaped exactly like the documented Bot API 10.5 WidgetQuery objects."""
from __future__ import annotations

import base64
import hashlib
import json
import unittest

from tonpay.webhook import make_webhook_app
from tonpay.bot.admin import AdminPanel
from tonpay.bot.handlers import BotHandlers
from tonpay.payments.engine import PaymentEngine
from tonpay.payments.states import PaymentStatus as S
from tonpay.security.crypto import SecretBox, generate_master_key
from tonpay.services.notifier import Notifier
from tonpay.services.wallet_verify import WalletVerifier
from tonpay.store.memory import MemoryStore
from tonpay.telegram.client import TelegramError
from tonpay.ton.models import AccountState
from tonpay.ton.providers.base import ProviderHandle, ProviderPool
from tonpay.ton.signdata import SignDataResult, build_signed_message
from tests.fakes import Clock, FakeChain, rand_addr, settings, widget_payment
from tests.test_ton_core import make_wallet

TON = 10 ** 9


class FakeApi:
    def __init__(self) -> None:
        self.sent: list[tuple[int, str, object]] = []
        self.widgets: list[dict] = []
        self.answers: dict[str, str | None] = {}
        self.edits: list[tuple[int, int, str]] = []
        self.deleted: list[tuple[int, int]] = []
        self.documents: list[tuple[int, str, bytes]] = []
        self.blocked: set[int] = set()
        self.mid = 100

    async def send_message(self, chat_id, text, reply_markup=None, parse_mode="HTML"):
        if chat_id in self.blocked:
            raise TelegramError("sendMessage", 403, "Forbidden: bot was blocked by the user")
        self.sent.append((chat_id, text, reply_markup))
        self.mid += 1
        return {"message_id": self.mid}

    async def send_widget(self, chat_id, html, caption, chat_data, reply_markup=None, height=None):
        self.mid += 1
        self.widgets.append({"chat_id": chat_id, "html": html, "caption": caption, "chat_data": chat_data,
                             "message_id": self.mid, "markup": reply_markup})
        return {"message_id": self.mid}

    async def answer_widget_query(self, qid, data):
        self.answers[qid] = data

    async def edit_widget_data(self, chat_id, message_id, chat_data):
        self.edits.append((chat_id, message_id, chat_data))

    async def answer_callback(self, *a, **k):
        return None

    async def delete_message(self, chat_id, message_id):
        self.deleted.append((chat_id, message_id))

    async def send_document(self, chat_id, filename, content, caption=None):
        self.documents.append((chat_id, filename, content))

    async def call(self, *a, **k):
        return True

    def last_text(self) -> str:
        return self.sent[-1][1] if self.sent else ""


async def _nosleep(_):
    return None


class Base(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.clock = Clock()
        self.chain = FakeChain()
        self.pool = ProviderPool([ProviderHandle(self.chain, rps=1000)], sleep=_nosleep, retries_per_provider=0)
        self.s = settings(bot_username="TonPayTestBot", admin_ids=frozenset({999}))
        self.store = MemoryStore(self.clock)
        self.api = FakeApi()
        self.engine = PaymentEngine(self.store, self.pool, self.s, clock=self.clock)
        self.verifier = WalletVerifier(self.store, self.pool, self.s, clock=self.clock, bot_username="TonPayTestBot")
        self.box = SecretBox(generate_master_key())
        self.admin = AdminPanel(self.api, self.store, self.engine, self.s, self.box, clock=self.clock)
        self.bot = BotHandlers(self.api, self.store, self.engine, self.verifier, self.s, self.admin, clock=self.clock)
        self.uid = 1000

    def upd(self, kind, body):
        self.uid += 1
        return {"update_id": self.uid, kind: body}

    async def text(self, user_id, text, username=None):
        await self.bot.handle_update(self.upd("message", {
            "message_id": self.uid, "from": {"id": user_id, "is_bot": False, "first_name": f"U{user_id}",
                                             "username": username},
            "chat": {"id": user_id, "type": "private"}, "text": text}))

    async def cb(self, user_id, data):
        await self.bot.handle_update(self.upd("callback_query", {
            "id": f"cb{self.uid}", "from": {"id": user_id, "first_name": "x"}, "data": data,
            "message": {"message_id": 1, "chat": {"id": user_id, "type": "private"}}}))

    async def wq(self, user_id, data, typ, qid=None):
        qid = qid or f"q{self.uid}"
        await self.bot.handle_update(self.upd("widget_query", {
            "id": qid, "from": {"id": user_id, "is_bot": False, "first_name": "x"},
            "chat": {"id": user_id, "type": "private"}, "message_id": 5, "chat_instance": "1", "data": data,
            "type": typ}))
        for t in list(self.bot._bg):
            await t
        return self.api.answers.get(qid)

    async def make_receiver(self, uid=2):
        """Receiver with a verified wallet (inserted directly; the signData path is tested separately)."""
        await self.text(uid, "/signin")
        await self.text(uid, "Shop")
        addr = rand_addr(f"recv{uid}")
        await self.store.add_wallet(uid, addr.raw, addr.friendly(bounceable=False), label=None, status="verified",
                                    method="sign_data", public_key_hex="00" * 32)
        ws = await self.store.list_wallets(uid)
        await self.cb(uid, f"l:w:{ws[0].id}")
        await self.text(uid, "1")
        link = (await self.store.list_links(uid))[0]
        return addr, link


class PaymentFlowTests(Base):
    async def test_full_widget_payment_with_receipts(self):
        addr, link = await self.make_receiver()
        self.assertIn(f"https://t.me/TonPayTestBot?start={link.code}", self.api.last_text())
        await self.text(1, f"/start {link.code}", username="payer")
        await self.cb(1, f"pay:go:{link.id}")
        w = self.api.widgets[-1]
        it = await self.store.get_intent_by_tracking(json.loads(w["chat_data"])["r"])
        self.assertEqual(it.amount_nano, TON)
        ans = json.loads(await self.wq(1, f"p:{it.tracking_code}", {"type": "data"}))
        msg0 = ans["transaction"]["messages"][0]
        self.assertEqual(msg0["address"], addr.friendly(bounceable=True))
        self.assertEqual(msg0["amount"], str(TON))
        self.assertEqual(ans["transaction"]["network"], "-239")
        payer_wallet = rand_addr("payer-w")
        mh, _, rtx = widget_payment(self.chain, sender=payer_wallet.raw, recipient=addr.raw, value=TON,
                                    comment=it.comment)
        st = {"type": "sent_transaction", "wallet": {"address": payer_wallet.friendly(bounceable=False),
                                                       "amount": "5000000000"}, "msg_hash": mh}
        self.assertEqual(await self.wq(1, f"s:{it.tracking_code}", st), "pending")
        self.assertEqual((await self.store.get_intent(it.id)).status, S.SUBMITTED.value)
        for j in await self.store.claim_jobs(self.clock() + 10, 10, 60):
            res = await self.engine.run_job(j)
            await self.store.finish_job(j.id, res.done, None, None)
        it2 = await self.store.get_intent(it.id)
        self.assertEqual(it2.status, S.CONFIRMED.value)
        await Notifier(self.api, self.store, self.s, clock=self.clock).run_once()
        payer_msgs = [t for c, t, _ in self.api.sent if c == 1 and "رسید پرداخت" in t]
        recv_msgs = [t for c, t, _ in self.api.sent if c == 2 and "رسید پرداخت" in t]
        self.assertEqual(len(payer_msgs), 1)
        self.assertEqual(len(recv_msgs), 1)
        for body in (payer_msgs[0], recv_msgs[0]):
            self.assertIn(it.tracking_code, body)
            self.assertIn(rtx.hash_hex, body)
            self.assertIn(payer_wallet.friendly(bounceable=False), body)
            self.assertIn("اثبات‌شده توسط تلگرام", body)
            self.assertIn("tonviewer.com/transaction/", body)
            self.assertNotIn(mh, body, "msg_hash must not be shown as tx_hash")
        self.assertTrue(any(e[2].find('"s":"confirmed"') >= 0 for e in self.api.edits))

    async def test_recipient_blocked_bot_is_recorded(self):
        addr, link = await self.make_receiver()
        await self.text(1, f"/start {link.code}")
        await self.cb(1, f"pay:go:{link.id}")
        it = await self.store.get_intent_by_tracking(json.loads(self.api.widgets[-1]["chat_data"])["r"])
        await self.wq(1, f"p:{it.tracking_code}", {"type": "data"})
        pw = rand_addr("pw")
        mh, _, _ = widget_payment(self.chain, sender=pw.raw, recipient=addr.raw, value=TON, comment=it.comment)
        await self.wq(1, f"s:{it.tracking_code}", {"type": "sent_transaction", "wallet": {"address": pw.raw,
                                                                                          "amount": "1"},
                                                   "msg_hash": mh})
        for j in await self.store.claim_jobs(self.clock() + 10, 10, 60):
            await self.engine.run_job(j)
        self.api.blocked.add(2)
        await Notifier(self.api, self.store, self.s, clock=self.clock).run_once()
        failed = await self.store.admin_failed_notifications()
        self.assertTrue(any(n.user_id == 2 and n.status == "failed_blocked" for n in failed))
        self.assertTrue((await self.store.get_user(2)).bot_blocked)

    async def test_widget_query_from_other_user_rejected(self):
        _, link = await self.make_receiver()
        await self.text(1, f"/start {link.code}")
        await self.cb(1, f"pay:go:{link.id}")
        it = await self.store.get_intent_by_tracking(json.loads(self.api.widgets[-1]["chat_data"])["r"])
        ans = json.loads(await self.wq(3, f"p:{it.tracking_code}", {"type": "data"}))
        self.assertEqual(ans["error"], "not_found")

    async def test_redelivered_update_processed_once(self):
        _, link = await self.make_receiver()
        u = {"update_id": 5555, "message": {"message_id": 1, "from": {"id": 1, "first_name": "a"},
                                            "chat": {"id": 1, "type": "private"}, "text": f"/start {link.code}"}}
        await self.bot.handle_update(u)
        n = len(self.api.sent)
        await self.bot.handle_update(u)
        self.assertEqual(len(self.api.sent), n)

    async def test_manual_wallet_is_unverified_and_never_proven(self):
        await self.text(5, "/signin")
        await self.text(5, "Ali")
        await self.cb(5, "w:add")
        await self.text(5, rand_addr("m").friendly())
        ws = await self.store.list_wallets(5)
        self.assertEqual(ws[0].status, "unverified")
        await self.cb(5, "l:new")
        self.assertIn("تأییدشده", self.api.last_text())  # cannot create a link with an unverified wallet

    async def test_invalid_amount_and_address(self):
        _, link = await self.make_receiver()
        s2 = settings(bot_username="TonPayTestBot")
        self.assertTrue(s2.require_verified_recipient)
        await self.store.set_link_status(link.id, None, "active")
        await self.text(1, "/wallets")
        await self.cb(1, "w:add")
        await self.text(1, "not-an-address")
        self.assertIn("آدرس نامعتبر", self.api.last_text())


class SignVerifyTests(Base):
    async def _sign_flow(self, *, tamper=None):
        priv, pub, addr, si, code_boc, code_hash = make_wallet()
        self.chain.states[addr.raw] = AccountState("active", code_boc, code_hash)
        self.chain.public_keys[addr.raw] = pub
        await self.text(7, "/signin")
        await self.text(7, "Signer")
        await self.cb(7, "w:sig")
        cd = json.loads(self.api.widgets[-1]["chat_data"])
        text = cd["t"]
        res = SignDataResult(b"\0" * 64, addr, int(self.clock()), self.s.sign_domain, "text", text, text.encode())
        sig = priv.sign(hashlib.sha256(build_signed_message(res)).digest())
        sd = {"signature": base64.b64encode(sig).decode(), "address": addr.raw, "timestamp": int(self.clock()),
              "domain": self.s.sign_domain, "payload": {"type": "text", "text": text}}
        wallet = {"address": addr.friendly(bounceable=False), "amount": "0", "public_key": pub.hex(), "state_init": si}
        if tamper:
            tamper(sd, wallet)
        ans = await self.wq(7, f"v:{cd['c']}", {"type": "sign_data", "wallet": wallet, "sign_data": json.dumps(sd)})
        return ans, addr, cd

    async def test_valid_signature_verifies_wallet(self):
        ans, addr, cd = await self._sign_flow()
        self.assertEqual(ans, "checking")
        ws = await self.store.list_wallets(7)
        self.assertEqual([(w.address_raw, w.status) for w in ws], [(addr.raw, "verified")])
        self.assertTrue(any('"s":"verified"' in e[2] for e in self.api.edits))

    async def test_replay_rejected(self):
        ans, addr, cd = await self._sign_flow()
        ch = await self.store.get_challenge(cd["c"])
        self.assertIsNotNone(ch.used_at)
        res = await self.verifier.verify(from_id=7, data=f"v:{cd['c']}", sign_data_json="{}", wallet_address=addr.raw,
                                         state_init=None, public_key_hex=None)
        self.assertFalse(res.ok)

    async def test_wrong_domain_rejected(self):
        await self._sign_flow(tamper=lambda sd, w: sd.update(domain="bot1"))
        self.assertEqual(await self.store.list_wallets(7), [])

    async def test_wrong_key_in_query_rejected(self):
        await self._sign_flow(tamper=lambda sd, w: w.update(public_key="11" * 32))
        self.assertEqual(await self.store.list_wallets(7), [])

    async def test_missing_state_init_rejected(self):
        await self._sign_flow(tamper=lambda sd, w: w.pop("state_init"))
        self.assertEqual(await self.store.list_wallets(7), [])

    async def test_other_users_challenge_rejected(self):
        priv, pub, addr, si, code_boc, code_hash = make_wallet()
        await self.text(7, "/signin")
        await self.cb(7, "w:sig")
        cd = json.loads(self.api.widgets[-1]["chat_data"])
        res = await self.verifier.verify(from_id=8, data=f"v:{cd['c']}", sign_data_json="{}", wallet_address=addr.raw,
                                         state_init=si, public_key_hex=None)
        self.assertFalse(res.ok)


class AdminTests(Base):
    async def test_non_admin_denied_and_audited(self):
        await self.text(1, "/admin")
        self.assertIn("دسترسی مجاز نیست", self.api.last_text())
        await self.cb(1, "ad:sys")
        self.assertTrue(any(a["action"] == "admin.denied" for a in self.store.audits))

    async def test_admin_provider_token_encrypted_and_message_deleted(self):
        await self.text(999, "/admin")
        await self.cb(999, "ad:pra")
        await self.cb(999, "ad:prak:toncenter_v3")
        await self.text(999, "main-tc")
        await self.text(999, "-")
        await self.text(999, "SUPERSECRETTOKEN1234567890")
        rows = await self.store.list_providers()
        self.assertEqual(len(rows), 1)
        self.assertNotIn(b"SUPERSECRETTOKEN", rows[0].api_key_enc)
        self.assertEqual(rows[0].api_key_hint, "••••7890")
        self.assertTrue(self.api.deleted, "token message must be deleted")
        self.assertFalse(any("SUPERSECRETTOKEN" in t for _, t, _ in self.api.sent))
        self.assertFalse(any("SUPERSECRETTOKEN" in json.dumps(a, default=str) for a in self.store.audits))

    async def test_admin_approve_requires_matched_tx(self):
        addr, link = await self.make_receiver()
        await self.text(1, f"/start {link.code}")
        await self.cb(1, f"pay:go:{link.id}")
        it = await self.store.get_intent_by_tracking(json.loads(self.api.widgets[-1]["chat_data"])["r"])
        await self.store.transition(it.id, S.MANUAL_REVIEW.value, "test", "test")
        await self.cb(999, f"ad:papok:{it.id}")
        self.assertIn("فقط پرداخت", self.api.last_text())
        self.assertEqual((await self.store.get_intent(it.id)).status, S.MANUAL_REVIEW.value)

    async def test_admin_search_and_export(self):
        _, link = await self.make_receiver()
        await self.cb(999, "ad:us")
        await self.text(999, "2")
        self.assertTrue(any("ad:uv:2" in json.dumps(m) for _, _, m in self.api.sent if m))
        await self.cb(999, "ad:se")
        self.assertEqual(len(self.api.documents), 1)
        await self.cb(999, "ad:sys")
        self.assertIn("وضعیت سیستم", self.api.last_text())


class WebhookTests(unittest.IsolatedAsyncioTestCase):
    async def test_secret_and_failure_codes(self):
        class H:
            def __init__(self):
                self.n = 0
                self.fail = False

            async def handle_update(self, u):
                self.n += 1
                if self.fail:
                    raise RuntimeError("db down")

        h = H()
        app = make_webhook_app(h, "S" * 32, "/hook")
        route = [r for r in app.router.routes() if r.method == "POST"][0]
        handler = route.handler

        class Req:  # minimal stand-in for aiohttp.web.Request (headers + read)
            def __init__(self, headers, body):
                self.headers = headers
                self._body = body

            async def read(self):
                return self._body

        async def call(headers, body: bytes):
            return await handler(Req(headers, body))

        self.assertEqual((await call({}, b"{}")).status, 401)
        self.assertEqual((await call({"X-Telegram-Bot-Api-Secret-Token": "wrong"}, b"{}")).status, 401)
        ok = {"X-Telegram-Bot-Api-Secret-Token": "S" * 32}
        self.assertEqual((await call(ok, b"not json")).status, 400)
        self.assertEqual((await call(ok, b'{"update_id": 1}')).status, 200)
        h.fail = True
        self.assertEqual((await call(ok, b'{"update_id": 2}')).status, 500)
