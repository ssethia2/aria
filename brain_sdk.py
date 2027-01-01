"""Subscription brain — Aria's interactive agent on the Claude Agent SDK.

Runs the OWNER's chat turns through Claude Code's login (Max subscription) instead of
API-billed LangChain calls: the same ~$0.06/cold-turn Sonnet work now draws from the
subscription's quota. Enabled with ARIA_BRAIN=subscription in .env; anything that fails
here falls back to the LangGraph/API brain in agent_core.build_agent().

Scope (the hybrid split, deliberate):
  - The OWNER's chat, and the few bigger background jobs a day that llm_router's "daily"
    tier names (`answer`, ADR 0015). The engine's small, constant checks and the quick
    fast-path stay on cheap API models, and GUESTS always get the API LangGraph agent —
    strangers must never draw from the owner's personal subscription.
  - The spawned CLI runs WITHOUT ANTHROPIC_API_KEY in its env: with a key present it
    silently bills the API instead of the subscription (probe: apiKeySource must be none).

Shape: a LangGraph-compatible facade — invoke / stream / get_state / update_state — so
telegram_bot, imessage_bot, interact, voice_live and webvoice owner-mode work unchanged.
Aria's LangChain tools are auto-bridged into an in-process SDK MCP server (no per-tool
rewrites); Claude Code's own built-in tools are disabled so her toolset stays exactly hers.
Conversation continuity uses SDK session resume (per thread, one session per day — a new
day starts fresh, bridged with the last few exchanges), plus a small local history mirror
to serve get_state/update_state (the fast-path's context + persistence).
"""
import contextlib
import os
import json
import re
import shutil
import threading
from datetime import date, datetime
from pathlib import Path
from types import SimpleNamespace

import anyio
from langchain_core.messages import AIMessage, HumanMessage

STATE_PATH = Path(os.path.join(os.path.dirname(__file__), "brain_sdk_state.json"))
_lock = threading.Lock()
_held_key = None   # the API key, while any call holds it out of the process env
_holders = 0       # how many calls are (a background job can overlap a chat turn)
_hold_lock = threading.Lock()


def holding_api_key() -> bool:
    """True while a subscription turn holds ANTHROPIC_API_KEY out of the process env (so
    the CLI it spawns can't bill it). The key is configured, only hidden: her own health
    check, run as a tool inside the turn, told them it was missing."""
    return _held_key is not None


def _take_key_out():
    """The key out of the process env, kept to put back. Safe to repeat: a module's
    load_dotenv() on first import can put it back in mid-call."""
    global _held_key
    with _hold_lock:
        _held_key = os.environ.pop("ANTHROPIC_API_KEY", None) or _held_key


@contextlib.contextmanager
def _without_api_key():
    """The SDK MERGES its env option over the parent environment (verified live:
    apiKeySource=ANTHROPIC_API_KEY leaked through _clean_env alone), so the key must be
    absent from the PROCESS env while the CLI spawns. The last call out puts it back. A
    background judge asking meanwhile still has its key: llm_router keeps its own copy."""
    global _held_key, _holders
    with _hold_lock:
        _holders += 1
    _take_key_out()
    try:
        yield
    finally:
        with _hold_lock:
            _holders -= 1
            if not _holders and _held_key is not None:
                os.environ["ANTHROPIC_API_KEY"] = _held_key
                _held_key = None


MIRROR_MAX = 40          # per-thread history mirror cap (fast-path context only)
MODEL = os.getenv("ARIA_SDK_MODEL", "sonnet")
MAX_TURNS = 30


def _load_state() -> dict:
    try:
        return json.loads(STATE_PATH.read_text())
    except Exception:
        return {}


def _save_state(state: dict):
    try:
        import token_store
        token_store.atomic_write_text(STATE_PATH, json.dumps(state))
    except Exception as e:
        print(f"[brain] state save failed: {e}")


