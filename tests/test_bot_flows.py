"""Bot-level flows with a fake Telegram API (records calls; no network). Widget queries are SIMULATED
payloads shaped exactly like the documented Bot API 10.5 WidgetQuery objects."""
from __future__ import annotations

import base64
import hashlib
import json
import unittest

from tonpay.webhook import make_webhook_app
from tonpay.bot.admin import AdminPanel
from tonpay.bot.handlers import MAX_UPDATE_ATTEMPTS, BotHandlers
from tonpay.payments.engine import PaymentEngine
from tonpay.payments.states import PaymentStatus as S
from tonpay.security.crypto import SecretBox, generate_master_key
from tonpay.services.notifier import Notifier
from tonpay.services.wallet_verify import WalletVerifier
from tonpay.store.memory import MemoryStore
from tonpay.store.models import Cursor
from tonpay.telegram.client import TelegramError
from tonpay.ton.models import AccountState
from tonpay.ton.units import format_ton
from tonpay.ton.providers.base import ProviderHandle, ProviderPool
from tonpay.ton.signdata import SignDataResult, build_signed_message
from tests.fakes import Clock, FakeChain, h64, msg, rand_addr, settings, tx, widget_payment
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
        self.widget_error: TelegramError | None = None
        self.edited: list[tuple[int, int, str, object]] = []
        self.mid = 100

    async def send_message(self, chat_id, text, reply_markup=None, parse_mode="HTML"):
        if chat_id in self.blocked:
            raise TelegramError("sendMessage", 403, "Forbidden: bot was blocked by the user")
        self.sent.append((chat_id, text, reply_markup))
        self.mid += 1
        return {"message_id": self.mid}

    async def edit_message_text(self, chat_id, message_id, text, reply_markup=None):
        self.edited.append((chat_id, message_id, text, reply_markup))
        self.sent.append((chat_id, text, reply_markup))  # a screen shown to the user either way
        return True

    async def send_widget(self, chat_id, html, caption, chat_data, reply_markup=None, height=None):
        if self.widget_error is not None:
            raise self.widget_error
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
        for payer in (1, 3):  # payers in these scenarios are already onboarded (name + accepted rules)
            await self.store.upsert_user(payer, f"p{payer}", f"Payer{payer}", None)
            await self.store.register_user(payer, f"Payer{payer}")
            await self.store.accept_terms(payer, self.clock())

    async def onboard(self, uid, name):
        """New user: /signin, choose a display name, accept the rules."""
        await self.text(uid, "/signin")
        await self.text(uid, name)
        await self.cb(uid, "t:ok")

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
        await self.onboard(uid, "Shop")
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
        await self.onboard(5, "Ali")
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
        await self.onboard(7, "Signer")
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
        await self.onboard(7, "Signer")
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


class WidgetRefusedAndRetryTests(Base):
    """Regression for INPUT_MEDIA_WIDGET_NOT_ALLOWED and the endless re-processing of a failing update."""

    REFUSED = TelegramError("sendWidget", 400, "Bad Request: INPUT_MEDIA_WIDGET_NOT_ALLOWED")

    async def test_sign_falls_back_when_widget_refused(self):
        await self.onboard(7, "Signer")
        self.api.widget_error = self.REFUSED
        await self.cb(7, "w:sig")  # must not raise: the update completes
        self.assertIn("Widget", self.api.last_text())
        self.assertIn("w:mp", json.dumps(self.api.sent[-1][2]))  # offers the working widget-free path
        self.assertEqual(await self.store.list_wallets(7), [], "nothing may be marked verified")

    async def test_other_widget_errors_still_raise(self):
        await self.onboard(7, "Signer")
        self.api.widget_error = TelegramError("sendWidget", 400, "Bad Request: HTML too long")
        with self.assertRaises(TelegramError):
            await self.cb(7, "w:sig")

    async def test_failing_update_is_dropped_after_max_attempts(self):
        await self.onboard(7, "Signer")
        self.api.widget_error = TelegramError("sendWidget", 500, "Internal Server Error")
        upd = self.upd("callback_query", {"id": "cbX", "from": {"id": 7, "first_name": "x"}, "data": "w:sig",
                                          "message": {"message_id": 1, "chat": {"id": 7, "type": "private"}}})
        for _ in range(MAX_UPDATE_ATTEMPTS - 1):
            with self.assertRaises(TelegramError):
                await self.bot.handle_update(upd)
        before = len(self.api.sent)
        await self.bot.handle_update(upd)  # last attempt: swallowed, user told, marked done
        self.assertEqual(len(self.api.sent), before + 1)
        self.assertIn("ممکن نشد", self.api.last_text())
        self.api.widget_error = None
        await self.bot.handle_update(upd)  # redelivery after giving up is ignored
        self.assertEqual(len(self.api.widgets), 0)


