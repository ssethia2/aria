"""LLM cost tracking: price math, recording/aggregation, and usage capture from a response.
Offline. Run: python3 -m unittest discover tests
"""
import os
import subprocess
import sys
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import patch

import cost_tracker as ct


class TestPricing(unittest.TestCase):
    def test_current_models_priced(self):
        self.assertAlmostEqual(ct.estimate_cost("claude-haiku-5-5", 1_000_000, 1_000_000),
                               0.60, places=4)
        self.assertAlmostEqual(ct.estimate_cost("claude-sonnet-5-5", 1_000_000, 0), 2.0, places=4)
        # Sonnet 5.5 cache reads are $0.10/M, half the usual 0.1x of input
        self.assertAlmostEqual(ct.estimate_cost("claude-sonnet-5-5", 1_000_000, 0,
                                                cache_read=1_000_000), 0.10, places=4)

    def test_opus_input_output_rates(self):
        # 1M input @ $5, 1M output @ $25
        self.assertAlmostEqual(ct.estimate_cost("claude-opus-4-8", 1_000_000, 0), 5.0, places=4)
        self.assertAlmostEqual(ct.estimate_cost("claude-opus-4-8", 0, 1_000_000), 25.0, places=4)

    def test_gemini_free_tier_is_zero(self):
        self.assertEqual(ct.estimate_cost("gemini-2.5-flash", 500_000, 500_000), 0.0)

    def test_the_subscription_is_not_priced_as_the_api(self):
        self.assertEqual(ct.estimate_cost("subscription/claude-sonnet-5-5", 500_000, 500_000), 0.0)

    def test_unknown_model_is_zero_not_crash(self):
        self.assertEqual(ct.estimate_cost("some-future-model", 1000, 1000), 0.0)

    def test_cached_tokens_not_double_counted(self):
        # input_tokens is the TOTAL (cached + uncached); only the uncached part bills full.
        # 10000 total, 9500 cached-read -> 500 uncached @ $5/1M + 9500 @ 0.1x $5/1M.
        cost = ct.estimate_cost("claude-opus-4-8", 10000, 0, cache_read=9500)
        expected = 500 * 5/1e6 + 9500 * 5/1e6 * 0.1
        self.assertAlmostEqual(cost, expected, places=6)
        # must be far below charging all 10000 at full rate ($0.05)
        self.assertLess(cost, 0.01)

    def test_cache_read_is_cheap_creation_is_pricey(self):
        read = ct.estimate_cost("claude-opus-4-8", 0, 0, cache_read=1_000_000)
        creation = ct.estimate_cost("claude-opus-4-8", 0, 0, cache_creation=1_000_000)
        self.assertAlmostEqual(read, 5.0 * 0.1, places=4)      # 0.1x input
        self.assertAlmostEqual(creation, 5.0 * 2.0, places=4)  # 2x input (1h TTL)


class TestRecordAndSummary(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.TemporaryDirectory()
        self._p = patch.object(ct, "LOG_PATH", os.path.join(self.d.name, "cost_log.json"))
        self._p.start()

    def tearDown(self):
        self._p.stop(); self.d.cleanup()

    def test_record_accumulates_and_summary_totals(self):
        ct.record("claude-opus-4-8", input_tokens=1000, output_tokens=2000)
        ct.record("claude-opus-4-8", input_tokens=1000, output_tokens=0)
        ct.record("gemini-2.5-flash", input_tokens=10_000, output_tokens=10_000)
        s = ct.summary(7)
        self.assertEqual(s["by_model"]["claude-opus-4-8"]["calls"], 2)
        self.assertEqual(s["by_model"]["gemini-2.5-flash"]["usd"], 0.0)   # free tier
        # opus: input 2000*$5/1M + output 2000*$25/1M = 0.01 + 0.05 = 0.06
        self.assertAlmostEqual(s["by_model"]["claude-opus-4-8"]["usd"], 0.06, places=4)
        self.assertAlmostEqual(s["total_usd"], 0.06, places=4)

    def test_record_never_raises(self):
        with patch.object(ct, "estimate_cost", side_effect=RuntimeError("boom")):
            ct.record("claude-opus-4-8", 1, 1)   # must swallow, not raise


class TestSeveralProcesses(unittest.TestCase):
    """The bot, the briefing and eval runs write the same log."""
    def setUp(self):
        self.path = os.path.join(tempfile.mkdtemp(), "cost_log.json")

    def test_none_loses_what_another_wrote(self):
        code = ("import sys, cost_tracker as c; c.LOG_PATH = sys.argv[1]\n"
                "for _ in range(60): c.record(sys.argv[2], 1, 1)")
        root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        runs = [subprocess.Popen([sys.executable, "-c", code, self.path, f"m{i}"], cwd=root)
                for i in range(4)]
        self.assertEqual([r.wait(60) for r in runs], [0] * 4)
        with patch.object(ct, "LOG_PATH", self.path):
            got = ct.summary(1)["by_model"]
        self.assertEqual({m: v["calls"] for m, v in got.items()}, {f"m{i}": 60 for i in range(4)})

    def test_an_unreadable_log_is_kept_aside(self):
        with open(self.path, "w") as f:
            f.write('{"2026-12-01": {"m": ')
        with patch.object(ct, "LOG_PATH", self.path):
            ct.record("m", 1, 1)
            self.assertEqual(ct.summary(1)["by_model"]["m"]["calls"], 1)
        self.assertTrue(os.path.exists(self.path + ".broken"))


class TestUsageCapture(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.TemporaryDirectory()
        self._p = patch.object(ct, "LOG_PATH", os.path.join(self.d.name, "cost_log.json"))
        self._p.start()

    def tearDown(self):
        self._p.stop(); self.d.cleanup()

    def _result(self, usage, meta):
        msg = SimpleNamespace(usage_metadata=usage, response_metadata=meta)
        gen = SimpleNamespace(message=msg)
        return SimpleNamespace(generations=[[gen]], llm_output={})

    def test_handler_records_from_response(self):
        resp = self._result(
            {"input_tokens": 1000, "output_tokens": 500,
             "input_token_details": {"cache_read": 4000, "cache_creation": 0}},
            {"model": "claude-opus-4-8"})
        ct.CostTrackingHandler().on_llm_end(resp)
        s = ct.summary(1)
        m = s["by_model"]["claude-opus-4-8"]
        self.assertEqual(m["calls"], 1)
        self.assertEqual(m["cache_read"], 4000)

    def test_handler_missing_usage_is_noop(self):
        resp = self._result({}, {"model": "claude-opus-4-8"})
        ct.CostTrackingHandler().on_llm_end(resp)   # no usage → no crash, no record
        self.assertEqual(ct.summary(1)["by_model"], {})


if __name__ == "__main__":
    unittest.main()
