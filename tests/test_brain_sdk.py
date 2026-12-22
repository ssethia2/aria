"""Subscription brain (Claude Agent SDK facade): LangGraph-shaped surface, tool bridging,
guest isolation, env hygiene, and API fallback. Offline — the SDK's query() is mocked.

Run: python3 -m unittest discover tests
"""
import os
import json
import re
import tempfile
import unittest
from datetime import date, datetime, timedelta
from pathlib import Path
from unittest.mock import MagicMock, patch

from langchain_core.messages import AIMessage, HumanMessage
from langchain_core.tools import tool as lc_tool

import brain_sdk
from brain_sdk import SubscriptionBrain


@lc_tool
def fake_weather(city: str) -> str:
    """Get weather for a city."""
    return f"Sunny in {city}"


def _brain():
    return SubscriptionBrain(tools=[fake_weather])


class TempState(unittest.TestCase):
    def setUp(self):
        import memory
        self.d = tempfile.TemporaryDirectory()
        self.convo = Path(self.d.name) / "conversation.jsonl"
        self._p = patch.object(brain_sdk, "STATE_PATH", Path(self.d.name) / "state.json")
        self._c = patch.object(memory, "CONVERSATION_PATH", str(self.convo))
        self._r = patch.object(memory, "recall", return_value="")     # never his real store
        self._p.start(); self._c.start(); self._r.start()

    def tearDown(self):
        self._r.stop(); self._c.stop(); self._p.stop(); self.d.cleanup()

    def logged(self):
        import memory
        return [(e["user"], e["aria"]) for e in memory.load_exchanges()]


class TestFacade(TempState):
    def test_invoke_returns_langgraph_shape_and_mirrors_history(self):
        b = _brain()
        with patch.object(SubscriptionBrain, "_run_turn", return_value="It's sunny.") as rt:
            out = b.invoke({"messages": [HumanMessage(content="weather?")]},
                           config={"configurable": {"thread_id": "t1"}})
        self.assertEqual(out["messages"][-1].content, "It's sunny.")
        rt.assert_called_once_with("t1", "weather?")

    def test_get_update_state_roundtrip(self):
        b = _brain()
        cfg = {"configurable": {"thread_id": "t2"}}
        b.update_state(cfg, {"messages": [HumanMessage(content="hi"),
                                          AIMessage(content="hello")]})
        msgs = b.get_state(cfg).values["messages"]
        self.assertEqual([m.content for m in msgs], ["hi", "hello"])
        self.assertIsInstance(msgs[0], HumanMessage)
        self.assertIsInstance(msgs[1], AIMessage)

    def test_stream_yields_tool_notes_then_reply(self):
        b = _brain()

        def fake_run(thread, text, on_tool=None):
            on_tool("get_weather")
            return "Sunny."

        with patch.object(SubscriptionBrain, "_run_turn", side_effect=fake_run):
            chunks = list(b.stream({"messages": [HumanMessage(content="w?")]},
                                   config={"configurable": {"thread_id": "t3"}}))
        # first chunk: a message carrying .tool_calls (progress note)
        first = chunks[0]["agent"]["messages"][0]
        self.assertEqual(first.tool_calls[0]["name"], "get_weather")
        # last chunk: plain AI text = the reply
        last = chunks[-1]["agent"]["messages"][0]
        self.assertEqual(last.content, "Sunny.")
        self.assertFalse(getattr(last, "tool_calls", []))

    def test_mirror_capped(self):
        b = _brain()
        cfg = {"configurable": {"thread_id": "t4"}}
        for i in range(60):
            b.update_state(cfg, {"messages": [AIMessage(content=str(i))]})
        self.assertEqual(len(b.get_state(cfg).values["messages"]), brain_sdk.MIRROR_MAX)


