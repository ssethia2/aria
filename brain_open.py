"""The owner's chat on an open model (ARIA_MODEL), with the memory the subscription brain has.

The same LangGraph-shaped surface as brain_sdk.SubscriptionBrain, over the same state file, so
every interface works unchanged and the conversation carries over when the model is switched:
one conversation a day, the recent turns bridged into a new one, what she remembers about what
was just said, and whatever her background side has sent since. See ADR 0018.

A day's conversation, tool results and all, is held in this process's memory and never written
to disk; after a restart the next message starts from the bridge, as a new day's does.
"""
import uuid

from langchain_core.callbacks import BaseCallbackHandler
from langchain_core.messages import AIMessage, HumanMessage
from langgraph.checkpoint.memory import InMemorySaver

import brain_sdk

MAX_STEPS = 60          # graph steps in one turn: about 30 rounds of tools
BEFORE_LINES, BEFORE_CHARS = 6, 1500      # what the action check is shown of the talk so far


class _SayWhenItFails(BaseCallbackHandler):
    """Tells the user, once a day, that her model failed and the second one is answering. The
    router's own alert is lost when the agent gives the model its tools."""

    def on_llm_error(self, error, **kwargs):
        from llm_router import _notify_fallback_once, one_model
        print(f"[brain] the model failed: {type(error).__name__}: {str(error)[:200]}")
        try:
            _notify_fallback_once(one_model() or "the open model", str(error)[:300])
        except Exception as e:
            print(f"[brain] couldn't say so: {e}")


class OpenBrain(brain_sdk.Mirrored):
    KIND = "open"

    def __init__(self):
        from agent_core import build_graph
        self._saver = InMemorySaver()
        self._agent = build_graph(checkpointer=self._saver)
        self._live = set()

    def _can_resume(self, session: str) -> bool:
        return session in self._live

    def _forget(self, session: str):
        self._live.discard(session)
        self._saver.delete_thread(session)

    def _turn(self, thread_id: str, text: str):
        """One turn. Yields the model's steps as they happen, then its whole reply as the last
        message (a reply can come in parts, before a tool call and after it)."""
        from agent_core import clock_note, extract_text
        from cost_tracker import CostTrackingHandler
        prompt, session, n_notes = self._compose(thread_id, text)
        if session is None:
            for old in [s for s in self._live if s.startswith(f"{thread_id}:")]:
                self._forget(old)
            session = f"{thread_id}:{uuid.uuid4().hex[:8]}"
            self._live.add(session)
        asked = HumanMessage(content=f"<clock>{clock_note()}</clock>\n\n{prompt}", additional_kwargs={
            "said": text,
            "before": brain_sdk._recent_context(thread_id, BEFORE_LINES, BEFORE_CHARS)})
        cfg = {"configurable": {"thread_id": session}, "recursion_limit": MAX_STEPS,
               "callbacks": [CostTrackingHandler(), _SayWhenItFails()]}
        said = []
        try:
            for chunk in self._agent.stream({"messages": [asked]}, config=cfg,
                                            stream_mode="updates"):
                for update in (chunk or {}).values():
                    for m in (update or {}).get("messages", []) or []:
                        if not isinstance(m, AIMessage):
                            continue
                        words = str(extract_text(m.content) or "").strip()
                        if words:
                            said.append(words)
                        if m.tool_calls:
                            yield AIMessage(content="", tool_calls=m.tool_calls)
            if not said:
                raise RuntimeError("the model ended its turn without a reply")
        except BaseException:
            # Cut off in the middle, the conversation may hold a tool call with no result,
            # which the model's host refuses ever after. The next message starts a new one.
            self._forget(session)
            raise
        reply = brain_sdk._join_reply(said)
        self._keep(thread_id, text, reply, session, n_notes)
        yield AIMessage(content=reply)

    def invoke(self, payload, config=None):
        *_, last = self._turn(self._thread_of(config), self._text_of(payload))
        return {"messages": [last]}

    def stream(self, payload, config=None, stream_mode="updates"):
        for message in self._turn(self._thread_of(config), self._text_of(payload)):
            yield {"agent": {"messages": [message]}}

    def update_state(self, config, update):
        """Also tells the live conversation about an exchange the fast path answered for it."""
        super().update_state(config, update)
        pair = (update or {}).get("messages", [])
        if len(pair) == 2 and isinstance(pair[0], HumanMessage) and isinstance(pair[1], AIMessage):
            brain_sdk._queue_unsynced(self._thread_of(config), pair[0].content, pair[1].content)
