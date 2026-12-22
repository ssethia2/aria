"""Memory layer + LangChain memory tools (see docs/adr/0002, and 0008 which retired Tier 3).

Tier 0: static profile.json. Tier 1: daily_scratchpad.txt (add_memory) and
daily_conversation.jsonl (every exchange with the owner, logged by brain_sdk).
Tier 2: ChromaDB semantic store (search_memory) — every durable fact, dated, uncapped,
embedded on this machine (embedder.py).
nightly_compaction.py moves Tier 1 into Tier 2 via store_facts().
"""
import datetime
import json
import os
import re
import uuid
import chromadb
from langchain_core.tools import tool
from langchain_core.runnables import RunnableConfig
from dotenv import load_dotenv

from tenant import (is_guest, get_current_user, safe_id, reset_current_user,
                    scope_from_config as _tenant_scope)

load_dotenv()

PROFILE_PATH = os.path.join(os.path.dirname(__file__), "profile.json")
DB_PATH = os.getenv("ARIA_MEMORY_DIR") or os.path.join(os.path.dirname(__file__), "chroma_db")
SCRATCHPAD_PATH = os.path.join(os.path.dirname(__file__), "daily_scratchpad.txt")
CONVERSATION_PATH = os.path.join(os.path.dirname(__file__), "daily_conversation.jsonl")

# --- Layer 1: Core Identity (Static Profile) ---

def load_profile():
    # Guests have no static owner profile — their personalization lives in their own memory.
    if is_guest():
        return {}
    if not os.path.exists(PROFILE_PATH):
        return {}
    with open(PROFILE_PATH, "r") as f:
        return json.load(f)

def save_profile(data):
    with open(PROFILE_PATH, "w") as f:
        json.dump(data, f, indent=4)
        
def update_profile(key, value):
    """Updates a specific key in the user's profile memory."""
    profile = load_profile()
    profile[key] = value
    save_profile(profile)
    print(f"✅ Basic Memory Updated: {key} -> {value}")


# Tag the proactivity engine uses when logging its actions to the scratchpad.
# Shared so engine.py writes it and the compaction filter's DISCARD rule matches on it.
ACTION_LOG_PREFIX = "[Aria proactive action"

# --- Layer 2: Semantic Memory (ChromaDB) ---

def _open_collection(name: str):
    """The collection `name`, holding vectors from the current embedding model. What an
    earlier model embedded is embedded again here, once, and the old collection is left as it
    was. Ids are kept, so a run that stopped halfway, or two at once, end up the same."""
    import embedder
    new = chroma_client.get_or_create_collection(name=f"{name}.{embedder.NAME}")
    if (new.metadata or {}).get("complete"):
        return new
    if name in {c.name for c in chroma_client.list_collections()}:
        got = chroma_client.get_collection(name).get(include=["documents", "metadatas"])
        print(f"[memory] re-embedding {len(got['ids'])} memories on this machine (once)…")
        for i in range(0, len(got["ids"]), _EMBED_BATCH):
            part = slice(i, i + _EMBED_BATCH)
            new.upsert(ids=got["ids"][part], documents=got["documents"][part],
                       embeddings=embeddings.embed_documents(got["documents"][part]),
                       metadatas=[m or None for m in got["metadatas"][part]])
    new.modify(metadata={"complete": True})
    return new


_EMBED_BATCH = 50

# Initialize ChromaDB correctly on first load
chroma_client = None
try:
    # Chroma reports usage to its maker (PostHog) unless told not to. Their memory store
    # doesn't phone anyone.
    from chromadb.config import Settings
    chroma_client = chromadb.PersistentClient(path=DB_PATH,
                                              settings=Settings(anonymized_telemetry=False))
    from embedder import LocalEmbeddings
    embeddings = LocalEmbeddings()
    collection = _open_collection("aria_memory")
except Exception as e:
    print(f"⚠️ Warning: Failed to initialize ChromaDB. Semantic memory disabled. Error: {e}")
    collection = None
    embeddings = None


def _guest_collection():
    """The current guest's OWN ChromaDB collection — isolated per user (`mem_<user>`)."""
    if chroma_client is None:
        return None
    return _open_collection(f"mem_{safe_id(get_current_user())}")

