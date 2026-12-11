"""TON primitives against official vectors (docs.ton.org) and round-trip properties."""
from __future__ import annotations

import base64
import hashlib
import json
import unittest

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from tonpay.ton.address import Address, AddressError, parse_address, same_address, validate_user_address
from tonpay.ton.cell import Cell, CellBuilder, CellError, boc_from_base64, boc_to_base64, decode_b64, serialize_boc
from tonpay.ton.comment import build_comment_payload, normalize_comment, parse_comment_boc
from tonpay.ton.models import hash_to_hex
from tonpay.ton.signdata import (SignDataError, SignDataResult, build_signed_message, check_context, parse_sign_data,
                                 verify_signature)
from tonpay.ton.stateinit import parse_state_init, state_init_matches
from tonpay.ton.units import AmountError, format_ton, parse_ton_amount

DOC_ADDR = "UQBSzBN6cnxDwDjn_IQXqgU8OJXUMcol9pxyL-yLkpKzYpKR"  # from docs.ton.org message-lookup example
DOC_CELL = ("te6ccgEBAQEAVwAAqg+KfqVUbeTvKqB4h0AcnDgIAZucsOi6TLrfP6FcuPKEeTI6oB3fF/NBjyqtdov/KtutACCLqvfmyV9kH+P"
            "yo5lcsrJzJDzjBJK6fd+ZnbFQe4+XggI=")  # from docs.ton.org sign-data example


class AddressTests(unittest.TestCase):
    def test_official_address_parses_and_roundtrips(self):
        a, f = parse_address(DOC_ADDR)
        self.assertFalse(f.bounceable)
        self.assertEqual(a.friendly(bounceable=False), DOC_ADDR)
        self.assertEqual(parse_address(a.raw)[0], a)
        self.assertEqual(parse_address(a.friendly(bounceable=True))[0], a)
        self.assertEqual(parse_address(a.friendly(url_safe=False))[0], a)

    def test_checksum_and_format_errors(self):
        bad = DOC_ADDR[:-1] + ("A" if DOC_ADDR[-1] != "A" else "B")
        with self.assertRaises(AddressError):
            parse_address(bad)
        for v in ("", "0:xyz", "hello", "1:" + "0" * 64, DOC_ADDR + "A"):
            with self.assertRaises(AddressError):
                parse_address(v)

    def test_testnet_rejected_for_users(self):
        a, _ = parse_address(DOC_ADDR)
        with self.assertRaises(AddressError):
            validate_user_address(a.friendly(testnet=True))
        self.assertEqual(validate_user_address(a.friendly()), a)

    def test_same_address_across_forms(self):
        a, _ = parse_address(DOC_ADDR)
        self.assertTrue(same_address(a.raw, a.friendly()))
        self.assertTrue(same_address(a.raw.upper().replace("0X", "0x"), DOC_ADDR))
        self.assertFalse(same_address(None, DOC_ADDR))


class CellTests(unittest.TestCase):
    def test_empty_cell_hash_known_vector(self):
        self.assertEqual(Cell().hash().hex(), "96a296d224f285c67bee93c30f8a309157f0daa35dc5b87e410b78630a09cfc7")

    def test_official_boc_roundtrip_byte_exact(self):
        c = boc_from_base64(DOC_CELL)
        self.assertEqual(c.bit_len, 680)
        self.assertEqual(serialize_boc(c, with_crc=False), decode_b64(DOC_CELL))
        self.assertEqual(boc_from_base64(boc_to_base64(c)).hash(), c.hash())

    def test_tree_roundtrip_and_crc(self):
        leaf = CellBuilder().store_uint(5, 7).end()
        mid = CellBuilder().store_uint(1, 1).store_ref(leaf).store_ref(leaf).end()
        root = CellBuilder().store_bytes(b"root").store_ref(mid).end()
        raw = serialize_boc(root)
        self.assertEqual(boc_from_base64(base64.b64encode(raw).decode()).hash(), root.hash())
        corrupted = raw[:-5] + bytes([raw[-5] ^ 1]) + raw[-4:]
        with self.assertRaises(CellError):
            boc_from_base64(base64.b64encode(corrupted).decode())

    def test_garbage_rejected(self):
        for v in ("", "AAAA", base64.b64encode(b"\xb5\xee\x9c\x72\x01").decode()):
            with self.assertRaises(CellError):
                boc_from_base64(v)


class CommentTests(unittest.TestCase):
    def test_roundtrip(self):
        p = build_comment_payload("TP7KQ2M9XH4C")
        self.assertEqual(parse_comment_boc(p), "TP7KQ2M9XH4C")
        self.assertEqual(normalize_comment("  tp7kq2m9xh4c "), "TP7KQ2M9XH4C")

    def test_snake_and_non_comment(self):
        inner = CellBuilder().store_bytes(b" world").end()
        outer = CellBuilder().store_uint(0, 32).store_bytes(b"hello").store_ref(inner).end()
        self.assertEqual(parse_comment_boc(boc_to_base64(outer)), "hello world")
        jetton = CellBuilder().store_uint(0x0F8A7EA5, 32).store_uint(1, 64).end()
        self.assertIsNone(parse_comment_boc(boc_to_base64(jetton)))
        self.assertIsNone(parse_comment_boc("not-base64!"))

    def test_too_long(self):
        with self.assertRaises(ValueError):
            build_comment_payload("x" * 124)


