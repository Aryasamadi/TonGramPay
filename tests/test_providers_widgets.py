"""Provider adapters (HTTP mocked with httpx.MockTransport - SIMULATED responses following the documented
Toncenter v3 schema), failover/circuit breaking, and widget size limits."""
from __future__ import annotations

import base64
import json
import unittest

import httpx

from tonpay.payments.engine import PaymentEngine
from tonpay.store.models import Intent
from tonpay.telegram.widgets import CHECKOUT_HTML, SIGN_HTML, check_widget, compressed_size
from tonpay.ton.comment import build_comment_payload
from tonpay.ton.providers.base import AllProvidersFailed, ProviderError, ProviderHandle, ProviderPool
from tonpay.ton.providers.toncenter import ToncenterV3, parse_transaction
from tonpay.ton.models import configure_finality
from tests.fakes import FakeChain, h64, rand_addr

R = rand_addr("r")
P = rand_addr("p")


def b64h(h: str) -> str:
    return base64.b64encode(bytes.fromhex(h)).decode()


def toncenter_tx(**kw):
    """Synthetic object shaped like the documented /api/v3 Transaction schema."""
    th = kw.get("hash", h64("tx"))
    return {
        "account": R.raw.upper().replace("0:", "0:"), "hash": b64h(th), "lt": "47000000000001", "now": 1800000000,
        "mc_block_seqno": kw.get("mc", 40000000), "emulated": False,
        "description": {"aborted": kw.get("aborted", False),
                        "compute_ph": {"skipped": False, "success": True},
                        "action": {"success": True}, "credit_ph": {"credit": "1000000000"}},
        "in_msg": {"hash": b64h(h64("in")), "source": P.raw, "destination": R.raw, "value": "1000000000",
                   "bounce": True, "bounced": False,
                   "message_content": {"body": build_comment_payload("TP0000000000")}},
        "out_msgs": [],
    }


class ToncenterParseTests(unittest.TestCase):
    def test_parse(self):
        th = h64("tx1")
        t = parse_transaction(toncenter_tx(hash=th), head_seqno=40000001)
        self.assertEqual(t.hash_hex, th)
        self.assertEqual(t.account_raw, R.raw)
        self.assertTrue(t.is_final())
        # Without the indexer head, or with the head still at the tx's own block, it is not final (fail closed).
        self.assertFalse(parse_transaction(toncenter_tx(hash=th)).is_final())
        self.assertFalse(parse_transaction(toncenter_tx(hash=th), head_seqno=40000000).is_final())
        self.assertEqual(t.in_msg.comment, "TP0000000000")
        self.assertEqual(t.in_msg.value_nano, 10 ** 9)
        self.assertEqual(t.in_msg.source_raw, P.raw)
        self.assertEqual(t.credit_nano, 10 ** 9)

    def test_numeric_finality_enforced_only_when_calibrated(self):
        d = toncenter_tx()
        d["finality"] = 1
        t = parse_transaction(d, head_seqno=40000005)
        self.assertEqual(t.finality_int, 1)
        self.assertTrue(t.is_final())  # uncalibrated: masterchain inclusion + head margin decide
        try:
            configure_finality(1, 2)
            self.assertFalse(t.is_final())
            d["finality"] = 2
            self.assertTrue(parse_transaction(d, head_seqno=40000005).is_final())
        finally:
            configure_finality(1, None)
        d["finality"] = "confirmed"  # streaming-style string: only "finalized" is irreversible
        self.assertFalse(parse_transaction(d, head_seqno=40000005).is_final())

    def test_missing_fields_fail_closed(self):
        d = toncenter_tx()
        del d["mc_block_seqno"]
        self.assertFalse(parse_transaction(d).is_final())
        d2 = toncenter_tx()
        d2["description"] = {}
        t = parse_transaction(d2)
        self.assertIsNone(t.aborted)
        self.assertIsNone(parse_transaction({"hash": "x"}))

    def test_bounce_phase_detected(self):
        d = toncenter_tx()
        d["description"]["bounce"] = {"type": "ok"}
        self.assertTrue(parse_transaction(d).has_bounce_phase)