class MicroPayVerifyTests(Base):
    """Widget-free wallet verification by a unique micro-payment (SIMULATED chain)."""

    async def _setup(self, uid=8):
        await self.onboard(uid, "Gram")
        addr = rand_addr(f"gram{uid}")
        await self.cb(uid, "w:add")
        await self.text(uid, addr.friendly(bounceable=False))
        w = (await self.store.list_wallets(uid))[0]
        self.assertEqual(w.status, "unverified")
        await self.cb(uid, f"w:mp:{w.id}")
        ch = next(c for c in self.store.challenges.values() if c.purpose == "micro_payment" and c.user_id == uid)
        self.assertIn(format_ton(ch.amount_nano), self.api.last_text())
        return addr, w, ch

    def _send(self, addr, amount, *, to=None, comment=None, utime=None, external=True, final=True, ok=True):
        dst = to or addr.raw
        t = tx(account=addr.raw, utime=int(utime if utime is not None else self.clock()), final=final,
               in_msg=msg(src=None if external else rand_addr("someone").raw, dst=addr.raw,
                          value=None if external else amount, external=external, hash_hex=h64()),
               out_msgs=(msg(src=addr.raw, dst=dst, value=amount, comment=comment),), aborted=not ok,
               compute_success=ok)
        self.chain.add(t)
        return t

    async def test_plain_self_send_verifies_and_unlocks_links(self):
        addr, w, ch = await self._setup()
        await self.cb(8, f"w:mpc:{ch.id}")
        self.assertIn("هنوز", self.api.last_text())  # nothing sent yet
        t = self._send(addr, ch.amount_nano)  # plain send to own address, no comment
        await self.cb(8, f"w:mpc:{ch.id}")
        w2 = await self.store.get_wallet(w.id)
        self.assertEqual((w2.status, w2.method), ("verified", "micro_payment"))
        self.assertIsNotNone(w2.verified_at)
        self.assertIn(t.hash_hex, self.api.last_text())
        self.assertTrue(any(a["action"] == "wallet.verified" for a in self.store.audits))
        await self.cb(8, "l:new")
        self.assertIn("مبلغ لینک", self.api.last_text())  # link creation now allowed (single verified wallet)

    async def test_wrong_amount_incoming_or_failed_tx_never_verify(self):
        addr, w, ch = await self._setup()
        self._send(addr, ch.amount_nano + 1000)  # off by one unit
        self._send(addr, ch.amount_nano, external=False)  # someone else sent it TO the wallet
        self._send(addr, ch.amount_nano, ok=False)  # failed execution
        self._send(addr, ch.amount_nano, final=False)  # not final yet
        self._send(addr, ch.amount_nano, utime=ch.created_at - 3600)  # before the challenge
        await self.cb(8, f"w:mpc:{ch.id}")
        self.assertEqual((await self.store.get_wallet(w.id)).status, "unverified")

    async def test_challenge_is_single_use_and_expires(self):
        addr, w, ch = await self._setup()
        self._send(addr, ch.amount_nano, comment=ch.id)
        await self.cb(8, f"w:mpc:{ch.id}")
        self.assertEqual((await self.store.get_wallet(w.id)).status, "verified")
        await self.cb(8, f"w:mpc:{ch.id}")
        self.assertIn("قبلاً", self.api.last_text())
        addr2, w2, ch2 = await self._setup(uid=9)
        self.clock.advance(self.s.micropay_ttl_seconds + 120)
        self._send(addr2, ch2.amount_nano)
        await self.cb(9, f"w:mpc:{ch2.id}")
        self.assertEqual((await self.store.get_wallet(w2.id)).status, "unverified")
        self.assertIn("مهلت", self.api.last_text())

    async def test_amount_is_above_gram_minimum_and_round_amount_is_rejected(self):
        addr, w, ch = await self._setup()
        self.assertTrue(100_000_001 <= ch.amount_nano <= 109_999_000, ch.amount_nano)  # 0.100001 .. 0.109999 TON
        self.assertEqual(ch.amount_nano % 1_000, 0)  # at most 6 decimals
        self.assertNotEqual(ch.amount_nano, 100_000_000)
        self._send(addr, 100_000_000)  # what the user did in the field test: a round 0.1 TON self-send
        await self.cb(8, f"w:mpc:{ch.id}")
        self.assertEqual((await self.store.get_wallet(w.id)).status, "unverified")
        self.assertIn("هنوز", self.api.last_text())
        self._send(addr, ch.amount_nano)
        await self.cb(8, f"w:mpc:{ch.id}")
        self.assertEqual((await self.store.get_wallet(w.id)).status, "verified")

    async def test_one_open_challenge_per_address_and_owner_only(self):
        addr, w, ch = await self._setup()
        await self.cb(8, f"w:mp:{w.id}")  # same user again: same challenge, same amount
        self.assertEqual(sum(1 for c in self.store.challenges.values() if c.purpose == "micro_payment"), 1)
        await self.onboard(10, "Other")
        await self.cb(10, "w:add")
        await self.text(10, addr.friendly(bounceable=False))
        w10 = (await self.store.list_wallets(10))[0]
        await self.cb(10, f"w:mp:{w10.id}")
        self.assertIn("حساب دیگری", self.api.last_text())
        self._send(addr, ch.amount_nano)
        await self.cb(10, f"w:mpc:{ch.id}")  # another user cannot redeem user 8's challenge
        self.assertEqual((await self.store.get_wallet(w10.id)).status, "unverified")


