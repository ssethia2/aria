"""Unified LLM factory with tiered, provider-fallback model chains (see docs/adr/0001).

Every module gets its model via get_llm(tier=...) — never a provider SDK directly. Four
tiers, each an ordered chain that falls through on error/rate-limit (LangChain
.with_fallbacks), so a quota wall or outage degrades instead of breaking:

  heavy    : Opus 5.5 -> Sonnet 5.5 -> Gemini   (agentic multi-step: browser, complex)
  standard : Sonnet 5.5 -> Opus 5.5 -> Gemini   (chat agent, insight, news, compaction)
  daily    : Sonnet 5.5 on the owner's Claude subscription, then the standard chain
             (the few bigger background jobs a day: the briefing, nightly compaction,
             reconcile; ADR 0015). Without ARIA_BRAIN=subscription it is standard.
  light    : Haiku 5.5 -> Gemini                (high-frequency screening + the chat
             fast-path: cheap, RELIABLE Haiku first. Gemini's free tier is only a
             fallback — its 20-requests/day cap is far too small to lead with, and
             doing so silently starved the agent down to free-tier scraps.)

Adding a provider (Groq/OpenRouter free models, etc.) = one more (name, factory) entry
in a chain; the fallback machinery is provider-agnostic.

When a chain link fails at invoke time the user is told via Telegram (once per model per
day) — EXCEPT the light tier, whose fall-through to free-tier Gemini is low-stakes and
stays silent. Model lineup current as of 2026-11.
"""
import json
import os
from datetime import date

from dotenv import load_dotenv
from langchain_anthropic import ChatAnthropic
from langchain_google_genai import ChatGoogleGenerativeAI

load_dotenv()

ALERT_STATE_PATH = os.path.join(os.path.dirname(__file__), "router_alerts.json")


# --- model factories ---
# The 5.5 models reject non-default sampling params (temperature only reaches Gemini), and
# always think (adaptive), so replies start with thinking blocks: read them with reply_text().
# LangChain has no profile for them and would cap max_tokens at 4096, which thinking eats
# into. The agent's system prompt is rebuilt every call (fresh clock), which changes the
# prefix a replayed thinking block is bound to: drop_block lets the API discard such a block
# instead of rejecting the request.
_THINKING = {"type": "adaptive", "block_binding": {"prefix_mismatch_behavior": "drop_block"}}
_BETAS = ["thinking-binding-controls-2026-08-01"]


# A subscription chat turn takes the key out of the environment while it runs (brain_sdk), so
# a background judge that built its model in that moment had none and fell to Gemini. The key
# is read once, here, and handed to the model.
_API_KEY = os.getenv("ANTHROPIC_API_KEY")


def _claude(model, effort):
    key = os.getenv("ANTHROPIC_API_KEY") or _API_KEY
    return ChatAnthropic(model=model, max_tokens=16000, effort=effort,
                         thinking=_THINKING, betas=_BETAS, **({"api_key": key} if key else {}))


def _opus(t):
    return _claude("claude-opus-5-5", "high")       # its default is medium


def _sonnet(t):
    return _claude("claude-sonnet-5-5", "high")


def _haiku(t):
    return _claude("claude-haiku-5-5", "medium")


def _gemini(t):
    return ChatGoogleGenerativeAI(model="gemini-2.5-flash", temperature=t)


def _open_model(model, t):
    """An open-weight model, by name. No tier uses one: the evals ask for one (--on).

    "tinfoil/gpt-oss-120b" runs on Tinfoil, inside hardware its operator can't read. This is
    the plain address, which is fine for invented scenarios; real data would need their client,
    which checks the hardware's proof before sending anything.

    Any other name is an OpenRouter id (e.g. "qwen/qwen4-35b-a3b"), only on hosts that keep
    nothing they are sent (zdr) and don't collect data; with none available the call fails
    rather than going elsewhere."""
    if model.startswith("tinfoil/"):
        key = os.getenv("TINFOIL_API_KEY")
        if not key:
            raise ValueError("TINFOIL_API_KEY is not set in .env")
        from langchain_openai import ChatOpenAI
        return ChatOpenAI(model=model.split("/", 1)[1], api_key=key, temperature=t,
                          base_url="https://inference.tinfoil.sh/v1", max_tokens=16000,
                          timeout=180)
    key = os.getenv("OPENROUTER_API_KEY")
    if not key:
        raise ValueError("OPENROUTER_API_KEY is not set in .env")
    from langchain_openai import ChatOpenAI
    return ChatOpenAI(model=model, api_key=key, base_url="https://openrouter.ai/api/v1",
                      temperature=t, max_tokens=16000, timeout=180,
                      extra_body={"provider": {"zdr": True, "data_collection": "deny"}})