def _add_memory(fact: str) -> str:
    if is_guest():
        # Guests write straight into their own isolated collection (no shared scratchpad,
        # no compaction job — those are owner-only).
        col = _guest_collection()
        if col is None or embeddings is None:
            return "Memory isn't available right now."
        try:
            col.add(ids=[uuid.uuid4().hex], documents=[fact],
                    embeddings=embeddings.embed_documents([fact]))
            return f"Got it — I'll remember that: {fact}"
        except Exception as e:
            return f"Failed to add memory: {str(e)}"
    try:
        with open(SCRATCHPAD_PATH, "a") as f:
            f.write(fact + "\n")
        print(f"📝 Working Memory Added: {fact}")
        return f"Successfully remembered in working memory: {fact}"
    except Exception as e:
        return f"Failed to add memory: {str(e)}"


def log_exchange(user_text: str, reply: str, when=None):
    """Keep one exchange with the owner for tonight's compaction. Before this, only what
    she chose to add_memory outlived a session: a trip itinerary the user walked her through,
    flight numbers pasted in by hand, was gone two days later."""
    if is_guest() or not (user_text or "").strip():
        return
    when = when or datetime.datetime.now()
    try:
        with open(CONVERSATION_PATH, "a") as f:
            f.write(json.dumps({"at": when.isoformat(timespec="minutes"),
                                "user": user_text.strip(), "aria": (reply or "").strip()}) + "\n")
    except Exception as e:
        print(f"[memory] couldn't log exchange: {e}")


def load_exchanges(path=None) -> list:
    try:
        with open(path or CONVERSATION_PATH) as f:
            return [json.loads(line) for line in f if line.strip()]
    except FileNotFoundError:
        return []


_STOP = {"what", "when", "where", "which", "with", "from", "that", "this", "have", "about",
         "your", "does", "into", "were", "they", "them", "there", "booking", "details",
         "confirmation"}


def _matching_exchanges(query: str, limit: int = 3, min_hits: int = 1) -> list:
    """Not-yet-compacted exchanges that share the most words with the query, newest first
    among equals — the stretch between a session ending and tonight's compaction."""
    words = {w for w in re.findall(r"[a-z0-9]+", query.lower()) if len(w) >= 3} - _STOP
    if not words:
        return []
    scored = []
    for i, ex in enumerate(load_exchanges()):
        text = f"{ex.get('user', '')} {ex.get('aria', '')}".lower()
        hits = sum(1 for w in words if re.search(rf"\b{re.escape(w)}", text))
        if hits >= min_hits:
            scored.append((hits, i, ex))
    scored.sort(key=lambda t: (t[0], t[1]), reverse=True)
    return [ex for _, _, ex in scored[:limit]]


def recall(message: str, n_results: int = 5, min_words: int = 2) -> str:
    """What she'd remember unprompted on hearing this message: dated semantic matches plus
    not-yet-compacted exchanges. Given the trip in memory, she still never searched it: she
    went to email, found an unreadable confirmation, and guessed. "" when there's nothing,
    or the message is too thin to search on ("yes please"). A deliberate lookup passes
    min_words=1: "Acme" alone is a real query there."""
    if is_guest():
        return ""
    words = {w for w in re.findall(r"[a-z0-9]+", (message or "").lower()) if len(w) >= 4} - _STOP
    if len(words) < min_words:
        return ""
    lines = [f"- [{ex.get('at', '?')}] the user said: {ex.get('user', '')[:600]} / you said: "
             f"{ex.get('aria', '')[:600]}" for ex in _matching_exchanges(message, 2, min_hits=min(2, len(words)))]
    if collection is not None and embeddings is not None:
        try:
            res = collection.query(query_embeddings=[embeddings.embed_query(message)],
                                   n_results=n_results)
            docs = (res.get('documents') or [[]])[0]
            metas = (res.get('metadatas') or [[]])[0] or []
            for i, doc in enumerate(docs):
                added = (metas[i] or {}).get("added") if i < len(metas) else None
                lines.append(f"- {doc}" + (f" (noted {added})" if added else ""))
        except Exception as e:
            print(f"[memory] recall failed: {e}")
    return "\n".join(lines)


@tool
def add_memory(fact: str, config: RunnableConfig = None) -> str:
    """Use this tool to add a new memory, fact, preference, or event about the user.
    Provide a clear, detailed sentence (e.g., 'The user hates newsletters', 'The user is traveling to NY in July').
    """
    tok, refusal = _tenant_scope(config)
    if refusal:
        return refusal
    try:
        return _add_memory(fact)
    finally:
        if tok:
            reset_current_user(tok)

def fact_lines(text: str) -> list:
    """An LLM's one-fact-per-line output as a list: leading bullets/numbering and headings
    removed, nothing trimmed from the END (facts often end in a date or number)."""
    facts = []
    for line in (text or "").splitlines():
        line = re.sub(r"^\s*(?:[-*•]+|\d+[.)])\s*", "", line).strip()
        if line and not line.startswith("#"):
            facts.append(line)
    return facts


