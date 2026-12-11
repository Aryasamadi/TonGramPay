"""Pure rules: verifier outcomes, decisions and the state machine."""
from __future__ import annotations

import unittest

from tonpay.payments.decisions import decide
from tonpay.payments.states import REQUIRES_TX, TRANSITIONS, PaymentStatus as S, TransitionError, assert_transition
from tonpay.payments.verifier import Expected, Outcome, Verdict, consistent, evaluate_incoming, evaluate_sender
from tonpay.ton.models import configure_finality
from tests.fakes import FAKE_MC_SEQNO, h64, msg, rand_addr, tx

R = rand_addr("r").raw
P = rand_addr("p").raw
TON = 10 ** 9


def incoming(**kw):
    value = kw.pop("value", TON)
    comment = kw.pop("comment", "TP0000000000")
    src = kw.pop("src", P)
    bounced = kw.pop("bounced_msg", False)
    return tx(account=kw.pop("account", R), in_msg=msg(src=src, dst=R, value=value, comment=comment, bounced=bounced), **kw)


EXP = Expected(R, TON, "TP0000000000", P)


class VerifierTests(unittest.TestCase):
    def test_outcomes_matrix(self):
        cases = [
            (incoming(), Outcome.CONFIRMED),
            (incoming(value=TON - 1), Outcome.UNDERPAID),
            (incoming(value=TON + 1), Outcome.OVERPAID),
            (incoming(final=False), Outcome.NOT_FINAL),
            (incoming(emulated=True), Outcome.NOT_FINAL),
            (incoming(account=rand_addr("x").raw), Outcome.WRONG_DESTINATION),
            (incoming(src=rand_addr("y").raw), Outcome.WRONG_SENDER),
            (incoming(comment="TP1111111111"), Outcome.COMMENT_MISMATCH),
            (incoming(comment=None), Outcome.COMMENT_MISMATCH),
            (incoming(bounced_msg=True), Outcome.NOT_INCOMING),
            (incoming(bounce_phase=True, out_msgs=(msg(src=R, dst=P, value=TON - 5, bounced=True),)), Outcome.BOUNCED),
            (incoming(aborted=True), Outcome.NEEDS_REVIEW),
            (incoming(compute_skipped=True, compute_success=None), Outcome.NEEDS_REVIEW),
            (incoming(credit=None), Outcome.INSUFFICIENT_DATA),
            (tx(account=R, in_msg=None), Outcome.INSUFFICIENT_DATA),
            (tx(account=R, in_msg=msg(src=None, dst=R, value=None, external=True)), Outcome.NOT_INCOMING),
        ]
        for t, expected in cases:
            self.assertEqual(evaluate_incoming(t, EXP).outcome, expected)

    def test_finality_requires_committed_head_margin(self):
        self.assertEqual(evaluate_incoming(incoming(head=None), EXP).outcome, Outcome.NOT_FINAL)
        self.assertEqual(evaluate_incoming(incoming(head=FAKE_MC_SEQNO), EXP).outcome, Outcome.NOT_FINAL)
        self.assertEqual(evaluate_incoming(incoming(head=FAKE_MC_SEQNO + 1), EXP).outcome, Outcome.CONFIRMED)
        try:
            configure_finality(3, None)
            self.assertEqual(evaluate_incoming(incoming(head=FAKE_MC_SEQNO + 2), EXP).outcome, Outcome.NOT_FINAL)
            self.assertEqual(evaluate_incoming(incoming(head=FAKE_MC_SEQNO + 3), EXP).outcome, Outcome.CONFIRMED)
        finally:
            configure_finality(1, None)

    def test_comment_case_whitespace_tolerated(self):
        self.assertEqual(evaluate_incoming(incoming(comment=" tp0000000000 "), EXP).outcome, Outcome.CONFIRMED)

    def test_sender_checks(self):
        mh = h64("m")
        out = msg(src=P, dst=R, value=TON)
        ok = tx(account=P, in_msg=msg(src=None, dst=P, value=None, external=True, norm=mh), out_msgs=(out,))
        self.assertTrue(evaluate_sender(ok, wallet_raw=P, msg_hash_hex=mh, recipient_raw=R).ok)
        self.assertEqual(evaluate_sender(ok, wallet_raw=R, msg_hash_hex=mh, recipient_raw=R).outcome, Outcome.WRONG_SENDER)
        self.assertEqual(evaluate_sender(ok, wallet_raw=P, msg_hash_hex=h64("o"), recipient_raw=R).outcome,
                         Outcome.INSUFFICIENT_DATA)
        failed = tx(account=P, in_msg=ok.in_msg, out_msgs=(), aborted=True, compute_success=False)
        self.assertEqual(evaluate_sender(failed, wallet_raw=P, msg_hash_hex=mh, recipient_raw=R).outcome, Outcome.FAILED)
        other = tx(account=P, in_msg=ok.in_msg, out_msgs=(msg(src=P, dst=rand_addr("z").raw, value=TON),))
        self.assertEqual(evaluate_sender(other, wallet_raw=P, msg_hash_hex=mh, recipient_raw=R).outcome,
                         Outcome.WRONG_DESTINATION)
        two = tx(account=P, in_msg=ok.in_msg, out_msgs=(out, msg(src=P, dst=R, value=1)))
        self.assertEqual(evaluate_sender(two, wallet_raw=P, msg_hash_hex=mh, recipient_raw=R).outcome, Outcome.NEEDS_REVIEW)
        nf = tx(account=P, in_msg=ok.in_msg, out_msgs=(out,), final=False)
        self.assertEqual(evaluate_sender(nf, wallet_raw=P, msg_hash_hex=mh, recipient_raw=R).outcome, Outcome.NOT_FINAL)

    def test_consistency(self):
        a = incoming()
        self.assertTrue(consistent(a, a))
        b = tx(account=R, in_msg=msg(src=P, dst=R, value=TON + 1, comment="TP0000000000"), hash_hex=a.hash_hex, lt=a.lt)
        self.assertFalse(consistent(a, b))