class TestConversationMemory(TempState):
    """He walked her through a trip itinerary; two days later it was gone. Every exchange
    now goes to the conversation log that nightly compaction reads."""

    def test_subscription_and_fallback_exchanges_are_logged_engine_notes_are_not(self):
        b = _brain()
        cfg = {"configurable": {"thread_id": "t"}}

        def fake_query(prompt=None, options=None):
            async def gen():
                yield AssistantMessage("Noted: TP 202 on Nov 14.")
                yield ResultMessage("s1")
            return gen()

        def fake_anyio_run(fn):
            import asyncio
            asyncio.run(fn())

        with patch("claude_agent_sdk.query", fake_query), \
             patch.object(brain_sdk.anyio, "run", fake_anyio_run):
            b._run_turn("t", "Flying home on TP 202, Nov 14")
        b.update_state(cfg, {"messages": [AIMessage(content="📅 Interview in 59m")]})
        b.update_state(cfg, {"messages": [HumanMessage(content="what time?"),
                                          AIMessage(content="10 PM")]})
        self.assertEqual(self.logged(), [("Flying home on TP 202, Nov 14", "Noted: TP 202 on Nov 14."),
                                         ("what time?", "10 PM")])


class TestRecall(TempState):
    """The trip was in memory, but she went to email instead, found an unreadable
    confirmation, and guessed. What she knows now rides in with the message."""

    def _prompt(self, text):
        seen = {}

        def fake_query(prompt=None, options=None):
            seen["prompt"] = prompt

            async def gen():
                yield AssistantMessage("ok")
                yield ResultMessage("s1")
            return gen()

        def fake_anyio_run(fn):
            import asyncio
            asyncio.run(fn())

        with patch("claude_agent_sdk.query", fake_query), \
             patch.object(brain_sdk.anyio, "run", fake_anyio_run):
            _brain()._run_turn("t", text)
        return seen["prompt"]

    def test_what_she_knows_rides_in_with_the_message(self):
        import memory
        memory.recall.return_value = "- Porto to Lisbon is TP 202 on the TravelCo booking."
        prompt = self._prompt("change my flight from Porto to Lisbon")
        self.assertIn("<what_you_remember>", prompt)
        self.assertIn("TP 202", prompt)
        self.assertTrue(prompt.endswith("change my flight from Porto to Lisbon"))

    def test_nothing_remembered_adds_nothing(self):
        self.assertNotIn("<what_you_remember>", self._prompt("yes please"))


