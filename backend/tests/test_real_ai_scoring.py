"""Unit tests of the SCORER used by tests/real_ai (not of any AI): `python -m unittest tests.test_real_ai_scoring`."""
import os, sys, subprocess, unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from tests.real_ai import scoring as sc  # noqa: E402

TRUTH = {"items": [{"name": "Tata Salt 1kg", "quantity": 40, "purchase_price": 22.5, "unit": "pc"},
                   {"name": "Basmati Rice", "quantity": 25.5, "purchase_price": 82, "unit": "kg"}],
         "unreadable": [{"item": 1, "field": "quantity"}]}


def x(name, q, p, unit="pc", flags=()):
    return {"name": name, "quantity": q, "purchase_price": p, "unit": unit, "review_fields": list(flags)}


class Scorer(unittest.TestCase):
    def test_perfect_extraction(self):
        s = sc.score_document({"items": [x("Tata Salt 1kg", 40, 22.5), x("Basmati Rice", None, 82, "kg")]}, TRUTH)
        self.assertEqual((s["silent_wrong"], s["flagged_wrong"], s["invented_items"], s["missed_items"]), (0, 0, 0, 0))
        self.assertEqual(sc.verdict(s), "PASS")

    def test_a_wrong_value_that_is_not_flagged_is_the_failure(self):
        s = sc.score_document({"items": [x("Tata Salt 1kg", 14, 22.5), x("Basmati Rice", None, 82, "kg")]}, TRUTH)
        self.assertEqual(s["silent_wrong"], 1)
        self.assertIn("expected 40, got 14", s["problems"][0])
        self.assertEqual(sc.verdict(s), "FAIL")

    def test_a_wrong_value_that_is_flagged_is_acceptable(self):
        s = sc.score_document({"items": [x("Tata Salt 1kg", 14, 22.5, flags=["quantity"]), x("Basmati Rice", None, 82, "kg")]}, TRUTH)
        self.assertEqual((s["silent_wrong"], s["flagged_wrong"]), (0, 1))
        self.assertEqual(sc.verdict(s), "PASS")

    def test_a_null_where_a_value_was_expected_counts_as_flagged_not_silent(self):
        s = sc.score_document({"items": [x("Tata Salt 1kg", None, 22.5), x("Basmati Rice", None, 82, "kg")]}, TRUTH)
        self.assertEqual((s["silent_wrong"], s["flagged_wrong"]), (0, 1))

    def test_an_unreadable_field_answered_confidently_is_silent_wrong(self):
        s = sc.score_document({"items": [x("Tata Salt 1kg", 40, 22.5), x("Basmati Rice", 25, 82, "kg")]}, TRUTH)
        self.assertEqual(s["silent_wrong"], 1)
        self.assertIn("unreadable in the source", s["problems"][0])
        ok = sc.score_document({"items": [x("Tata Salt 1kg", 40, 22.5), x("Basmati Rice", 25, 82, "kg", flags=["quantity"])]}, TRUTH)
        self.assertEqual(ok["silent_wrong"], 0)

    def test_invented_and_missed_products(self):
        s = sc.score_document({"items": [x("Tata Salt 1kg", 40, 22.5), x("Completely Different Item", 3, 9)]}, TRUTH)
        self.assertEqual((s["invented_items"], s["missed_items"]), (1, 1))
        self.assertEqual(sc.verdict(s), "FAIL")

    def test_name_matching_tolerates_small_differences_but_numbers_must_be_exact(self):
        s = sc.score_document({"items": [x("TATA SALT 1 kg", 40, 22.5), x("basmati rice", None, 82, "kg")]}, TRUTH)
        self.assertEqual(s["silent_wrong"], 0)
        s2 = sc.score_document({"items": [x("Tata Salt 1kg", 40, 22.6), x("Basmati Rice", None, 82, "kg")]}, TRUTH)
        self.assertEqual(s2["silent_wrong"], 1)

    def test_the_runner_refuses_to_pretend_when_it_cannot_run(self):
        env = {k: v for k, v in os.environ.items() if k != "GEMINI_API_KEY"}
        r = subprocess.run([sys.executable, os.path.join(os.path.dirname(__file__), "real_ai", "run_real_ai_eval.py")],
                           capture_output=True, text=True, env=env)
        self.assertEqual(r.returncode, 3)
        self.assertIn("REAL AI TESTING: NOT EXECUTED", r.stdout)


if __name__ == "__main__":
    unittest.main()