def _clean_env() -> dict:
    """Subprocess env WITHOUT the API key — its presence flips billing to the API.

    Also loads Aria's tools UP FRONT (ENABLE_TOOL_SEARCH=false). With ~50 MCP tools Claude
    Code defers them behind a ToolSearch round-trip, and evals caught the deferred mode
    announcing actions it never took ("Done — moved to Monday" with no reschedule call:
    3 of 7 trials) — 0 of 5 with tools loaded eagerly, plus one less round-trip per turn.

    And no Claude Code auto-memory: her memory is her own (memory.py). With it on, the CLI
    read the notes a developer's Claude Code session keeps for this folder, and in an eval
    she blamed a missed reminder on "the move to the AWS server", which no tool had said."""
    env = {k: v for k, v in os.environ.items() if k != "ANTHROPIC_API_KEY"}
    env["ENABLE_TOOL_SEARCH"] = "false"
    env["CLAUDE_CODE_DISABLE_AUTO_MEMORY"] = "1"
    return env


def _cli_path():
    """The installed Claude Code, which updates itself, over the SDK's bundled copy, which
    is frozen at the SDK's release: bundled 2.1.207 refused Opus 5.5 and resolved "sonnet"
    to an older Sonnet. ARIA_CLAUDE_CLI overrides; None falls back to the bundled CLI."""
    for path in (os.getenv("ARIA_CLAUDE_CLI"), shutil.which("claude"),
                 os.path.expanduser("~/.local/bin/claude")):     # launchd's PATH is bare
        if path and os.path.isfile(path) and os.access(path, os.X_OK):
            return path
    return None


class BrainUnavailable(Exception):
    """The subscription turn produced no usable reply (rate limit, CLI/auth failure) —
    the caller should serve this turn from the API fallback agent instead of dying."""


CONTEXT_TURNS = 10   # mirror turns bridged into a fallback turn's prompt


def stamp(when=None) -> str:
    """'[Thu 2026-10-22 3:55 PM]' — dates each carried-over line in a new day's bridge, so
    old exchanges read as old. (Not put on live messages: Claude Code already injects the
    real date every turn, and a stamp in front of the message made replies terse.)"""
    when = when or datetime.now()
    return f"[{when.strftime('%a %Y-%m-%d')} {when.strftime('%I:%M %p').lstrip('0')}]"


def _mirror_entry(kind: str, content: str) -> dict:
    return {"type": kind, "content": content, "at": datetime.now().isoformat(timespec="minutes")}


def _recent_context(thread_id: str, limit: int = CONTEXT_TURNS, chars: int = 400) -> str:
    """The last few conversation turns from the unified mirror (both engines write it) —
    the bridge that lets a fallback turn, or a new day's session, pick up mid-conversation."""
    with _lock:
        mirror = _load_state().get("threads", {}).get(thread_id, {}).get("messages", [])

    def line(m):
        when = stamp(datetime.fromisoformat(m["at"])) + " " if m.get("at") else ""
        who = "User" if m.get("type") == "human" else "Aria"
        return f"{when}{who}: {(m.get('content') or '')[:chars]}"
    return "\n".join(line(m) for m in mirror[-limit:])


def _words(text: str) -> set:
    return set(re.findall(r"[a-z']{3,}", text.lower()))


def _join_reply(texts: list) -> str:
    """Every text block in order, minus one a later block restates. She'd answer, save a
    memory, then answer again ("Good to know — I'll stop treating…" / "Noted — I'll stop
    flagging…"), and the user got both."""
    kept = []
    for text in texts:
        new = _words(text)
        kept = [k for k in kept
                if not (new and _words(k) and
                        len(_words(k) & new) / min(len(_words(k)), len(new)) >= 0.5)]
        kept.append(text)
    return "\n\n".join(kept)


def _recall(text: str) -> str:
    try:
        import memory
        return memory.recall(text)
    except Exception as e:
        print(f"[brain] recall failed: {e}")
        return ""


def _remember(user_text: str, reply: str):
    """Into tonight's compaction, so it outlives today's session (memory.log_exchange)."""
    try:
        from memory import log_exchange
        log_exchange(user_text, reply)
    except Exception as e:
        print(f"[brain] couldn't log exchange for memory: {e}")