class TestBridging(unittest.TestCase):
    def test_lc_tool_bridged_with_name_and_schema(self):
        captured = {}

        def fake_sdk_tool(name, desc, schema):
            captured.update(name=name, desc=desc, schema=schema)
            return lambda f: ("bridged", f)

        with patch("claude_agent_sdk.tool", fake_sdk_tool):
            brain_sdk._bridge_tool(fake_weather)
        self.assertEqual(captured["name"], "fake_weather")
        self.assertIn("city", captured["schema"]["properties"])

    def test_env_strips_api_key(self):
        with patch.dict(os.environ, {"ANTHROPIC_API_KEY": "sk-ant-secret"}):
            env = brain_sdk._clean_env()
        self.assertNotIn("ANTHROPIC_API_KEY", env)

    def test_env_loads_tools_eagerly(self):
        # Deferred tool loading (ToolSearch) made the brain announce actions it never took
        # (evals: reschedule-in-place). Tools must be loaded up front.
        with patch.dict(os.environ, {"ENABLE_TOOL_SEARCH": "true"}):
            env = brain_sdk._clean_env()
        self.assertEqual(env["ENABLE_TOOL_SEARCH"], "false")

    def test_claude_code_s_own_memory_stays_out(self):
        # A developer's Claude Code notes for this folder reached her as context in an eval.
        self.assertEqual(brain_sdk._clean_env()["CLAUDE_CODE_DISABLE_AUTO_MEMORY"], "1")

    def test_a_dotenv_reload_while_building_options_does_not_reach_the_cli(self):
        # Live: a fresh process's first turn imported agent_core while building options;
        # llm_router's load_dotenv() put the key back and the turn billed the API.
        seen = {}
        b = SubscriptionBrain(tools=[fake_weather])
        real_options = b._options

        def options_that_reload_env(resume=None):
            os.environ["ANTHROPIC_API_KEY"] = "sk-ant-secret"
            return real_options(resume)

        def fake_query(prompt=None, options=None):
            seen["key_at_spawn"] = os.environ.get("ANTHROPIC_API_KEY", "ABSENT")

            async def gen():
                if False:
                    yield
            return gen()

        def fake_anyio_run(fn):
            import asyncio
            asyncio.run(fn())

        with tempfile.TemporaryDirectory() as d, \
             patch.object(brain_sdk, "STATE_PATH", Path(d) / "s.json"), \
             patch.dict(os.environ, {"ANTHROPIC_API_KEY": "sk-ant-secret"}), \
             patch.object(b, "_options", options_that_reload_env), \
             patch("claude_agent_sdk.query", fake_query), \
             patch.object(brain_sdk.anyio, "run", fake_anyio_run):
            with self.assertRaises(brain_sdk.BrainUnavailable):
                b._run_turn("t", "hi")
            self.assertEqual(seen["key_at_spawn"], "ABSENT")
            self.assertEqual(os.environ["ANTHROPIC_API_KEY"], "sk-ant-secret")

    def test_a_restated_answer_is_sent_once(self):
        first = ("Good to know — I'll stop treating Acme/Kim as cold outreach to ignore since "
                 "you're actively interviewing there. Want me to pull up her latest email?")
        again = ("Noted — you're actively interviewing with several companies, including Acme "
                 "via Kim Park. I'll stop flagging her emails as cold outreach. Want me to pull "
                 "up her latest message to see what she needs?")
        self.assertEqual(brain_sdk._join_reply([first, again]), again)
        self.assertEqual(brain_sdk._join_reply(["Marked it done.", "Also — Acme wants an interview."]),
                         "Marked it done.\n\nAlso — Acme wants an interview.")

    def test_cli_is_the_installed_claude_code_when_there_is_one(self):
        with tempfile.TemporaryDirectory() as d:
            cli = Path(d) / "claude"
            cli.write_text("#!/bin/sh\n"); cli.chmod(0o755)
            with patch.dict(os.environ, {"ARIA_CLAUDE_CLI": str(cli)}):
                self.assertEqual(brain_sdk._cli_path(), str(cli))
            with patch.dict(os.environ, {"ARIA_CLAUDE_CLI": ""}), \
                 patch.object(brain_sdk.shutil, "which", return_value=None), \
                 patch.object(brain_sdk.os.path, "expanduser", return_value=str(Path(d) / "none")):
                self.assertIsNone(brain_sdk._cli_path())          # bundled CLI fallback

    def test_run_turn_pops_key_from_process_env_and_restores(self):
        # The SDK MERGES env over the parent process env, so the key must be gone from
        # os.environ itself during the call — and back afterwards (even when the turn
        # produces no reply and raises BrainUnavailable).
        seen = {}

        def fake_anyio_run(fn):
            seen["key_during_call"] = os.environ.get("ANTHROPIC_API_KEY", "ABSENT")
            seen["held_during_call"] = brain_sdk.holding_api_key()
            import healthcheck
            seen["doctor_during_call"] = healthcheck.check_secrets()[0]

        b = SubscriptionBrain(tools=[fake_weather])
        with tempfile.TemporaryDirectory() as d, \
             patch.object(brain_sdk, "STATE_PATH", Path(d) / "s.json"), \
             patch.dict(os.environ, {"ANTHROPIC_API_KEY": "sk-ant-secret", "TELEGRAM_BOT_TOKEN": "123:abc"}), \
             patch.object(brain_sdk.anyio, "run", fake_anyio_run):
            with self.assertRaises(brain_sdk.BrainUnavailable):
                b._run_turn("t", "hi")           # no reply collected -> unavailable
            self.assertEqual(seen["key_during_call"], "ABSENT")     # gone during the call
            self.assertEqual(os.environ["ANTHROPIC_API_KEY"], "sk-ant-secret")  # restored
            # Her health check, run as a tool mid-turn, still knows the key is configured.
            self.assertTrue(seen["held_during_call"])
            self.assertNotEqual(seen["doctor_during_call"], "FAIL")
            self.assertFalse(brain_sdk.holding_api_key())


class TestToolSurface(unittest.TestCase):
    def test_session_gets_only_arias_tools(self):
        """A name blocklist let 17 newer Claude Code tools (CronCreate, PushNotification,
        SendMessage, Skill…) and the claude.ai connectors into her sessions."""
        opts = SubscriptionBrain(tools=[fake_weather])._options()
        self.assertEqual(opts.tools, [])                  # no built-in Claude Code tools
        self.assertTrue(opts.strict_mcp_config)           # no claude.ai / user MCP servers
        self.assertEqual(list(opts.mcp_servers), ["aria"])
        self.assertEqual(opts.setting_sources, [])        # no user/project settings or hooks
        self.assertEqual(opts.skills, [])
        self.assertEqual(opts.allowed_tools, ["mcp__aria__fake_weather"])