class UxRedesignTests(Base):
    """v1.0.8 UX: onboarding gate, editable screens, pagination, confirmations, identity in history."""

    async def test_link_visitor_must_name_and_accept_rules_then_payment_resumes(self):
        _, link = await self.make_receiver()
        await self.text(40, f"/start {link.code}")
        self.assertIn("نام شما در ربات", self.api.last_text())
        await self.text(40, "Reza")
        self.assertIn("قوانین استفاده", self.api.last_text())
        await self.cb(40, "t:no")
        self.assertIn("پذیرفته نشد", self.api.last_text())
        await self.cb(40, "w:list")  # nothing works before accepting
        self.assertIn("قوانین استفاده", self.api.last_text())
        await self.cb(40, "t:ok")
        self.assertIn("Shop", self.api.last_text())  # the recipient card of the link opened at the start
        self.assertIn("pay:go:", json.dumps(self.api.sent[-1][2]))
        u = await self.store.get_user(40)
        self.assertEqual((u.display_name, bool(u.terms_accepted_at)), ("Reza", True))

    async def test_buttons_edit_the_same_message(self):
        await self.onboard(41, "Mina")
        n_sent = len(self.api.sent)
        await self.bot.handle_update(self.upd("callback_query", {
            "id": "e1", "from": {"id": 41, "first_name": "x"}, "data": "w:list",
            "message": {"message_id": 77, "chat": {"id": 41, "type": "private"}}}))
        self.assertEqual(self.api.edited[-1][:2], (41, 77))
        self.assertEqual(len(self.api.sent), n_sent + 1)  # one screen, shown by editing message 77

    async def test_links_paginate_six_per_page(self):
        _, link = await self.make_receiver()
        w = (await self.store.list_wallets(2))[0]
        for _ in range(8):
            await self.cb(2, f"l:free:{w.id}")
        await self.cb(2, "l:list")
        mk = json.dumps(self.api.sent[-1][2])
        self.assertEqual(mk.count('"l:v:'), 6)
        self.assertIn('"l:list:1"', mk)
        await self.cb(2, "l:list:1")
        self.assertEqual(json.dumps(self.api.sent[-1][2]).count('"l:v:'), 3)

    async def test_link_disable_enable_and_confirmed_delete(self):
        _, link = await self.make_receiver()
        await self.cb(2, f"l:v:{link.id}")
        self.assertIn("1 TON", self.api.last_text())  # the link's amount is shown
        await self.cb(2, f"l:off:{link.id}")
        self.assertEqual((await self.store.get_link(link.id)).status, "disabled")
        await self.text(1, f"/start {link.code}")
        self.assertIn("فعال نیست", self.api.last_text())
        await self.cb(2, f"l:on:{link.id}")
        self.assertEqual((await self.store.get_link(link.id)).status, "active")
        await self.cb(2, f"l:del:{link.id}")
        self.assertIn("حذف لینک؟", self.api.last_text())
        self.assertEqual((await self.store.get_link(link.id)).status, "active", "nothing deleted before confirming")
        await self.cb(2, f"l:delok:{link.id}")
        self.assertEqual((await self.store.get_link(link.id)).status, "deleted")
        self.assertNotIn(link.id, [x.id for x in await self.store.list_links(2)])
        await self.cb(2, f"l:on:{link.id}")  # a deleted link cannot be re-enabled
        self.assertEqual((await self.store.get_link(link.id)).status, "deleted")

    async def test_wallet_delete_needs_confirmation(self):
        await self.onboard(42, "Sara")
        await self.cb(42, "w:add")
        await self.text(42, rand_addr("w42").friendly(bounceable=False))
        w = (await self.store.list_wallets(42))[0]
        await self.cb(42, f"w:del:{w.id}")
        self.assertEqual(len(await self.store.list_wallets(42)), 1)
        await self.cb(42, f"w:delok:{w.id}")
        self.assertEqual(await self.store.list_wallets(42), [])

    async def test_help_is_command_only_and_within_limit(self):
        await self.text(43, "/help")
        body = self.api.last_text()
        self.assertIn("تفاوت کیف پول‌ها", body)
        self.assertLess(len(body.encode("utf-16-le")) // 2, 4096)
        self.assertNotIn("m:help", json.dumps([m for _, _, m in self.api.sent]))

    async def test_checkout_has_money_link_with_exact_amount(self):
        _, link = await self.make_receiver()
        self.api.widget_error = TelegramError("sendWidget", 400, "Bad Request: INPUT_MEDIA_WIDGET_NOT_ALLOWED")
        await self.text(1, f"/start {link.code}")
        await self.cb(1, f"pay:go:{link.id}")
        mk = json.dumps(self.api.sent[-1][2])
        self.assertIn("https://t.me/sendgrams?to=", mk)
        self.assertIn("amount=1", mk)
        self.assertIn("آمادهٔ پرداخت", self.api.last_text())

    async def test_no_comment_payment_from_verified_wallet_is_attributed_to_payer(self):
        addr, link = await self.make_receiver()
        pw = rand_addr("verified-payer")
        await self.store.add_wallet(1, pw.raw, pw.friendly(bounceable=False), label=None, status="verified",
                                    method="micro_payment")
        await self.text(1, f"/start {link.code}")
        self.api.widget_error = TelegramError("sendWidget", 400, "Bad Request: INPUT_MEDIA_WIDGET_NOT_ALLOWED")
        await self.cb(1, f"pay:go:{link.id}")
        it = [x for x in self.store.intents.values() if x.payer_user_id == 1][0]
        await self.store.save_cursor(Cursor(addr.raw, 0, None, min_utime=0))
        t = tx(account=addr.raw, utime=int(self.clock()), in_msg=msg(src=pw.raw, dst=addr.raw, value=TON, comment=None))
        self.chain.add(t)
        await self.engine.scan_account(addr.raw)
        it2 = await self.store.get_intent(it.id)
        self.assertEqual((it2.status, it2.payer_identity), (S.CONFIRMED.value, "wallet_verified"))
        self.assertEqual(it2.matched_tx_hash, t.hash_hex)
        await self.cb(2, "pm:list")
        self.assertIn("Payer1", self.api.last_text())  # recipient sees the payer's chosen name

    async def test_no_comment_from_unverified_wallet_stays_anonymous(self):
        addr, link = await self.make_receiver()
        await self.text(1, f"/start {link.code}")
        await self.cb(1, f"pay:go:{link.id}")
        await self.store.save_cursor(Cursor(addr.raw, 0, None, min_utime=0))
        self.chain.add(tx(account=addr.raw, utime=int(self.clock()),
                          in_msg=msg(src=rand_addr("stranger").raw, dst=addr.raw, value=TON, comment=None)))
        await self.engine.scan_account(addr.raw)
        it = [x for x in self.store.intents.values() if x.payer_user_id == 1][0]
        self.assertNotEqual((await self.store.get_intent(it.id)).status, S.CONFIRMED.value)
        self.assertTrue(any(x.status == S.ANONYMOUS.value for x in self.store.intents.values()))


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