def _queue_unsynced(thread_id: str, user_text: str, reply: str):
    """Record a fallback-served exchange so the NEXT subscription turn can absorb it
    (the SDK session never saw it)."""
    with _lock:
        state = _load_state()
        th = state.setdefault("threads", {}).setdefault(thread_id, {})
        th.setdefault("unsynced", []).append(
            {"you": user_text[:400], "aria": (reply or "")[:400]})
        th["unsynced"] = th["unsynced"][-8:]
        _save_state(state)


_fallback = {"agent": None, "alerted": None}


def _api_fallback_agent():
    """Lazily built LangGraph/API agent used when the subscription can't serve a turn
    (force_api so this can never recurse back into the SDK brain).

    No checkpointer: each fallback turn starts fresh and gets its continuity from the
    mirror bridge (_recent_context). A persistent checkpointer replayed the thread's whole
    history every turn — four one-word fallback turns on 2026-08-31 sent 776K input tokens
    ($2.22) and left a 464 MB aria_checkpoints.db."""
    if _fallback["agent"] is None:
        from agent_core import build_agent
        _fallback["agent"] = build_agent(checkpointer=None, guest=False, force_api=True)
    return _fallback["agent"]


def classify_failure(reason: str) -> str:
    """'auth' | 'limit' | 'other' from the CLI's failure text — so the owner alert can say
    what to actually DO (re-login vs wait) instead of a generic shrug."""
    r = (reason or "").lower()
    if any(s in r for s in ("usage limit", "rate limit", "limit reached", "limit will reset",
                            "out of extra usage", "resets at")):
        return "limit"
    if any(s in r for s in ("login", "log in", "logged out", "authentication", "auth",
                            "credential", "api key", "unauthorized", "oauth", "expired",
                            "invalid_grant", "revoked", "please run /login")):
        return "auth"
    return "other"


def _fallback_alert(reason: str):
    """Tell the owner (once/day) that turns are being served on API billing — hitting the
    subscription limit should never silently turn back into a surprise API bill. The
    message names the likely cause and the fix (re-login vs wait it out)."""
    print(f"[brain] ⚠️ subscription turn failed ({reason}) — serving from the API fallback")
    today = date.today().isoformat()
    if _fallback["alerted"] == today:
        return
    _fallback["alerted"] = today
    kind = classify_failure(reason)
    if kind == "auth":
        advice = ("Looks like the Claude Code login expired — run /login in Claude Code "
                  "on the Mac and I'll switch back on your next message.")
    elif kind == "limit":
        advice = ("Looks like the subscription's rolling usage limit — nothing to do; "
                  "I'll switch back automatically once it resets.")
    else:
        advice = "I'll retry the subscription on each new message."
    try:
        from notify import send_telegram
        send_telegram("⚠️ Heads up: I couldn't use the subscription just now, so I'm "
                      f"answering on API billing for the moment. {advice}\n"
                      f"(Reason: {reason[:150]})")
    except Exception:
        pass


_alerted = {"date": None}


def _billing_alert(source: str):
    """A subscription-brain turn billed the API — the exact silent regression this whole
    feature exists to prevent. Log every time; Telegram the owner once per day."""
    print(f"[brain] ⚠️ apiKeySource={source} — this turn billed the API, not the subscription!")
    today = date.today().isoformat()
    if _alerted["date"] == today:
        return
    _alerted["date"] = today
    try:
        from notify import send_telegram
        send_telegram("⚠️ Heads up: my subscription brain is billing the API "
                      f"(apiKeySource={source}). Check Claude Code login / ARIA_BRAIN setup.")
    except Exception:
        pass


def _bridge_tool(lc_tool):
    """Wrap one LangChain tool as an SDK MCP tool (schema + name straight off the tool)."""
    from claude_agent_sdk import tool as sdk_tool

    schema = {"type": "object", "properties": dict(lc_tool.args or {})}

    async def handler(args, _lc=lc_tool):
        try:
            result = await anyio.to_thread.run_sync(lambda: _lc.invoke(dict(args or {})))
        except Exception as e:
            result = f"Tool error: {e}"
        return {"content": [{"type": "text", "text": str(result)}]}

    return sdk_tool(lc_tool.name, (lc_tool.description or lc_tool.name), schema)(handler)