class TestRuntimeFallback(TempState):
    """Subscription rate limit / failure mid-flight -> the turn serves from the API agent."""

    def _api(self, reply="api says hi"):
        api = MagicMock()
        api.invoke.return_value = {"messages": [AIMessage(content=reply)]}
        api.stream.return_value = iter([{"agent": {"messages": [AIMessage(content=reply)]}}])
        return api

    def test_invoke_falls_back_to_api_and_alerts(self):
        b = _brain()
        api = self._api()
        cfg = {"configurable": {"thread_id": "fb1"}}
        with patch.object(SubscriptionBrain, "_run_turn",
                          side_effect=brain_sdk.BrainUnavailable("rate_limited")), \
             patch.object(brain_sdk, "_api_fallback_agent", return_value=api), \
             patch.object(brain_sdk, "_fallback_alert") as alert:
            out = b.invoke({"messages": [HumanMessage(content="hello")]}, config=cfg)
        self.assertEqual(out["messages"][-1].content, "api says hi")
        api.invoke.assert_called_once()               # served by the API agent
        alert.assert_called_once()                    # and the owner is told (never silent)
        # fast-path context mirror stays fresh even on fallback turns
        mirrored = [m.content for m in b.get_state(cfg).values["messages"]]
        self.assertEqual(mirrored, ["hello", "api says hi"])

    def test_stream_falls_back_to_api_chunks(self):
        b = _brain()
        api = self._api("streamed reply")
        with patch.object(SubscriptionBrain, "_run_turn",
                          side_effect=brain_sdk.BrainUnavailable("limit")), \
             patch.object(brain_sdk, "_api_fallback_agent", return_value=api), \
             patch.object(brain_sdk, "_fallback_alert"):
            chunks = list(b.stream({"messages": [HumanMessage(content="x")]},
                                   config={"configurable": {"thread_id": "fb2"}}))
        self.assertEqual(chunks[-1]["agent"]["messages"][0].content, "streamed reply")

    def test_fallback_agent_does_not_replay_history(self):
        # The fallback must not persist/replay the thread: continuity comes from the bridge.
        brain_sdk._fallback["agent"] = None
        try:
            with patch("agent_core.build_agent", return_value=MagicMock()) as build:
                brain_sdk._api_fallback_agent()
            self.assertIsNone(build.call_args.kwargs["checkpointer"])
            self.assertTrue(build.call_args.kwargs["force_api"])
        finally:
            brain_sdk._fallback["agent"] = None

    def test_consecutive_fallback_turns_stay_continuous(self):
        # Without a checkpointer, turn 2 must still see turn 1 via the mirror bridge.
        b = _brain()
        api = self._api("You have two replies open.")
        cfg = {"configurable": {"thread_id": "fb3"}}
        with patch.object(SubscriptionBrain, "_run_turn",
                          side_effect=brain_sdk.BrainUnavailable("auth")), \
             patch.object(brain_sdk, "_api_fallback_agent", return_value=api), \
             patch.object(brain_sdk, "_fallback_alert"):
            b.invoke({"messages": [HumanMessage(content="Which reply")]}, config=cfg)
            b.invoke({"messages": [HumanMessage(content="The first one")]}, config=cfg)
        second = api.invoke.call_args_list[1].args[0]["messages"][0].content
        self.assertIn("Which reply", second)
        self.assertIn("You have two replies open.", second)
        self.assertTrue(second.endswith("The first one"))

    def test_error_result_raises_unavailable(self):
        # A ResultMessage with no assistant reply (e.g. usage-limit error) must raise,
        # not answer "(no response)".
        def fake_run(fn):
            pass    # go() never collects a reply
        b = _brain()
        with patch.object(brain_sdk.anyio, "run", fake_run):
            with self.assertRaises(brain_sdk.BrainUnavailable):
                b._run_turn("t", "hi")

    def test_force_api_bypasses_subscription_brain(self):
        import agent_core
        with patch.dict(os.environ, {"ARIA_BRAIN": "subscription"}):
            agent = agent_core.build_agent(force_api=True)
        self.assertNotIsInstance(agent, SubscriptionBrain)


