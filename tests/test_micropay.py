"""Pure checks of the micro-payment challenge amount (no network)."""
from __future__ import annotations

import unittest

from tonpay.services.micropay import ALLOWED_STEPS_NANO, new_amount_nano, unique_steps
from tests.fakes import settings


class MicroPayAmountTests(unittest.TestCase):
    def test_default_range_and_decimals(self):
        s = settings()
        self.assertEqual((s.micropay_base_nano, s.micropay_step_nano), (100_000_000, 1_000))
        self.assertEqual(unique_steps(1_000), 9_999)
        seen = {new_amount_nano(s.micropay_base_nano, s.micropay_step_nano) for _ in range(2_000)}
        self.assertTrue(all(100_001_000 <= a <= 109_999_000 and a % 1_000 == 0 for a in seen))
        self.assertGreater(len(seen), 1_500)  # random over 9999 values, not a constant

    def test_unique_part_is_always_below_one_hundredth(self):
        for step in ALLOWED_STEPS_NANO:
            for _ in range(300):
                a = new_amount_nano(100_000_000, step)
                self.assertTrue(0 < a - 100_000_000 < 10_000_000, (step, a))
                self.assertEqual(a % step, 0)
        self.assertEqual(unique_steps(1_000_000), 9)  # 3 decimals: 0.101 .. 0.109