class ToncenterHttpTests(unittest.IsolatedAsyncioTestCase):
    async def test_requests_and_auth_header(self):
        seen = {}

        def handler(req: httpx.Request) -> httpx.Response:
            seen["path"] = req.url.path
            seen["key"] = req.headers.get("X-API-Key")
            seen["params"] = dict(req.url.params)
            return httpx.Response(200, json={"transactions": [toncenter_tx()]})

        tc = ToncenterV3("tc", "https://toncenter.example", "k" * 20, transport=httpx.MockTransport(handler))
        txs = await tc.transactions_by_message("ab" * 32, "in")
        self.assertEqual(len(txs), 1)
        self.assertEqual(seen["path"], "/api/v3/transactionsByMessage")
        self.assertEqual(seen["key"], "k" * 20)
        self.assertEqual(seen["params"]["direction"], "in")
        await tc.aclose()

    async def test_head_is_read_first_and_failure_fails_closed(self):
        order = []

        def handler(req: httpx.Request) -> httpx.Response:
            order.append(req.url.path)
            if req.url.path == "/api/v3/masterchainInfo":
                return httpx.Response(200, json={"last": {"seqno": 40000003, "gen_utime": "1800000000"}})
            return httpx.Response(200, json={"transactions": [toncenter_tx()]})

        tc = ToncenterV3("tc", "https://t.example", None, transport=httpx.MockTransport(handler))
        txs = await tc.transactions_by_message("ab" * 32, "in")
        self.assertEqual(order, ["/api/v3/masterchainInfo", "/api/v3/transactionsByMessage"])
        self.assertEqual(txs[0].indexer_head_seqno, 40000003)
        self.assertTrue(txs[0].is_final())
        self.assertEqual(await tc.masterchain_head(), (40000003, 1800000000))
        await tc.aclose()

        def broken(req: httpx.Request) -> httpx.Response:
            if req.url.path == "/api/v3/masterchainInfo":
                return httpx.Response(500, json={})
            return httpx.Response(200, json={"transactions": [toncenter_tx()]})

        tc2 = ToncenterV3("tc2", "https://t.example", None, transport=httpx.MockTransport(broken))
        txs2 = await tc2.transactions_by_message("ab" * 32, "in")
        self.assertIsNone(txs2[0].indexer_head_seqno)
        self.assertFalse(txs2[0].is_final(), "unknown indexer head must never count as final")
        await tc2.aclose()

    async def test_error_mapping(self):
        codes = iter([429, 500, 401])

        def handler(req: httpx.Request) -> httpx.Response:
            c = next(codes)
            return httpx.Response(c, headers={"Retry-After": "2"} if c == 429 else {}, json={})

        tc = ToncenterV3("tc", "https://t.example", None, transport=httpx.MockTransport(handler))
        with self.assertRaises(ProviderError) as e1:
            await tc.account_state(R.raw)
        self.assertTrue(e1.exception.rate_limited)
        self.assertEqual(e1.exception.retry_after, 2.0)
        with self.assertRaises(ProviderError) as e2:
            await tc.account_state(R.raw)
        self.assertTrue(e2.exception.retryable)
        with self.assertRaises(ProviderError) as e3:
            await tc.account_state(R.raw)
        self.assertFalse(e3.exception.retryable)
        await tc.aclose()

    async def test_get_public_key(self):
        key = bytes(range(32))

        def handler(req: httpx.Request) -> httpx.Response:
            body = json.loads(req.content)
            self.assertEqual(body["method"], "get_public_key")
            return httpx.Response(200, json={"exit_code": 0, "stack": [{"type": "num", "value": "0x" + key.hex()}]})

        tc = ToncenterV3("tc", "https://t.example", None, transport=httpx.MockTransport(handler))
        self.assertEqual(await tc.get_public_key(R.raw), key)
        await tc.aclose()


async def _nosleep(_):
    return None


class PoolTests(unittest.IsolatedAsyncioTestCase):
    async def test_failover_to_fallback(self):
        a, b = FakeChain("a"), FakeChain("b")
        a.down = True
        pool = ProviderPool([ProviderHandle(a, role="primary", rps=1000), ProviderHandle(b, role="fallback", rps=1000)],
                            sleep=_nosleep, retries_per_provider=1)
        _, used = await pool.call("account_transactions", R.raw, 0, 10)
        self.assertEqual(used, "b")
        self.assertEqual(a.calls.count("account_txs"), 2)

    async def test_all_down_raises_and_circuit_opens(self):
        a = FakeChain("a")
        a.down = True
        pool = ProviderPool([ProviderHandle(a, rps=1000)], sleep=_nosleep, retries_per_provider=0, breaker_threshold=2)
        for _ in range(2):
            with self.assertRaises(AllProvidersFailed):
                await pool.call("account_transactions", R.raw, 0, 10)
        self.assertEqual(pool.available(), [])
        with self.assertRaises(AllProvidersFailed):
            await pool.call("account_transactions", R.raw, 0, 10)
        self.assertEqual(a.calls.count("account_txs"), 2, "circuit must stop calls")

    async def test_finality_capable_filter(self):
        a = FakeChain("a")
        a.reports_finality = False
        pool = ProviderPool([ProviderHandle(a, rps=1000)], sleep=_nosleep)
        with self.assertRaises(AllProvidersFailed):
            await pool.call("account_transactions", R.raw, 0, 10, finality_capable=True)


class WidgetTests(unittest.TestCase):
    def test_size_limits(self):
        for html in (CHECKOUT_HTML, SIGN_HTML):
            check_widget(html)
            self.assertLess(compressed_size(html), 4096)
            self.assertLess(len(html.encode()), 32768)

    def test_profile_rules(self):
        for html in (CHECKOUT_HTML, SIGN_HTML):
            for banned in ("<input", "<script src", "fetch(", "XMLHttpRequest", "vh;", "<iframe", "alert("):
                self.assertNotIn(banned, html)

    def test_answer_and_chat_data_limits(self):
        it = Intent("id", "TP0000000000", "TP0000000000", 2, R.raw, 10 ** 30 - 1, "awaiting_payment",
                    matched_tx_hash="ab" * 32)
        self.assertLessEqual(len(PaymentEngine.chat_data(it).encode()), 1024)
        tx = {"transaction": {"valid_until": 4294967295, "network": "-239",
                              "messages": [{"address": R.friendly(), "amount": str(10 ** 30),
                                            "payload": build_comment_payload("TP0000000000")}]}}
        self.assertLessEqual(len(json.dumps(tx, separators=(",", ":")).encode()), 1024)
        self.assertLessEqual(len(("p:" + it.tracking_code).encode()), 64)