class TestFailureClassification(unittest.TestCase):
    def test_limit_phrasings(self):
        for r in ("Claude AI usage limit reached|1789000000",
                  "You've hit the rate limit", "limit will reset at 5pm",
                  "out of extra usage"):
            self.assertEqual(brain_sdk.classify_failure(r), "limit", r)

    def test_auth_phrasings(self):
        for r in ("Invalid API key · Please run /login",
                  "OAuth token has expired", "authentication_error",
                  "credential revoked", "You are logged out"):
            self.assertEqual(brain_sdk.classify_failure(r), "auth", r)

    def test_unknown_is_other(self):
        self.assertEqual(brain_sdk.classify_failure("success"), "other")
        self.assertEqual(brain_sdk.classify_failure(""), "other")

    def test_alert_message_carries_the_right_advice(self):
        sent = []
        with patch("notify.send_telegram", side_effect=lambda t: sent.append(t) or True):
            brain_sdk._fallback["alerted"] = None
            brain_sdk._fallback_alert("OAuth token has expired · Please run /login")
            brain_sdk._fallback["alerted"] = None
            brain_sdk._fallback_alert("Claude AI usage limit reached|1789")
        self.assertIn("/login", sent[0])                  # auth → tells him the fix
        self.assertIn("resets", sent[1])                  # limit → tells him to wait
        brain_sdk._fallback["alerted"] = None             # don't leak state to other tests


class TestHistoryBridge(TempState):
    """The two one-way bridges: fallback turns see recent subscription context; the next
    subscription turn absorbs the fallback exchanges."""

    def test_fallback_prompt_carries_recent_conversation(self):
        b = _brain()
        cfg = {"configurable": {"thread_id": "hb1"}}
        # seed the mirror with subscription-era turns
        b.update_state(cfg, {"messages": [HumanMessage(content="remind me about the dentist"),
                                          AIMessage(content="Tracked for Friday 3pm.")]})
        api = MagicMock()
        api.invoke.return_value = {"messages": [AIMessage(content="fallback reply")]}
        with patch.object(SubscriptionBrain, "_run_turn",
                          side_effect=brain_sdk.BrainUnavailable("limit")), \
             patch.object(brain_sdk, "_api_fallback_agent", return_value=api), \
             patch.object(brain_sdk, "_fallback_alert"):
            b.invoke({"messages": [HumanMessage(content="when was that again?")]}, config=cfg)
        sent = api.invoke.call_args[0][0]["messages"][0].content
        self.assertIn("<recent_conversation>", sent)
        self.assertIn("Tracked for Friday 3pm.", sent)     # sub-era context bridged in
        self.assertIn("when was that again?", sent)

    def test_next_subscription_turn_absorbs_fallback_gap_then_clears(self):
        b = _brain()
        cfg = {"configurable": {"thread_id": "hb2"}}
        api = MagicMock()
        api.invoke.return_value = {"messages": [AIMessage(content="It's Friday at 3pm.")]}
        with patch.object(SubscriptionBrain, "_run_turn",
                          side_effect=brain_sdk.BrainUnavailable("limit")), \
             patch.object(brain_sdk, "_api_fallback_agent", return_value=api), \
             patch.object(brain_sdk, "_fallback_alert"):
            b.invoke({"messages": [HumanMessage(content="when is the dentist?")]}, config=cfg)

        # subscription comes back (same day, session resumed): the prompt must carry the
        # missed exchange
        st = json.loads(brain_sdk.STATE_PATH.read_text())
        st["threads"]["hb2"].update(session_id="s1", session_day=date.today().isoformat())
        brain_sdk.STATE_PATH.write_text(json.dumps(st))
        prompts = []

        def fake_query(prompt=None, options=None):
            prompts.append(prompt)
            class _Gen:
                def __aiter__(self):
                    return self
                async def __anext__(self):
                    raise StopAsyncIteration
            return _Gen()

        def fake_anyio_run(fn):
            import asyncio
            asyncio.run(fn())

        with patch("claude_agent_sdk.query", fake_query), \
             patch.object(brain_sdk.anyio, "run", fake_anyio_run):
            with self.assertRaises(brain_sdk.BrainUnavailable):
                b._run_turn("hb2", "thanks!")     # no reply from fake query — but prompt sent
        self.assertIn("<missed_context>", prompts[0])
        self.assertIn("It's Friday at 3pm.", prompts[0])   # the fallback exchange
        self.assertIn("thanks!", prompts[0])

        # unsynced survives a FAILED sub turn (cleared only on success)
        with patch.object(brain_sdk, "STATE_PATH", brain_sdk.STATE_PATH):
            st = json.loads(brain_sdk.STATE_PATH.read_text())
        self.assertTrue(st["threads"]["hb2"]["unsynced"])


