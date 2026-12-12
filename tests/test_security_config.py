"""Secret handling: encryption at rest, redaction, rate limits, configuration validation, backups."""
from __future__ import annotations

import base64
import io
import logging
import unittest

from tonpay.config import ConfigError, Settings
from tonpay.security.crypto import CryptoError, SecretBox, generate_master_key, mask_secret
from tonpay.security.ratelimit import RateLimiter
from tonpay.security.redact import RedactingFilter, redact, register_secret
from tonpay.tools.backup import BackupError, Encryptor, decrypt_stream

TOKEN = "123456789:AAH" + "x" * 32


def env(**over):
    base = {"BOT_TOKEN": TOKEN, "DATABASE_URL": "postgresql://u:p@db/x", "MASTER_KEY": generate_master_key(),
            "ADMIN_IDS": "1,2", "BOT_MODE": "polling"}
    base.update(over)
    return base


class CryptoTests(unittest.TestCase):
    def test_roundtrip_and_context_binding(self):
        box = SecretBox(generate_master_key())
        blob = box.encrypt("secret-token", "provider-token:a")
        self.assertNotIn(b"secret-token", blob)
        self.assertEqual(box.decrypt(blob, "provider-token:a"), "secret-token")
        with self.assertRaises(CryptoError):
            box.decrypt(blob, "provider-token:b")

    def test_tamper_and_wrong_key(self):
        box = SecretBox(generate_master_key())
        blob = bytearray(box.encrypt("s", "c"))
        blob[-1] ^= 1
        with self.assertRaises(CryptoError):
            box.decrypt(bytes(blob), "c")
        with self.assertRaises(CryptoError):
            SecretBox(generate_master_key()).decrypt(box.encrypt("s", "c"), "c")

    def test_rotation_old_keys(self):
        old_k, new_k = generate_master_key(), generate_master_key()
        old = SecretBox(old_k, "k1")
        blob = old.encrypt("s", "c")
        new = SecretBox(new_k, "k2", {"k1": old_k})
        self.assertEqual(new.decrypt(blob, "c"), "s")
        self.assertEqual(new.key_id_of(new.encrypt("s", "c")), "k2")

    def test_bad_master_key(self):
        for bad in ("", "abc", base64.b64encode(b"short").decode()):
            with self.assertRaises(CryptoError):
                SecretBox(bad)

    def test_mask(self):
        self.assertEqual(mask_secret("abcdefghijklmnop"), "••••mnop")
        self.assertEqual(mask_secret("short"), "••••")


class RedactTests(unittest.TestCase):
    def test_bot_token_and_registered_secret(self):
        register_secret("my-very-secret-api-key")
        out = redact(f"url https://api.telegram.org/bot{TOKEN}/sendMessage key=my-very-secret-api-key")
        self.assertNotIn(TOKEN, out)
        self.assertNotIn("my-very-secret-api-key", out)

    def test_header_patterns(self):
        self.assertNotIn("abcdef123456", redact("X-API-Key: abcdef123456"))
        self.assertNotIn("abcdef123456", redact('"authorization": "abcdef123456"'))

    def test_logging_filter(self):
        stream = io.StringIO()
        h = logging.StreamHandler(stream)
        h.addFilter(RedactingFilter())
        lg = logging.getLogger("redact-test")
        lg.addHandler(h)
        lg.propagate = False
        lg.warning("token %s", TOKEN)
        self.assertNotIn(TOKEN, stream.getvalue())


class RateLimitTests(unittest.TestCase):
    def test_bucket(self):
        rl = RateLimiter(3, 1.0)
        self.assertEqual([rl.allow("u", now=0) for _ in range(4)], [True, True, True, False])
        self.assertTrue(rl.allow("u", now=1.1))
        self.assertTrue(rl.allow("other", now=0))