JOB_MODEL = "claude-sonnet-5-5"     # what these jobs run on through the API too
JOB_SECONDS = 600


def _as_text(asked) -> tuple:
    """(system prompt, prompt) from what a LangChain model is invoked with: text, a filled-in
    template, or messages."""
    if isinstance(asked, str):
        return "", asked
    messages = asked.to_messages() if hasattr(asked, "to_messages") else asked
    parts = {True: [], False: []}
    for m in messages:
        text = m.content if isinstance(m.content, str) else "\n".join(
            b.get("text", "") for b in m.content if isinstance(b, dict))
        parts[m.type == "system"].append(text)
    return "\n\n".join(parts[True]), "\n\n".join(parts[False])


def answer(asked) -> AIMessage:
    """One background question on the owner's subscription: no tools, no memory, no session
    kept. Raises BrainUnavailable so the caller's next model answers instead."""
    from claude_agent_sdk import ClaudeAgentOptions, query
    system, prompt = _as_text(asked)
    opts = ClaudeAgentOptions(
        system_prompt=system or "Do exactly what the message asks, and return only that.",
        tools=[], strict_mcp_config=True, setting_sources=[], skills=[],
        disallowed_tools=["EndConversation"], model=JOB_MODEL, effort="high", max_turns=1,
        cli_path=_cli_path(), env=_clean_env(), cwd=os.path.dirname(os.path.abspath(__file__)),
        extra_args={"no-session-persistence": None})
    said = {"text": "", "error": ""}

    async def go():
        _take_key_out()
        with anyio.fail_after(JOB_SECONDS):
            async for msg in query(prompt=prompt, options=opts):
                kind = type(msg).__name__
                if kind == "SystemMessage" and getattr(msg, "subtype", "") == "init":
                    source = msg.data.get("apiKeySource")
                    if source and source != "none":
                        _billing_alert(source)
                elif kind == "ResultMessage":
                    SubscriptionBrain._record_usage(msg, JOB_MODEL)
                    text = str(getattr(msg, "result", "") or "")
                    said["error" if getattr(msg, "is_error", False) else "text"] = text
    try:
        with _without_api_key():
            anyio.run(go)
    except Exception as e:
        raise BrainUnavailable(said["error"][:300] or f"{type(e).__name__}: {str(e)[:200]}")
    if not said["text"].strip():
        raise BrainUnavailable(said["error"][:300] or "no reply from subscription")
    return AIMessage(content=said["text"])