# Stand-ins named like the SDK's message classes (_run_turn dispatches on the class name).
class AssistantMessage:
    def __init__(self, text):
        self.content = [type("B", (), {"text": text})()]


class ResultMessage:
    def __init__(self, sid):
        self.session_id, self.is_error, self.subtype, self.result = sid, False, "success", ""


class TestDatesAndDailySessions(TempState):
    """Live bug (2026-10-16): on a Friday she put "monday" on the Monday already gone, said
    her clock was off, and — in one SDK session resumed since July (226K tokens/turn) —
    kept asking for the date days later."""

    def _turn(self, b, thread, text):
        seen = {}

        def fake_query(prompt=None, options=None):
            seen["prompt"], seen["resume"] = prompt, options.resume

            async def gen():
                yield AssistantMessage("ok")
                yield ResultMessage("sess-new")
            return gen()

        def fake_anyio_run(fn):
            import asyncio
            asyncio.run(fn())

        with patch("claude_agent_sdk.query", fake_query), \
             patch.object(brain_sdk.anyio, "run", fake_anyio_run), \
             patch.object(SubscriptionBrain, "_record_usage"):
            b._run_turn(thread, text)
        return seen

    def test_in_the_small_hours_tomorrow_means_the_day_already_begun(self):
        # 4:12 AM Thursday: "this needs to happen tomorrow" was filed for Friday.
        import agent_core

        def clock_at(hour):
            class Clock(datetime):
                @classmethod
                def now(cls, tz=None):
                    return datetime(2026, 11, 5, hour, 12)
            return Clock

        with patch.object(agent_core, "datetime", clock_at(4)):
            text = agent_core.build_system_message().content[1]["text"]
        self.assertIn('"tomorrow" means today (Thursday 2026-11-05)', text)
        with patch.object(agent_core, "datetime", clock_at(9)):
            self.assertNotIn("small hours", agent_core.build_system_message().content[1]["text"])

    def _seed(self, thread, **th):
        brain_sdk.STATE_PATH.write_text(json.dumps({"threads": {thread: th}}))

    def _state(self, thread):
        return json.loads(brain_sdk.STATE_PATH.read_text())["threads"][thread]

    def test_reply_keeps_text_from_before_and_after_a_tool_call(self):
        b = _brain()
        tool_use = type("B", (), {"name": "mcp__aria__read_email_thread"})()

        def fake_query(prompt=None, options=None):
            async def gen():
                first = AssistantMessage("Marked the Acme assessment done.")
                first.content.append(tool_use)
                yield first
                yield AssistantMessage("Also — Acme wants an interview.")
                yield ResultMessage("sess-1")
            return gen()

        def fake_anyio_run(fn):
            import asyncio
            asyncio.run(fn())

        with patch("claude_agent_sdk.query", fake_query), \
             patch.object(brain_sdk.anyio, "run", fake_anyio_run), \
             patch.object(SubscriptionBrain, "_record_usage"):
            reply = b._run_turn("multi", "you can see it was done right?")
        self.assertEqual(reply, "Marked the Acme assessment done.\n\nAlso — Acme wants an interview.")

    def test_stamp_format(self):
        self.assertEqual(brain_sdk.stamp(datetime(2026, 10, 16, 17, 5)), "[Fri 2026-10-16 5:05 PM]")
        self.assertEqual(brain_sdk.stamp(datetime(2026, 10, 22, 9, 30)), "[Thu 2026-10-22 9:30 AM]")

    def test_message_is_sent_as_is(self):
        # Claude Code injects the real date every turn; a stamp on the message made
        # replies terse in evals, so live messages go through untouched.
        seen = self._turn(_brain(), "new", "add hh call monday 9am")
        self.assertEqual(seen["prompt"], "add hh call monday 9am")

    def test_new_day_starts_a_fresh_session_bridged_from_the_mirror(self):
        yesterday = (date.today() - timedelta(days=1)).isoformat()
        self._seed("t", session_id="old", session_day=yesterday, messages=[
            {"type": "human", "content": "add hh call monday", "at": "2026-10-16T17:50"},
            {"type": "ai", "content": "Added for Monday 10/19."}])
        seen = self._turn(_brain(), "t", "thanks")
        self.assertIsNone(seen["resume"])                           # not the old session
        self.assertIn("<recent_conversation>", seen["prompt"])
        self.assertIn("[Fri 2026-10-16 5:50 PM] User: add hh call monday", seen["prompt"])
        self.assertIn("Aria: Added for Monday 10/19.", seen["prompt"])
        self.assertTrue(seen["prompt"].endswith("</recent_conversation>\n\nthanks"))
        th = self._state("t")
        self.assertEqual((th["session_id"], th["session_day"]), ("sess-new", date.today().isoformat()))

    def test_legacy_session_without_a_day_is_rotated(self):
        self._seed("t", session_id="since-july", messages=[{"type": "human", "content": "hi"}])
        self.assertIsNone(self._turn(_brain(), "t", "hello")["resume"])

    def test_same_day_resumes_without_a_bridge(self):
        self._seed("t", session_id="today-s", session_day=date.today().isoformat(),
                   messages=[{"type": "human", "content": "hi"}])
        seen = self._turn(_brain(), "t", "and tomorrow?")
        self.assertEqual(seen["resume"], "today-s")
        self.assertNotIn("<recent_conversation>", seen["prompt"])

    def test_engine_message_reaches_a_resumed_session(self):
        # Live: a heads-up went out, he answered "That's okay", and the resumed session —
        # which never saw the heads-up — replied "Got it. Anything else?"
        self._seed("t", session_id="today-s", session_day=date.today().isoformat(),
                   messages=[{"type": "human", "content": "hi"}])
        b = _brain()
        b.update_state({"configurable": {"thread_id": "t"}},
                       {"messages": [AIMessage(content="💡 Sam's birthday is tomorrow — want a draft?")]})
        seen = self._turn(b, "t", "yes please")
        self.assertEqual(seen["resume"], "today-s")
        self.assertIn("<sent_since_your_last_turn>", seen["prompt"])
        self.assertIn("Sam's birthday is tomorrow", seen["prompt"])
        self.assertTrue(seen["prompt"].endswith("</sent_since_your_last_turn>\n\nyes please"))
        self.assertEqual(self._state("t")["notes"], [])            # carried once, then cleared
        self.assertNotIn("<sent_since", self._turn(b, "t", "thanks")["prompt"])

    def test_new_session_sees_engine_messages_through_the_bridge_only(self):
        yesterday = (date.today() - timedelta(days=1)).isoformat()
        self._seed("t", session_id="old", session_day=yesterday,
                   messages=[{"type": "human", "content": "hi"}])
        b = _brain()
        b.update_state({"configurable": {"thread_id": "t"}},
                       {"messages": [AIMessage(content="⏰ Call Sam")]})
        seen = self._turn(b, "t", "done")
        self.assertIn("Aria: ⏰ Call Sam", seen["prompt"])
        self.assertNotIn("<sent_since", seen["prompt"])
        self.assertEqual(self._state("t")["notes"], [])

    def test_a_fallback_exchange_is_not_an_engine_note(self):
        _brain().update_state({"configurable": {"thread_id": "t"}}, {"messages": [
            HumanMessage(content="hi"), AIMessage(content="hello")]})
        self.assertNotIn("notes", self._state("t"))

    def test_mirror_entries_are_timestamped(self):
        self._turn(_brain(), "t", "hello")
        for m in self._state("t")["messages"]:
            datetime.fromisoformat(m["at"])                         # parseable timestamp
        b = _brain()
        b.update_state({"configurable": {"thread_id": "t"}}, {"messages": [AIMessage(content="x")]})
        self.assertIn("at", self._state("t")["messages"][-1])