class StateMachineTests(unittest.TestCase):
    def test_terminal_states_are_final(self):
        for s in (S.CONFIRMED, S.OVERPAID, S.DUPLICATE):
            self.assertEqual(TRANSITIONS[s], frozenset())
            with self.assertRaises(TransitionError):
                assert_transition(s, S.FAILED)

    def test_all_states_have_entry(self):
        self.assertEqual(set(TRANSITIONS), set(S))

    def test_decision_never_pays_without_tx(self):
        for o in (Outcome.CONFIRMED, Outcome.OVERPAID, Outcome.UNDERPAID):
            d = decide("submitted", False, Verdict(o, "x", TON, P), attested=True, allow_comment_only=False,
                       tx_present=False)
            self.assertIsNone(d.new_status)

    def test_decision_comment_only(self):
        d = decide("created", False, Verdict(Outcome.CONFIRMED, "x", TON, P), attested=False,
                   allow_comment_only=False, tx_present=True)
        self.assertEqual(d.new_status, S.MANUAL_REVIEW)
        self.assertEqual(d.identity, "unproven")
        d2 = decide("created", False, Verdict(Outcome.CONFIRMED, "x", TON, P), attested=False,
                    allow_comment_only=True, tx_present=True)
        self.assertEqual(d2.new_status, S.CONFIRMED)
        self.assertEqual(d2.identity, "unproven")

    def test_decision_duplicate(self):
        d = decide("confirmed", True, Verdict(Outcome.CONFIRMED, "x", TON, P), attested=True,
                   allow_comment_only=False, tx_present=True)
        self.assertTrue(d.child_duplicate)
        self.assertIsNone(d.new_status)

    def test_decision_overpaid_alerts_admin(self):
        d = decide("submitted", False, Verdict(Outcome.OVERPAID, "x", 2 * TON, P), attested=True,
                   allow_comment_only=False, tx_present=True)
        self.assertEqual(d.new_status, S.OVERPAID)
        self.assertIn(("admins", "admin_alert"), d.notify)
        ok = decide("submitted", False, Verdict(Outcome.CONFIRMED, "x", TON, P), attested=True,
                    allow_comment_only=False, tx_present=True)
        self.assertNotIn(("admins", "admin_alert"), ok.notify)

    def test_retry_never_changes_final_state(self):
        for st in ("created", "awaiting_payment", "pending_verification", "expired"):
            d = decide(st, False, Verdict(Outcome.NOT_FINAL, "x"), attested=True, allow_comment_only=False,
                       tx_present=True)
            self.assertIsNone(d.new_status)

    def test_requires_tx_set(self):
        self.assertIn(S.CONFIRMED, REQUIRES_TX)
        self.assertNotIn(S.MANUAL_REVIEW, REQUIRES_TX)