class Mirrored:
    """The half of an owner's brain that doesn't depend on the model: one conversation a day,
    bridged from the mirror of recent turns, with what she remembers and what her background
    side has sent since. SubscriptionBrain runs it on Claude, OpenBrain on an open model."""

    KIND = None         # whose sessions these are: one brain can't resume the other's

    def _can_resume(self, session: str) -> bool:
        return True

    def _compose(self, thread_id: str, text: str):
        """(prompt, session to resume or None, how many engine notes it carries)."""
        today = date.today().isoformat()
        with _lock:
            state = _load_state()
            th = state.get("threads", {}).get(thread_id, {})
            # One SDK session per day. A session resumed since July re-read its whole history
            # every turn (226K tokens by 2026-10), and its own "my clock's off" from one
            # date slip kept her asking for the date days later. A new day starts fresh,
            # bridged from the mirror with each carried-over line dated.
            session = (th.get("session_id") if th.get("session_day") == today
                       and th.get("session_on", "claude") == self.KIND else None)
            if session is not None and not self._can_resume(session):
                session = None
            unsynced = list(th.get("unsynced", []))
            notes = list(th.get("notes", []))
            has_history = bool(th.get("messages"))

        prompt = text
        if session is None and has_history:
            prompt = (f"<recent_conversation>For continuity — your most recent exchanges with "
                      f"the user (context only, already answered):\n"
                      f"{_recent_context(thread_id)}</recent_conversation>\n\n{prompt}")
        elif unsynced:
            # Exchanges served by the API fallback while the subscription was limited are
            # absorbed into this turn's prompt, then cleared on success — so the SDK
            # session regains continuity instead of a hole. (A new session's mirror bridge
            # above already includes them.)
            gap = "\n".join(f"User: {u['you']}\nAria: {u['aria']}" for u in unsynced)
            prompt = (f"<missed_context>While you were unavailable, these exchanges were "
                      f"handled for you (already answered — context only, do not re-answer):"
                      f"\n{gap}</missed_context>\n\n{prompt}")
        if session is not None and notes:
            # What the engine texted them since this session's last turn. Without it a
            # resumed session never saw its own heads-up, so "yes" to "want me to draft
            # the thank-you?" landed on a session with no idea what it had offered.
            sent = "\n".join(f"{stamp(datetime.fromisoformat(n['at']))} {n['content'][:600]}"
                             for n in notes)
            prompt = (f"<sent_since_your_last_turn>Your background engine sent them these "
                      f"messages after your last exchange — the user may be replying to one:\n"
                      f"{sent}</sent_since_your_last_turn>\n\n{prompt}")

        remembered = _recall(text)
        if remembered:
            prompt = (f"<what_you_remember>Things you already know that may bear on this "
                      f"(dated; when two conflict, the newer wins). Use them before searching "
                      f"email, and don't recite them back unasked:\n{remembered}"
                      f"</what_you_remember>\n\n{prompt}")
        return prompt, session, len(notes)

    def _keep(self, thread_id: str, text: str, reply: str, session: str, n_notes: int):
        """The finished turn, into the mirror and tonight's memory."""
        with _lock:
            state = _load_state()
            th = state.setdefault("threads", {}).setdefault(thread_id, {})
            th["session_id"] = session
            th["session_day"] = date.today().isoformat()
            th["session_on"] = self.KIND
            th["unsynced"] = []          # the gap is absorbed — clear only on success
            # Drop only the notes this turn carried; one the engine sent mid-turn waits.
            th["notes"] = th.get("notes", [])[n_notes:]
            mirror = th.setdefault("messages", [])
            mirror.extend([_mirror_entry("human", text), _mirror_entry("ai", reply)])
            th["messages"] = mirror[-MIRROR_MAX:]
            _save_state(state)
        _remember(text, reply)

    @staticmethod
    def _thread_of(config) -> str:
        return ((config or {}).get("configurable", {}) or {}).get("thread_id", "default")

    @staticmethod
    def _text_of(payload) -> str:
        msgs = (payload or {}).get("messages", [])
        return getattr(msgs[-1], "content", "") if msgs else ""

    def get_state(self, config):
        with _lock:
            mirror = _load_state().get("threads", {}) \
                .get(self._thread_of(config), {}).get("messages", [])
        msgs = [HumanMessage(content=m["content"]) if m.get("type") == "human"
                else AIMessage(content=m["content"]) for m in mirror]
        return SimpleNamespace(values={"messages": msgs})

    def update_state(self, config, update):
        entries = []
        for m in (update or {}).get("messages", []):
            kind = "human" if isinstance(m, HumanMessage) else "ai"
            entries.append(_mirror_entry(kind, getattr(m, "content", "") or ""))
        if not entries:
            return
        with _lock:
            state = _load_state()
            th = state.setdefault("threads", {}).setdefault(self._thread_of(config), {})
            th["messages"] = (th.get("messages", []) + entries)[-MIRROR_MAX:]
            if all(e["type"] == "ai" for e in entries):
                # An engine message (no human turn): the live session hasn't seen it, so
                # it rides into the next turn's prompt (_run_turn).
                th["notes"] = (th.get("notes", []) + entries)[-8:]
            _save_state(state)
        # A fallback or quick-path exchange is still a conversation worth remembering.
        for said, answered in zip(entries, entries[1:]):
            if said["type"] == "human" and answered["type"] == "ai":
                _remember(said["content"], answered["content"])