class ConfigTests(unittest.TestCase):
    def test_valid(self):
        s = Settings.from_env(env())
        self.assertEqual(s.bot_id, 123456789)
        self.assertEqual(s.sign_domain, "bot123456789")
        self.assertEqual(s.admin_ids, frozenset({1, 2}))
        self.assertFalse(s.allow_comment_only_confirmation)
        self.assertIn(TOKEN, s.secrets())
        self.assertEqual(s.report_review_after_seconds, 10800)
        self.assertGreaterEqual(s.deferred_wait_seconds, s.report_review_after_seconds)
        self.assertEqual(s.incomplete_data_review_seconds, 3600)
        self.assertEqual(s.finality_mc_margin, 1)
        self.assertIsNone(s.toncenter_finalized_value)
        self.assertEqual(s.indexer_lag_margin_seconds, 10)
        self.assertEqual((s.micropay_base_nano, s.micropay_step_nano), (100_000_000, 1_000))
        self.assertEqual(Settings.from_env(env(MICROPAY_STEP_NANO="10000")).micropay_step_nano, 10_000)
        self.assertEqual(Settings.from_env(env(TONCENTER_FINALIZED_VALUE="2")).toncenter_finalized_value, 2)

    def test_rejections(self):
        for over in ({"BOT_TOKEN": "bad"}, {"MASTER_KEY": "x"}, {"ADMIN_IDS": ""}, {"ADMIN_IDS": "a,b"},
                     {"DATABASE_URL": "mysql://x"}, {"TON_NETWORK_ID": "-3"}, {"ENABLE_USDT": "true"},
                     {"BOT_MODE": "webhook"}, {"BOT_MODE": "webhook", "WEBHOOK_PUBLIC_URL": "http://x",
                                               "WEBHOOK_SECRET": "x" * 32},
                     {"MIN_AMOUNT_NANO": "10", "MAX_AMOUNT_NANO": "5"},
                     {"REPORT_REVIEW_AFTER_SECONDS": "20000", "DEFERRED_MATCH_WAIT_SECONDS": "10000"},
                     {"REPORT_REVIEW_AFTER_SECONDS": "60"}, {"INCOMPLETE_DATA_REVIEW_SECONDS": "1"},
                     {"FINALITY_MC_MARGIN": "0"}, {"TONCENTER_FINALIZED_VALUE": "abc"},
                     {"INDEXER_LAG_MARGIN_SECONDS": "-1"}, {"MICROPAY_STEP_NANO": "5000"},
                     {"MICROPAY_BASE_NANO": "1000"}):
            with self.assertRaises(ConfigError, msg=str(over)):
                Settings.from_env(env(**over))

    def test_webhook_ok(self):
        s = Settings.from_env(env(BOT_MODE="webhook", WEBHOOK_PUBLIC_URL="https://bot.example.com",
                                  WEBHOOK_SECRET="A" * 32))
        self.assertEqual(s.mode, "webhook")


class BackupFormatTests(unittest.TestCase):
    PASS = "correct horse battery staple!"

    def _enc(self, data: bytes) -> bytes:
        out = io.BytesIO()
        e = Encryptor(self.PASS, out)
        for i in range(0, len(data), 7000):
            e.update(data[i:i + 7000])
        e.finish()
        return out.getvalue()

    def test_roundtrip(self):
        data = bytes(range(256)) * 9000  # > 2 MiB, multiple frames
        blob = self._enc(data)
        self.assertNotIn(data[:64], blob)
        self.assertEqual(b"".join(decrypt_stream(self.PASS, io.BytesIO(blob))), data)

    def test_wrong_passphrase_tamper_truncate(self):
        blob = self._enc(b"x" * 5000)
        with self.assertRaises(BackupError):
            list(decrypt_stream("wrong passphrase value!!", io.BytesIO(blob)))
        bad = bytearray(blob)
        bad[40] ^= 1
        with self.assertRaises(BackupError):
            list(decrypt_stream(self.PASS, io.BytesIO(bytes(bad))))
        with self.assertRaises(BackupError):
            list(decrypt_stream(self.PASS, io.BytesIO(blob[:-10])))

    def test_short_passphrase(self):
        with self.assertRaises(BackupError):
            Encryptor("short", io.BytesIO())