def make_wallet():
    """Synthetic wallet: StateInit with code+data refs; address = hash(StateInit)."""
    priv = Ed25519PrivateKey.generate()
    pub = priv.public_key().public_bytes_raw()
    code = CellBuilder().store_bytes(b"synthetic-wallet-code").end()
    data = CellBuilder().store_uint(0, 32).store_bytes(pub).end()
    si = CellBuilder().store_uint(0b00110, 5).store_ref(code).store_ref(data).end()
    addr = Address(0, si.hash())
    return priv, pub, addr, boc_to_base64(si), boc_to_base64(code), code.hash().hex()


def sign(priv, addr, text, domain="bot123456789", ts=1_800_000_000):
    res = SignDataResult(b"\0" * 64, addr, ts, domain, "text", text, text.encode())
    sig = priv.sign(hashlib.sha256(build_signed_message(res)).digest())
    return json.dumps({"signature": base64.b64encode(sig).decode(), "address": addr.raw, "timestamp": ts,
                       "domain": domain, "payload": {"type": "text", "text": text}})


class SignDataTests(unittest.TestCase):
    def test_stateinit_derivation(self):
        _, _, addr, si, _, code_hash = make_wallet()
        info = state_init_matches(addr, si)
        self.assertEqual(info.code_hash.hex(), code_hash)
        other = parse_address(DOC_ADDR)[0]
        with self.assertRaises(ValueError):
            state_init_matches(other, si)
        self.assertIsNotNone(parse_state_init(si).data)

    def test_valid_signature(self):
        priv, pub, addr, *_ = make_wallet()
        res = parse_sign_data(sign(priv, addr, "challenge-1"))
        self.assertTrue(verify_signature(res, pub))
        check_context(res, expected_domain="bot123456789", expected_text="challenge-1",
                      wallet_address=addr.friendly(), now=1_800_000_010, max_age=900, not_before=1_799_999_000)

    def test_wrong_key_domain_payload_time(self):
        priv, pub, addr, *_ = make_wallet()
        res = parse_sign_data(sign(priv, addr, "challenge-1"))
        other = Ed25519PrivateKey.generate().public_key().public_bytes_raw()
        self.assertFalse(verify_signature(res, other))
        ctx = dict(expected_domain="bot123456789", expected_text="challenge-1", wallet_address=addr.raw,
                   now=1_800_000_010, max_age=900, not_before=1_799_999_000)
        for override in ({"expected_domain": "bot1"}, {"expected_text": "challenge-2"},
                         {"wallet_address": DOC_ADDR}, {"now": 1_800_002_000}, {"not_before": 1_800_000_500},
                         {"now": 1_799_990_000}):
            with self.assertRaises(SignDataError, msg=str(override)):
                check_context(res, **{**ctx, **override})

    def test_tampered_payload_fails(self):
        priv, pub, addr, *_ = make_wallet()
        obj = json.loads(sign(priv, addr, "challenge-1"))
        obj["payload"]["text"] = "challenge-X"
        self.assertFalse(verify_signature(parse_sign_data(json.dumps(obj)), pub))

    def test_malformed(self):
        for bad in ("", "{}", "[]", json.dumps({"signature": "AA==", "address": DOC_ADDR, "timestamp": 1,
                                                "domain": "d", "payload": {"type": "text", "text": "x"}})):
            with self.assertRaises(SignDataError):
                parse_sign_data(bad)


class UnitsAndHashes(unittest.TestCase):
    def test_amounts(self):
        self.assertEqual(parse_ton_amount("1.5"), 1_500_000_000)
        self.assertEqual(parse_ton_amount("۲٫۵"), 2_500_000_000)
        self.assertEqual(parse_ton_amount("0.000000001"), 1)
        for bad in ("0", "-1", "1e9", "1.0000000001", "abc", "", "1,2,3"):
            with self.assertRaises(AmountError, msg=bad):
                parse_ton_amount(bad)
        self.assertEqual(format_ton(1_500_000_000), "1.5")
        self.assertEqual(format_ton(10 ** 9), "1")

    def test_hash_normalization(self):
        h = "ab" * 32
        self.assertEqual(hash_to_hex(h.upper()), h)
        self.assertEqual(hash_to_hex(base64.b64encode(bytes.fromhex(h)).decode()), h)
        self.assertEqual(hash_to_hex(base64.urlsafe_b64encode(bytes.fromhex(h)).decode()), h)
        self.assertIsNone(hash_to_hex("zz"))