def _norm(text: str) -> str:
    return " ".join((text or "").lower().split())


def store_facts(facts, added: str, source: str = "compaction") -> int:
    """Embed owner facts into ChromaDB, each tagged with the date it was learned (`added`,
    YYYY-MM-DD) so search results show their age. Exact duplicates of a stored fact are
    skipped. All or nothing: everything is embedded before anything is written. Returns how
    many were stored; raises if ChromaDB is unavailable."""
    if collection is None or embeddings is None:
        raise RuntimeError("ChromaDB is unavailable")
    existing = {_norm(d) for d in collection.get(include=["documents"])["documents"]}
    new = []
    for fact in facts:
        fact = (fact or "").strip()
        if fact and _norm(fact) not in existing:
            existing.add(_norm(fact))
            new.append(fact)
    if not new:
        return 0
    vectors = embeddings.embed_documents(new)
    collection.add(ids=[uuid.uuid4().hex for _ in new], documents=new, embeddings=vectors,
                   metadatas=[{"added": added, "source": source} for _ in new])
    for fact in new:
        print(f"✓ Added to semantic memory: {fact}")
    return len(new)


def recent_facts(days: int = 7, today=None) -> list:
    """Owner facts learned in the last `days` days, oldest first."""
    if collection is None:
        return []
    cutoff = ((today or datetime.date.today()) - datetime.timedelta(days=days)).isoformat()
    got = collection.get(include=["documents", "metadatas"])
    rows = [((meta or {}).get("added", ""), doc)
            for doc, meta in zip(got["documents"], got["metadatas"])]
    return [doc for added, doc in sorted(rows) if added >= cutoff]


def _search_memory(query: str, n_results: int = 5) -> str:
    if is_guest():
        # Query ONLY this guest's collection — never the owner's scratchpad/collection.
        col = _guest_collection()
        if col is None or embeddings is None:
            return "No relevant memories found."
        try:
            res = col.query(query_embeddings=[embeddings.embed_query(query)], n_results=n_results)
            docs = res['documents'][0] if res.get('documents') else []
        except Exception as e:
            return f"[memory error: {str(e)}]"
        if not docs:
            return "No relevant memories found."
        return "What I remember:\n" + "\n".join(f"- {d}" for d in docs)

    output = []

    # 1. Working Memory (Scratchpad)
    if os.path.exists(SCRATCHPAD_PATH):
        with open(SCRATCHPAD_PATH, "r") as f:
            scratch_lines = [line.strip() for line in f.readlines() if line.strip()]
            if scratch_lines:
                output.append("Recent Working Memory (Today):")
                for line in scratch_lines:
                    output.append(f"- {line}")
                output.append("") # spacer
                
    # 1b. Earlier conversations not yet compacted (a new day's session can't see them)
    matches = _matching_exchanges(query)
    if matches:
        output.append("Earlier conversation (not yet in long-term memory):")
        for ex in matches:
            output.append(f"- [{ex.get('at', '?')}] User: {ex.get('user', '')[:1500]}\n"
                          f"  Aria: {ex.get('aria', '')[:1500]}")
        output.append("")

    # 2. Short-Term/Pointer Memory (ChromaDB)
    if collection is not None:
        try:
            vector = embeddings.embed_query(query)
            results = collection.query(
                query_embeddings=[vector],
                n_results=n_results
            )
            
            if results['documents'] and results['documents'][0]:
                output.append("Semantic Memory (Past):")
                metas = (results.get('metadatas') or [[]])[0] or []
                for i, doc in enumerate(results['documents'][0]):
                    added = (metas[i] or {}).get("added") if i < len(metas) else None
                    output.append(f"- {doc}" + (f" (noted {added})" if added else ""))
        except Exception as e:
            output.append(f"[ChromaDB Error: {str(e)}]")
            
    if not output:
        return "No relevant memories found."

    return "\n".join(output)


@tool
def search_memory(query: str, n_results: int = 5, config: RunnableConfig = None) -> str:
    """Use this tool to search the user's semantic memory for relevant facts or past events.
    Provide a search query (e.g., 'Does the user like coffee?', 'travel plans').
    Memories show when they were noted; when two conflict, trust the newer one.
    """
    tok, refusal = _tenant_scope(config)
    if refusal:
        return refusal
    try:
        return _search_memory(query, n_results)
    finally:
        if tok:
            reset_current_user(tok)