class TestRouting(unittest.TestCase):
    def test_guest_never_gets_subscription_brain(self):
        import agent_core
        with patch.dict(os.environ, {"ARIA_BRAIN": "subscription"}):
            agent = agent_core.build_agent(guest=True)
        self.assertNotIsInstance(agent, SubscriptionBrain)

    def test_flag_off_uses_langgraph(self):
        import agent_core
        with patch.dict(os.environ, {"ARIA_BRAIN": ""}):
            agent = agent_core.build_agent()
        self.assertNotIsInstance(agent, SubscriptionBrain)

    def test_sdk_failure_falls_back_to_api_brain(self):
        import agent_core
        with patch.dict(os.environ, {"ARIA_BRAIN": "subscription"}), \
             patch.object(SubscriptionBrain, "__init__", side_effect=RuntimeError("no CLI")):
            agent = agent_core.build_agent()   # must not raise
        self.assertNotIsInstance(agent, SubscriptionBrain)


class TestBackgroundJobs(unittest.TestCase):
    """The daily tier: one question, on the owner's subscription, never a guest's."""
    def ask(self, asked, messages, during=lambda: None):
        seen = {}

        async def query(prompt, options):
            seen.update(prompt=prompt, options=options, key=os.environ.get("ANTHROPIC_API_KEY"))
            during()
            for m in messages:
                yield m
        with patch("claude_agent_sdk.query", query), patch("cost_tracker.record"), \
                patch.dict(os.environ, {"ANTHROPIC_API_KEY": "sk-ant-secret"}):
            try:
                seen["reply"] = brain_sdk.answer(asked).content
            finally:
                seen["key_after"] = os.environ.get("ANTHROPIC_API_KEY")
        return seen

    @staticmethod
    def result(text, is_error=False):
        return type("ResultMessage", (), {"result": text, "is_error": is_error, "usage": {}})()

    def test_a_question_is_answered_with_no_tools_no_key_and_nothing_kept(self):
        from langchain_core.messages import HumanMessage, SystemMessage
        from langchain_core.prompts import PromptTemplate
        got = self.ask([SystemMessage("Be brief."), HumanMessage("Q?")], [self.result("[]")])
        self.assertEqual((got["reply"], got["prompt"], got["options"].system_prompt),
                         ("[]", "Q?", "Be brief."))
        self.assertEqual((got["key"], got["key_after"]), (None, "sk-ant-secret"))
        self.assertNotIn("ANTHROPIC_API_KEY", got["options"].env)
        self.assertEqual((got["options"].tools, got["options"].setting_sources), ([], []))
        self.assertIn("no-session-persistence", got["options"].extra_args)
        filled = PromptTemplate.from_template("News: {n}").invoke({"n": "x"})
        self.assertEqual(self.ask(filled, [self.result("ok")])["prompt"], "News: x")

    def test_a_limit_or_an_empty_reply_goes_to_the_next_model(self):
        from langchain_core.runnables import RunnableLambda
        for reply in (self.result("Claude AI usage limit reached", True), self.result("")):
            with self.assertRaises(brain_sdk.BrainUnavailable):
                self.ask("Q?", [reply])
        import llm_router
        with patch.object(brain_sdk, "answer", side_effect=brain_sdk.BrainUnavailable("limit")), \
                patch.object(llm_router, "_notify_fallback_once") as told, \
                patch.dict(os.environ, {"ARIA_BRAIN": "subscription"}), \
                patch.dict(llm_router.TIERS, {"daily": [
                    llm_router.TIERS["daily"][0], ("api", lambda t: RunnableLambda(lambda q: "from the API"))]}):
            self.assertEqual(llm_router.get_llm(tier="daily").invoke("Q?"), "from the API")
        self.assertIn("subscription", told.call_args.args[0])

    def test_only_the_owner_with_the_subscription_on_gets_it(self):
        import llm_router
        import tenant
        with patch.dict(os.environ, {"ARIA_BRAIN": "subscription"}):
            self.assertTrue(llm_router._on_subscription())
            with patch.object(tenant, "is_guest", return_value=True):
                self.assertFalse(llm_router._on_subscription())
        with patch.dict(os.environ, {"ARIA_BRAIN": "api"}):
            self.assertFalse(llm_router._on_subscription())

    def test_a_job_overlapping_a_chat_neither_loses_nor_exposes_the_key(self):
        with patch.dict(os.environ, {"ANTHROPIC_API_KEY": "sk-ant-secret"}):
            chat, job = brain_sdk._without_api_key(), brain_sdk._without_api_key()
            chat.__enter__()
            job.__enter__()
            chat.__exit__(None, None, None)                 # the chat ends first
            self.assertNotIn("ANTHROPIC_API_KEY", os.environ)
            self.assertTrue(brain_sdk.holding_api_key())
            job.__exit__(None, None, None)
            self.assertEqual(os.environ["ANTHROPIC_API_KEY"], "sk-ant-secret")
            self.assertFalse(brain_sdk.holding_api_key())


if __name__ == "__main__":
    unittest.main()