class SubscriptionBrain(Mirrored):
    """LangGraph-shaped facade over the Claude Agent SDK. Owner-only."""

    KIND = "claude"

    def __init__(self, tools=None):
        from claude_agent_sdk import create_sdk_mcp_server  # raises if SDK missing
        if tools is None:
            from agent_core import build_tools
            tools = build_tools(guest=False)
        self._tool_names = [t.name for t in tools]
        self._server = create_sdk_mcp_server(
            name="aria", version="1.0.0", tools=[_bridge_tool(t) for t in tools])

    # ---- options / prompt -------------------------------------------------------

    def _system_prompt(self) -> str:
        from agent_core import build_system_message
        content = build_system_message().content
        if isinstance(content, list):
            return "\n\n".join(b.get("text", "") for b in content if isinstance(b, dict))
        return str(content)

    def _options(self, resume=None):
        from claude_agent_sdk import ClaudeAgentOptions
        return ClaudeAgentOptions(
            system_prompt=self._system_prompt(),
            mcp_servers={"aria": self._server},
            allowed_tools=[f"mcp__aria__{n}" for n in self._tool_names],
            # Aria's toolset stays exactly Aria's. A name blocklist missed 17 newer Claude Code
            # tools (CronCreate, PushNotification, SendMessage, Skill, Workflow…) plus the
            # claude.ai connectors and a skill listing — ~28K extra input tokens on every
            # turn (47.6K → 19.3K on a one-word probe). So: no built-in tools at all, only
            # the aria MCP server, no user/project settings, no skills.
            tools=[],
            disallowed_tools=["EndConversation"],
            strict_mcp_config=True,
            setting_sources=[],
            skills=[],
            permission_mode="bypassPermissions",   # unattended tool runs (same as LangGraph)
            model=MODEL,
            cli_path=_cli_path(),
            max_turns=MAX_TURNS,
            env=_clean_env(),
            cwd=os.path.dirname(__file__),
            resume=resume,
        )

    # ---- core turn --------------------------------------------------------------

    def _run_turn(self, thread_id: str, text: str, on_tool=None):
        """One agent turn via the SDK. Returns final reply text. Emits tool names to
        on_tool as they happen (for progress notes)."""
        from claude_agent_sdk import query

        prompt, session, n_notes = self._compose(thread_id, text)
        result = {"reply": None, "session_id": session}
        texts = []

        # Built BEFORE the key comes out of the env: building it imports agent_core, and a
        # module's load_dotenv() on first import put the key straight back (a fresh
        # process's first turn billed the API).
        opts = self._options(resume=session)

        async def go():
            # And again at the spawn itself, in case any first import since (another
            # thread's included) re-loaded .env.
            _take_key_out()
            async for msg in query(prompt=prompt, options=opts):
                t = type(msg).__name__
                if t == "SystemMessage" and getattr(msg, "subtype", "") == "init":
                    sid = msg.data.get("session_id")
                    if sid:
                        result["session_id"] = sid
                    src = msg.data.get("apiKeySource")
                    if src and src != "none":
                        _billing_alert(src)   # NOT on the subscription — never silent
                elif t == "AssistantMessage":
                    for b in msg.content:
                        if hasattr(b, "text") and getattr(b, "text", "").strip():
                            # Every text block, in order. Keeping only the last one dropped
                            # "Marked it done" when she went on to check something and wrote
                            # "Also — Acme wants an interview" after the tool call.
                            texts.append(b.text.strip())
                            result["reply"] = _join_reply(texts)
                        name = getattr(b, "name", None)
                        if name and on_tool:
                            on_tool(name.replace("mcp__aria__", ""))
                elif t == "ResultMessage":
                    sid = getattr(msg, "session_id", None)
                    if sid:
                        result["session_id"] = sid
                    result["is_error"] = getattr(msg, "is_error", False)
                    result["subtype"] = getattr(msg, "subtype", "") or ""
                    # The CLI's actual words ("Claude AI usage limit reached…", "Invalid
                    # API key", …). The SDK's structured error can be junk (empty errors +
                    # subtype "success" on error results), so THIS is the diagnostic.
                    result["result_text"] = str(getattr(msg, "result", "") or "")[:300]
                    self._record_usage(msg)

        try:
            with _without_api_key():
                anyio.run(go)
        except Exception as e:
            # Prefer the CLI's own result text (captured before it exited) — the SDK's
            # replacement exception can be uninformative ("error result: success").
            raise BrainUnavailable(result.get("result_text") or str(e)[:200])

        # No usable reply (rate limit, auth, CLI failure) → let the caller serve this
        # turn from the API fallback instead of answering "(no response)".
        if not result["reply"]:
            raise BrainUnavailable(result.get("result_text") or result.get("subtype")
                                   or "no reply from subscription")

        reply = result["reply"]
        self._keep(thread_id, text, reply, result["session_id"], n_notes)
        return reply

    @staticmethod
    def _record_usage(result_msg, model=MODEL):
        """Log the turn to cost_tracker under a subscription label (prices as $0 — the
        point — but calls/tokens stay visible in get_costs)."""
        try:
            import cost_tracker
            u = getattr(result_msg, "usage", None) or {}
            cost_tracker.record(f"subscription/{model}",
                                input_tokens=u.get("input_tokens", 0),
                                output_tokens=u.get("output_tokens", 0),
                                cache_read=u.get("cache_read_input_tokens", 0),
                                cache_creation=u.get("cache_creation_input_tokens", 0))
        except Exception:
            pass

    # ---- LangGraph-compatible surface -------------------------------------------

    @staticmethod
    def _bridged_payload(text: str, ctx: str):
        """The fallback turn's payload, carrying recent cross-engine context so the API
        agent picks up mid-conversation instead of amnesiac."""
        if not ctx:
            return {"messages": [HumanMessage(content=text)]}
        return {"messages": [HumanMessage(content=(
            f"<recent_conversation>For continuity — the most recent exchanges (from a "
            f"session this thread can't see):\n{ctx}</recent_conversation>\n\n{text}"))]}

    def invoke(self, payload, config=None):
        text = self._text_of(payload)
        thread = self._thread_of(config)
        try:
            reply = self._run_turn(thread, text)
            return {"messages": [AIMessage(content=reply)]}
        except BrainUnavailable as e:
            _fallback_alert(str(e))
            ctx = _recent_context(thread)          # read BEFORE this turn hits the mirror
            out = _api_fallback_agent().invoke(self._bridged_payload(text, ctx), config)
            try:
                from agent_core import extract_text
                reply_text = extract_text(out["messages"][-1].content)
                _queue_unsynced(thread, text, reply_text)   # next sub turn absorbs the gap
                self.update_state(config, {"messages": [
                    HumanMessage(content=text), AIMessage(content=reply_text)]})
            except Exception:
                pass
            return out

    def stream(self, payload, config=None, stream_mode="updates"):
        """Generator matching LangGraph's updates stream closely enough for the bots'
        progress notes: tool events yield messages carrying .tool_calls, then the final
        text yields as a plain AIMessage. On subscription failure the whole turn streams
        from the API fallback agent (its chunks ARE native LangGraph updates)."""
        events = []
        text = self._text_of(payload)
        thread = self._thread_of(config)
        try:
            reply = self._run_turn(thread, text,
                                   on_tool=lambda name: events.append(name))
        except BrainUnavailable as e:
            _fallback_alert(str(e))
            from agent_core import extract_text
            ctx = _recent_context(thread)
            final = None
            for chunk in _api_fallback_agent().stream(self._bridged_payload(text, ctx),
                                                      config=config, stream_mode=stream_mode):
                for _node, update in (chunk or {}).items():
                    if isinstance(update, dict):
                        for m in update.get("messages", []) or []:
                            if isinstance(m, AIMessage) and not (getattr(m, "tool_calls", None) or []):
                                t = extract_text(m.content)
                                if t and t.strip():
                                    final = t
                yield chunk
            if final:
                _queue_unsynced(thread, text, final)
                self.update_state(config, {"messages": [
                    HumanMessage(content=text), AIMessage(content=final)]})
            return
        for name in events:
            yield {"agent": {"messages": [
                AIMessage(content="", tool_calls=[{"name": name, "args": {},
                                                   "id": f"note-{name}"}])]}}
        yield {"agent": {"messages": [AIMessage(content=reply)]}}