def _subscription(t):
    from langchain_core.runnables import RunnableLambda
    import brain_sdk
    return RunnableLambda(brain_sdk.answer)


def _on_subscription() -> bool:
    """Whether this work may run on the owner's subscription: theirs alone, never a guest's."""
    import tenant
    return os.getenv("ARIA_BRAIN", "").lower() == "subscription" and not tenant.is_guest()


TIERS = {
    "heavy":    [("claude-opus-5-5", _opus), ("claude-sonnet-5-5", _sonnet),
                 ("gemini-2.5-flash", _gemini)],
    "standard": [("claude-sonnet-5-5", _sonnet), ("claude-opus-5-5", _opus),
                 ("gemini-2.5-flash", _gemini)],
    "light":    [("claude-haiku-5-5", _haiku), ("gemini-2.5-flash", _gemini)],
}


TIERS["daily"] = [("claude-sonnet-5-5 on your subscription", _subscription)] + TIERS["standard"]


def _notify_fallback_once(model_name: str, error: str):
    """Telegram the user that a chain link is failing — at most once per model per day."""
    today = date.today().isoformat()
    try:
        with open(ALERT_STATE_PATH) as f:
            state = json.load(f)
    except Exception:
        state = {}
    if state.get(model_name) == today:
        return
    state[model_name] = today
    try:
        with open(ALERT_STATE_PATH, "w") as f:
            json.dump(state, f, indent=2)
    except Exception as e:
        print(f"[router] couldn't persist alert state: {e}")
    from notify import send_telegram
    send_telegram(
        f"⚠️ Heads up: my model '{model_name}' is failing and I've switched to a fallback.\n\n"
        f"Error: {error}\n\n"
        f"I'll keep working, but if this persists the lineup in llm_router.py may need "
        f"updating (e.g. a retired model ID). I'll only mention this once today.")


def _with_failure_alert(model, model_name: str):
    def on_error(run, *args, **kwargs):
        error = str(getattr(run, "error", "unknown"))[:300]
        print(f"[router] {model_name} failed, falling back: {error}")    # every time, for the log
        try:
            _notify_fallback_once(model_name, error)
        except Exception as e:
            print(f"[router] fallback-alert hook failed: {e}")
    return model.with_listeners(on_error=on_error)


def _build_chain(specs, alert=True):
    """Init each (name, factory) spec, drop init failures, return anchor.with_fallbacks(rest).
    Non-last links get a failure-alert listener when alert=True (off for the light tier,
    whose free-primary is expected to fall through daily)."""
    models = []
    for name, build in specs:
        try:
            models.append((name, build()))
        except Exception as e:
            print(f"Warning: LLM init failed for {name}: {e}")
    if not models:
        raise ValueError("CRITICAL ERROR: No LLMs could be initialized. Check your API Keys in .env")
    wrapped = [
        _with_failure_alert(m, name) if (alert and i < len(models) - 1) else m
        for i, (name, m) in enumerate(models)
    ]
    anchor, fallbacks = wrapped[0], wrapped[1:]
    return anchor.with_fallbacks(fallbacks) if fallbacks else anchor


_whisper_model = None


def _get_whisper():
    """Lazy-load the local Whisper model (ARIA_WHISPER_MODEL: 'base' default, 'tiny' for
    slower CPUs). Downloads once, then cached."""
    global _whisper_model
    if _whisper_model is None:
        from faster_whisper import WhisperModel
        size = os.getenv("ARIA_WHISPER_MODEL", "base")
        _whisper_model = WhisperModel(size, device="cpu", compute_type="int8")
    return _whisper_model


