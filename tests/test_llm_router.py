"""Tests for the router's fallback-degradation alerting.

No network: the notify call and state path are patched.
Run: python3 -m unittest discover tests
"""
import json
import os
import tempfile
import unittest
from unittest.mock import patch

import llm_router


class TestFallbackAlertDedup(unittest.TestCase):
    def setUp(self):
        fd, self.state_path = tempfile.mkstemp(suffix=".json")
        os.close(fd)
        os.unlink(self.state_path)
        self._patch = patch.object(llm_router, 'ALERT_STATE_PATH', self.state_path)
        self._patch.start()

    def tearDown(self):
        self._patch.stop()
        if os.path.exists(self.state_path):
            os.unlink(self.state_path)

    def test_alerts_once_per_model_per_day(self):
        with patch('notify.send_telegram', return_value=True) as send:
            llm_router._notify_fallback_once("claude-opus-4-8", "404")
            llm_router._notify_fallback_once("claude-opus-4-8", "404 again")
        send.assert_called_once()
        self.assertIn("claude-opus-4-8", send.call_args[0][0])

    def test_different_models_alert_independently(self):
        with patch('notify.send_telegram', return_value=True) as send:
            llm_router._notify_fallback_once("claude-opus-4-8", "404")
            llm_router._notify_fallback_once("claude-haiku-4-5", "429")
        self.assertEqual(send.call_count, 2)

    def test_state_persists_across_calls(self):
        with patch('notify.send_telegram', return_value=True):
            llm_router._notify_fallback_once("claude-opus-4-8", "404")
        with open(self.state_path) as f:
            state = json.load(f)
        self.assertIn("claude-opus-4-8", state)

    def test_corrupt_state_file_still_alerts(self):
        with open(self.state_path, "w") as f:
            f.write("{not json")
        with patch('notify.send_telegram', return_value=True) as send:
            llm_router._notify_fallback_once("claude-opus-4-8", "404")
        send.assert_called_once()


class TestLineup(unittest.TestCase):
    def test_tiers_lead_with_current_claude(self):
        self.assertEqual(llm_router.TIERS["light"][0][0], "claude-haiku-5-5")
        self.assertEqual(llm_router.TIERS["standard"][0][0], "claude-sonnet-5-5")
        self.assertEqual(llm_router.TIERS["heavy"][0][0], "claude-opus-5-5")

    def test_claude_models_skip_temperature_and_get_room_to_think(self):
        # The 5.5 models 400 on a non-default temperature, and with no LangChain profile
        # max_tokens would fall back to 4096, shared with thinking.
        for build in (llm_router._haiku, llm_router._sonnet, llm_router._opus):
            m = build(0)
            self.assertIsNone(m.temperature)
            self.assertEqual(m.max_tokens, 16000)
            self.assertEqual(m.thinking["block_binding"]["prefix_mismatch_behavior"],
                             "drop_block")
            self.assertIn("thinking-binding-controls-2026-08-01", m.betas)


class TestKeyDuringAChatTurn(unittest.TestCase):
    def test_a_background_model_has_its_key_while_chat_holds_it_out_of_the_env(self):
        env = {k: v for k, v in os.environ.items() if k != "ANTHROPIC_API_KEY"}
        with patch.object(llm_router, "_API_KEY", "sk-kept"), patch.dict(os.environ, env, clear=True):
            for build in (llm_router._sonnet, llm_router._opus, llm_router._haiku):
                m = build(0)
                self.assertEqual(m._client.api_key, "sk-kept")      # what a request would carry
            self.assertNotIn("ANTHROPIC_API_KEY", os.environ)       # and chat stays off the API


class TestOpenModel(unittest.TestCase):
    def test_it_goes_only_to_hosts_that_keep_nothing_and_has_no_fallback(self):
        with patch.dict(os.environ, {"OPENROUTER_API_KEY": "k"}):
            m = llm_router._open_model("qwen/qwen4-35b-a3b", 0)
            built = llm_router.get_llm(model="qwen/qwen4-35b-a3b")
        self.assertEqual(m.extra_body["provider"], {"zdr": True, "data_collection": "deny"})
        self.assertIn("openrouter.ai", str(m.openai_api_base))
        self.assertFalse(hasattr(built.bound, "fallbacks"))

    def test_a_sealed_host_is_asked_for_by_name(self):
        with patch.dict(os.environ, {"TINFOIL_API_KEY": "k", "OPENROUTER_API_KEY": "other"}):
            m = llm_router._open_model("tinfoil/gpt-oss-120b", 0)
        self.assertEqual((m.model_name, str(m.openai_api_base)),
                         ("gpt-oss-120b", "https://inference.tinfoil.sh/v1"))
        self.assertEqual(m.openai_api_key.get_secret_value(), "k")
        with patch.dict(os.environ, {"TINFOIL_API_KEY": ""}):
            with self.assertRaisesRegex(ValueError, "TINFOIL_API_KEY"):
                llm_router.get_llm(model="tinfoil/gpt-oss-120b")

    def test_without_a_key_it_says_so(self):
        with patch.dict(os.environ, {"OPENROUTER_API_KEY": ""}):
            with self.assertRaisesRegex(ValueError, "OPENROUTER_API_KEY"):
                llm_router.get_llm(model="qwen/qwen4-35b-a3b")

    def test_no_tier_uses_one(self):
        names = [n for specs in llm_router.TIERS.values() for n, _ in specs]
        self.assertFalse([n for n in names if "/" in n])


class TestReplyText(unittest.TestCase):
    def test_skips_thinking_blocks(self):
        msg = type("M", (), {"content": [
            {"type": "thinking", "thinking": "", "signature": "sig"},
            {"type": "text", "text": '[{"id": 1}]'}]})()
        self.assertEqual(llm_router.reply_text(msg), '[{"id": 1}]')

    def test_plain_string_and_gemini_string_lists(self):
        self.assertEqual(llm_router.reply_text(type("M", (), {"content": "hi"})()), "hi")
        self.assertEqual(llm_router.reply_text(["a", "b"]), "ab")

    def test_no_text_is_empty_not_a_repr(self):
        self.assertEqual(llm_router.reply_text([{"type": "thinking", "thinking": ""}]), "")


if __name__ == '__main__':
    unittest.main()