def transcribe_audio(audio_bytes: bytes, mime_type: str = "audio/ogg") -> str:
    """Transcribe a voice recording. Local Whisper first (no quota, offline, private);
    Gemini multimodal as fallback. Lives here so provider access stays centralized."""
    import io
    try:
        segments, _info = _get_whisper().transcribe(io.BytesIO(audio_bytes))
        text = " ".join(s.text.strip() for s in segments).strip()
        if text:
            return text
        print("[stt] local whisper heard nothing; trying Gemini")
    except Exception as e:
        print(f"[stt] local whisper failed ({e}); falling back to Gemini")

    from google import genai
    from google.genai import types
    client = genai.Client(api_key=os.getenv("GEMINI_API_KEY"))
    response = client.models.generate_content(
        model="gemini-2.5-flash",
        config=types.GenerateContentConfig(
            system_instruction=(
                "You are a speech-to-text engine. Output the verbatim transcript of "
                "the audio and NOTHING else — no preamble, no commentary, no quotes."),
            temperature=0),
        contents=[types.Part.from_bytes(data=audio_bytes, mime_type=mime_type)])
    return (response.text or "").strip()


def describe_image(image_bytes: bytes, mime_type: str = "image/jpeg",
                   question: str = None) -> str:
    """Faithful vision transcription of an image — the eyes for interfaces whose brain path
    is text-only (photos over Telegram). STANDARD tier (Sonnet): light-tier vision proved
    unreliable on real photos (confidently described a salute as a 'jump and turn' — a wrong
    description poisons everything downstream). Cents per photo, correct beats cheap here.
    Lives in llm_router so provider access stays centralized (ADR 0001)."""
    import base64
    from langchain_core.messages import HumanMessage

    ask = ("Transcribe this photo faithfully for an assistant who cannot see it. Report "
           "OBSERVABLE facts: any text verbatim, colors, logos/badges, objects, people "
           "(appearance, clothing, pose — describe the pose literally rather than naming "
           "it), setting, amounts, dates. Mark anything uncertain as uncertain. Do NOT "
           "guess identities or interpret — the assistant will reason and search from "
           "your transcription."
           + (f"\nThe user's question about the photo (transcribe with this in mind, but "
              f"still facts-first): {question!r}" if question else ""))
    msg = HumanMessage(content=[
        {"type": "text", "text": ask},
        {"type": "image_url",
         "image_url": {"url": f"data:{mime_type};base64,"
                              f"{base64.b64encode(image_bytes).decode()}"}},
    ])
    return reply_text(get_llm(tier="standard").invoke([msg])).strip()


def reply_text(response) -> str:
    """The text of a model reply. Claude replies are often a list of blocks (thinking first
    on the 5.5 models); Gemini's are usually a plain string."""
    content = getattr(response, "content", response)
    if isinstance(content, list):
        return "".join(b.get("text", "") if isinstance(b, dict) else b for b in content
                       if isinstance(b, str) or (isinstance(b, dict) and b.get("type") == "text"))
    return content or ""


def get_llm(temperature=0, tier="standard", model=None):
    """Return a tiered ChatModel with built-in fallbacks. See module docstring for tiers.
    Carries a cost-tracking callback so every call's token usage is recorded (cost_tracker).
    model: an open-weight model to use instead of a tier, with no fallback, so what is
    measured is that model and never another answering for it."""
    if model:
        built = _open_model(model, temperature)
    else:
        if tier == "daily" and not _on_subscription():
            tier = "standard"
        specs = TIERS.get(tier, TIERS["standard"])
        chain = []
        for name, factory in specs:
            chain.append((name, lambda t=temperature, f=factory: f(t)))
        built = _build_chain(chain, alert=(tier != "light"))
    try:
        from cost_tracker import CostTrackingHandler
        return built.with_config(callbacks=[CostTrackingHandler()])
    except Exception as e:
        print(f"[router] cost tracking not attached: {e}")
        return built
