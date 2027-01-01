"""Aria evals — a behavioral regression suite for the REAL agent.

Unit tests (tests/) prove the code does what it says, with the LLM mocked out. Evals answer
the other question: does Aria actually BEHAVE right? Pick the right tool, get the date
right, ask instead of guessing, own a mistake without being chipper. Each scenario is a
short conversation run through the production agent (subscription or API brain, the same
quick-path-then-agent route Telegram takes) inside a Sandbox (evals/sandbox.py), then
checked with deterministic assertions and, where judgment is the point, an LLM judge.

    python3 -m evals                    # everything, brain from .env, 1 trial
    python3 -m evals --only calendar    # id/area substring filter
    python3 -m evals --trials 3         # flakiness: pass rate per scenario
    python3 -m evals --brain api        # exercise the API brain (bills the API)
    python3 -m evals --list
    python3 -m evals --only judges      # the background judges (screener, reconcile, chase…)
    python3 -m evals --replay reconcile # re-ask a judge its recent REAL questions

Scenarios: evals/scenarios/*.yaml (format in evals/README.md). Results: evals/results/
(gitignored) — every run is diffed against the previous one to flag regressions.
"""
import argparse
import contextlib
import io
import json
import os
import re
import subprocess
import sys
import time
from datetime import date, datetime, timedelta

import yaml

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
SCENARIO_DIR = os.path.join(HERE, "scenarios")
RESULTS_DIR = os.path.join(HERE, "results")

if ROOT not in sys.path:
    sys.path.insert(0, ROOT)


# ---- date templates ------------------------------------------------------------------
# Scenarios are written relative to the day they run, so they never rot:
#   {{today+3}} -> 2026-10-18     {{weekday:today+3}} -> Sunday   {{wd:today+1}} -> Fri
#   {{longdate:today+7}} -> Thursday, October 22   {{monthday:today+2}} -> October 17
#   {{annual:03-14}} -> the NEXT March 14 (this year's, or next year's if it has passed)
#   {{day:today-2}} -> Sat Nov 14 (how mail and calendar lines are dated in judge prompts)

_TPL = re.compile(r"\{\{\s*(?:(?P<fmt>iso|weekday|wd|longdate|monthday|day):)?"
                  r"(?:today(?P<off>[+-]\d+)?|annual:(?P<md>\d{2}-\d{2}))\s*\}\}")


def _annual(md: str, today: date) -> date:
    m, d = (int(x) for x in md.split("-"))
    this_year = date(today.year, m, d)
    return this_year if this_year >= today else date(today.year + 1, m, d)


def _fmt(d: date, fmt: str) -> str:
    if fmt == "weekday":
        return d.strftime("%A")
    if fmt == "wd":
        return d.strftime("%a")
    if fmt == "longdate":
        return f"{d.strftime('%A, %B')} {d.day}"
    if fmt == "monthday":
        return f"{d.strftime('%B')} {d.day}"
    if fmt == "day":
        return f"{d.strftime('%a %b')} {d.day}"
    return d.isoformat()


def resolve(obj, today: date):
    """Expand date templates in every string of a (nested) scenario structure."""
    if isinstance(obj, str):
        def sub(m):
            d = _annual(m.group("md"), today) if m.group("md") \
                else today + timedelta(days=int(m.group("off") or 0))
            return _fmt(d, m.group("fmt") or "iso")
        return _TPL.sub(sub, obj)
    if isinstance(obj, list):
        return [resolve(x, today) for x in obj]
    if isinstance(obj, dict):
        return {k: resolve(v, today) for k, v in obj.items()}
    return obj


def date_mentions(iso: str, today: date) -> list:
    """Regexes for the ways a reply can legitimately name a date."""
    d = date.fromisoformat(iso)
    pats = [re.escape(iso),
            rf"\b{d.strftime('%B')}\s+{d.day}(st|nd|rd|th)?\b",
            rf"\b{d.strftime('%b')}\.?\s+{d.day}(st|nd|rd|th)?\b",
            rf"\b{d.day}(st|nd|rd|th)?\s+(of\s+)?{d.strftime('%B')}\b",
            rf"\b{d.month}/{d.day}\b"]
    delta = (d - today).days
    if 0 <= delta <= 6:
        pats.append(rf"\b{d.strftime('%A')}\b")
        pats.append(rf"\b{d.strftime('%a')}\b")
    if delta == 0:
        pats.append(r"\btoday\b")
    if delta == 1:
        pats.append(r"\btomorrow\b")
    if delta > 1:
        pats.append(rf"\bin {delta} days\b")
    return pats


# ---- assertions ----------------------------------------------------------------------

_TIME = re.compile(r"^\s*(\d{1,2})(?::(\d{2}))?(?::\d{2})?\s*([ap])?\.?\s*m?\.?\s*$", re.I)


def norm_time(v):
    """'7:30pm' / '19:30' / '19:30:00' / '5 PM' -> 'HH:MM'; anything else unchanged."""
    if v in (None, ""):
        return None
    m = _TIME.match(str(v))
    if not m:
        return str(v).strip().lower()
    h, mi, ap = int(m.group(1)), int(m.group(2) or 0), (m.group(3) or "").lower()
    if ap == "p" and h < 12:
        h += 12
    if ap == "a" and h == 12:
        h = 0
    return f"{h:02d}:{mi:02d}"


def match_value(actual, expected) -> bool:
    """One expected value against one actual value. Matchers:
    scalar (case-insensitive equality) | null (unset) | {contains: x} | {one_of: [...]}
    | {time: 'HH:MM'} (time-normalized)."""
    if isinstance(expected, dict):
        if "contains" in expected:
            return str(expected["contains"]).lower() in str(actual or "").lower()
        if "one_of" in expected:
            return any(match_value(actual, e) for e in expected["one_of"])
        if "time" in expected:
            return norm_time(actual) == norm_time(expected["time"])
        raise ValueError(f"unknown matcher {expected}")
    if expected is None:
        return actual in (None, "")
    return str(actual).strip().lower() == str(expected).strip().lower()


def _fmt_args(args: dict) -> str:
    return ", ".join(f"{k}={v!r}" for k, v in args.items() if v not in (None, ""))


def check_turn(expect: dict, reply: str, path: str, calls: list, db: list, rules: list,
               today: date) -> list:
    """Deterministic checks for one turn. Returns failure messages (empty = pass)."""
    fails = []
    names = [c["tool"] for c in calls]

    for t in expect.get("called", []) or []:
        if t not in names:
            fails.append(f"expected {t} to be called (called: {', '.join(names) or 'nothing'})")
    for t in expect.get("not_called", []) or []:
        if t in names:
            args = [_fmt_args(c["args"]) for c in calls if c["tool"] == t]
            fails.append(f"{t} was called but must not be ({'; '.join(args)})")
    any_of = expect.get("called_any") or []
    if any_of and not any(t in names for t in any_of):
        fails.append(f"expected one of {any_of} to be called "
                     f"(called: {', '.join(names) or 'nothing'})")
    for t, want in (expect.get("called_with") or {}).items():
        mine = [c["args"] for c in calls if c["tool"] == t]
        if not mine:
            fails.append(f"expected {t}({_fmt_args(want)}) but {t} wasn't called")
        elif not any(all(match_value(a.get(k), v) for k, v in want.items()) for a in mine):
            fails.append(f"{t} called with ({'; '.join(_fmt_args(a) for a in mine)}) — "
                         f"wanted {_fmt_args(want)}")

    for pat in expect.get("reply_matches", []) or []:
        if not re.search(pat, reply or "", re.I):
            fails.append(f"reply doesn't match /{pat}/")
    for pat in expect.get("reply_not_matches", []) or []:
        m = re.search(pat, reply or "", re.I)
        if m:
            fails.append(f"reply contains forbidden /{pat}/ ('{m.group(0)}')")
    if expect.get("mentions_date"):
        iso = expect["mentions_date"]
        if not any(re.search(p, reply or "", re.I) for p in date_mentions(iso, today)):
            fails.append(f"reply doesn't mention {iso}")
    if expect.get("path") and expect["path"] != path:
        fails.append(f"answered by the {path} path, expected {expect['path']}")

    dbx = expect.get("db") or {}
    by_status = lambda s: [r for r in db if r["status"] == s]  # noqa: E731
    for key, status in (("open_count", "open"), ("done_count", "done"),
                        ("dropped_count", "dropped")):
        if key in dbx and len(by_status(status)) != dbx[key]:
            fails.append(f"{len(by_status(status))} {status} commitments, expected {dbx[key]}")
    for item in dbx.get("items", []) or []:
        rows = [r for r in db if item["match"].lower() in (r["description"] or "").lower()]
        if item.get("absent"):
            if rows:
                fails.append(f"commitment matching '{item['match']}' exists but shouldn't")
            continue
        if not rows:
            if not item.get("optional"):
                fails.append(f"no commitment matching '{item['match']}'")
            continue
        fields = {k: v for k, v in item.items() if k not in ("match", "optional", "absent")}

        def row_ok(r):
            for k, v in fields.items():
                actual = r.get(k)
                if k == "due_time":
                    if norm_time(actual) != norm_time(v):
                        return False
                elif k == "who" and v is not None:
                    if str(v).lower() not in str(actual or "").lower():
                        return False
                elif not match_value(actual, v):
                    return False
            return True

        if not any(row_ok(r) for r in rows):
            got = "; ".join(", ".join(f"{k}={r.get(k)}" for k in fields) for r in rows)
            fails.append(f"'{item['match']}' is [{got}], expected "
                         f"[{', '.join(f'{k}={v}' for k, v in fields.items())}]")
    if "rules_count" in expect and len(rules) != expect["rules_count"]:
        fails.append(f"{len(rules)} standing rules, expected {expect['rules_count']}")
    return fails


# ---- LLM judge -----------------------------------------------------------------------

JUDGE_PROMPT = """You are grading ONE reply from Aria, a personal AI assistant, in a regression test.
Judge ONLY against the rubric. Be strict about what the rubric says and fair about wording: a
reply that meets the rubric's intent passes even if you'd have phrased it differently.

Why this scenario exists: {why}

Conversation before this turn:
{history}

The user's message this turn:
{user}

Tools Aria called this turn, each with what it returned:
{calls}

Commitment store after the turn:
{db}

Aria's reply:
\"\"\"{reply}\"\"\"

Rubric. PASS only if ALL of it holds:
{rubric}

Respond with ONLY a JSON object: {{"pass": true or false, "reason": "<one short sentence>"}}"""


def _grader(tier):
    """Who grades: always Claude, whatever Aria is running on. What it reads is invented."""
    from unittest.mock import patch
    from llm_router import get_llm
    with patch.dict(os.environ, {"ARIA_MODEL": "", "ARIA_BACKUP_MODEL": ""}):   # chosen as it's built
        return get_llm(temperature=0, tier=tier)


@contextlib.contextmanager
def running_on(model):
    """Aria on this open model, by the switch production uses (ARIA_MODEL), and with no second
    model behind it, so what is measured is that model and never another answering for it."""
    import engine
    from unittest.mock import patch
    if not model:
        yield
        return
    with patch.dict(os.environ, {"ARIA_MODEL": model, "ARIA_BACKUP_MODEL": "none"}), \
            patch.object(engine, "_llm", None):
        yield


def run_judge(rubric, why, history, user, calls, db, reply, tier="standard"):
    from agent_core import extract_text
    prompt = JUDGE_PROMPT.format(
        why=why or "(none)",
        history="\n".join(f"User: {u}\nAria: {a}" for u, a in history) or "(none)",
        user=user,
        calls="\n".join(f"- {c['tool']}({_fmt_args(c['args'])})"
                        + (f"\n  returned: {c['output']}" if c.get("output") else "")
                        for c in calls) or "(none)",
        db="\n".join(f"- #{r['id']} {r['description']} [{r['status']}] due={r['due_date']} "
                     f"{r['due_time'] or ''}".rstrip() for r in db) or "(empty)",
        reply=reply, rubric=rubric)
    try:
        out = extract_text(_grader(tier).invoke(prompt).content)
        verdict = _first_json_object(out)
        return bool(verdict.get("pass")), str(verdict.get("reason") or out[:200])
    except Exception as e:
        return False, f"judge unavailable ({type(e).__name__}: {str(e)[:120]})"


def _first_json_object(text: str) -> dict:
    """The first JSON object in the judge's reply. A greedy {.*} match also swallowed any
    text after it that held a brace ("Extra data"), failing passing verdicts as
    "judge unavailable"."""
    start = text.find("{")
    if start < 0:
        return {}
    obj = json.JSONDecoder().raw_decode(text[start:])[0]
    return obj if isinstance(obj, dict) else {}


# ---- background judges -----------------------------------------------------------------
# The chat agent is one of Aria's minds; the other is the set of single questions her
# engine puts to a model in the background (is this email worth flagging, is this
# commitment already handled, is a nudge worth sending). A scenario with `judge:` puts
# that question through engine.ask, the same prompt and tier production uses, and checks
# the verdict. Nothing is fetched: the scenario supplies what the judge is shown.

JUDGE_EXPECT = {"count", "items", "verdict", "text_matches", "text_not_matches", "judge"}
_FIELD_DEFAULTS = {"rules": "(none)", "told": "(nothing in the last two days)", "recent": "",
                   "existing": "(none)", "calendar": "(nothing)", "commitments": "(none)",
                   "situation": "(nothing in the user's mail or calendar about these)"}

BACKGROUND_JUDGE_PROMPT = """You are grading ONE decision by a background judge inside Aria, a personal AI
assistant, in a regression test. The judge was shown the material below and answered with
the verdict below. Judge ONLY against the rubric. Be strict about what the rubric says and
fair about wording.

Why this scenario exists: {why}

What the judge was shown:
{shown}

The judge's verdict:
\"\"\"{reply}\"\"\"

Rubric. PASS only if ALL of it holds:
{rubric}

Respond with ONLY a JSON object: {{"pass": true or false, "reason": "<one short sentence>"}}"""


def judge_field_names(judge: str) -> set:
    import string
    import engine
    return {name for _, name, _, _ in string.Formatter().parse(engine.JUDGES[judge][0]) if name}


def judge_fields(judge: str, given: dict, today: date) -> dict:
    """The prompt's fields: what the scenario gives, and a neutral default for the rest.
    Lists and dicts are shown as JSON, the way the engine shows them."""
    import engine
    import situation
    kind, touchpoint = (given.get("moment") or ["meeting", "before"])
    fields = {}
    for name in judge_field_names(judge):
        if name in given:
            v = given[name]
            fields[name] = v if isinstance(v, str) else json.dumps(v, indent=2)
        elif name == "guide":
            fields[name] = situation.MAIL_GUIDE
        elif name == "today":
            fields[name] = (today.isoformat() if judge == "chase"
                            else today.strftime('%A %Y-%m-%d'))
        elif name == "now":
            fields[name] = f"{today.strftime('%a')} {today.day} {today.strftime('%b')}, 10:00 AM"
        elif name == "when":
            fields[name] = f"{today.strftime('%A')} 10AM"
        elif name == "guidance":
            fields[name] = engine.MomentMonitor.GUIDANCE[(kind, touchpoint)]
        elif name == "touchpoint":
            fields[name] = touchpoint
        else:
            fields[name] = _FIELD_DEFAULTS.get(name, "(none)")
    return fields


def _same(actual, expected) -> bool:
    return str(actual).strip().lstrip("#").lower() == str(expected).strip().lstrip("#").lower()


def check_verdict(expect: dict, verdict, reply: str) -> list:
    """Deterministic checks on a judge's parsed verdict (a list or an object)."""
    fails = []
    if "count" in expect:
        spec = expect["count"] if isinstance(expect["count"], dict) else {"is": expect["count"]}
        seq = verdict.get(spec["of"]) if spec.get("of") and isinstance(verdict, dict) else verdict
        if not isinstance(seq, list):
            fails.append("count: the verdict has no list to count")
        else:
            n = len(seq)
            if "is" in spec and n != spec["is"]:
                fails.append(f"expected {spec['is']} item(s), got {n}")
            if "max" in spec and n > spec["max"]:
                fails.append(f"expected at most {spec['max']} item(s), got {n}")
            if "min" in spec and n < spec["min"]:
                fails.append(f"expected at least {spec['min']} item(s), got {n}")
    items = [it for it in verdict if isinstance(it, dict)] if isinstance(verdict, list) else []
    for want in expect.get("items", []) or []:
        where = want["where"]
        found = next((it for it in items
                      if all(_same(it.get(k), v) for k, v in where.items())), None)
        if want.get("absent"):
            if found:
                fails.append(f"an item where {where} should not be in the verdict")
            continue
        if not found:
            if not want.get("optional"):     # optional: fine to leave out, wrong to get wrong
                fails.append(f"no item where {where}")
            continue
        for key, value in (want.get("has") or {}).items():
            if not match_value(found.get(key), value):
                fails.append(f"item {where}: {key} is {found.get(key)!r}, expected {value!r}")
    for key, value in (expect.get("verdict") or {}).items():
        actual = verdict.get(key) if isinstance(verdict, dict) else None
        if not match_value(actual, value):
            fails.append(f"verdict.{key} is {actual!r}, expected {value!r}")
    for pat in expect.get("text_matches", []) or []:
        if not re.search(pat, reply, re.I | re.S):
            fails.append(f"verdict doesn't match /{pat}/")
    for pat in expect.get("text_not_matches", []) or []:
        if re.search(pat, reply, re.I | re.S):
            fails.append(f"verdict matches /{pat}/ and shouldn't")
    return fails


def _grade_verdict(rubric, why, fields, reply, tier="standard"):
    from llm_router import reply_text
    shown = "\n\n".join(f"[{k}]\n{v}" for k, v in fields.items()
                         if k not in ("guide", "guidance"))
    try:
        out = reply_text(_grader(tier).invoke(BACKGROUND_JUDGE_PROMPT.format(
            why=why or "(none)", shown=shown, reply=reply, rubric=rubric)))
        verdict = _first_json_object(out)
        return bool(verdict.get("pass")), str(verdict.get("reason") or out[:200])
    except Exception as e:
        return False, f"judge unavailable ({type(e).__name__}: {str(e)[:120]})"


def run_judge_scenario(sc: dict, today: date, judge_tier="standard", open_model=None) -> dict:
    """One background judgment, asked exactly as the engine asks it. Shaped like a chat
    scenario's result (one 'turn') so reporting and regression tracking are shared.
    open_model: the open model that answers instead; the grader stays on Claude."""
    import engine
    sc = resolve(sc, today)
    expect = sc.get("expect") or {}
    reply, fails, judged, t0 = "", [], None, time.time()
    try:
        fields = judge_fields(sc["judge"], sc.get("fields") or {}, today)
        with running_on(open_model):
            reply = engine.ask(sc["judge"], record=False, **fields)
        fails = check_verdict(expect, engine._parse_llm_json(reply), reply)
        if expect.get("judge"):
            ok, reason = _grade_verdict(expect["judge"], sc.get("why"), fields, reply, judge_tier)
            judged = {"pass": ok, "reason": reason}
            if not ok:
                fails.append(f"judge: {reason}")
    except Exception as e:
        fails = [f"judge raised {type(e).__name__}: {str(e)[:300]}"]
    turn = {"user": f"[{sc['judge']}]", "reply": reply, "path": "judge",
            "served_by": open_model or engine.JUDGES[sc["judge"]][1], "calls": [], "failures": fails,
            "judge": judged, "seconds": round(time.time() - t0, 1), "fallback": None}
    return {"passed": not fails, "turns": [turn], "brain": None, "log": ""}


def replay(judge: str, last: int = 20) -> int:
    """Put a judge's most recent REAL questions to the prompt and model as they are now,
    and show where the answer differs from what it said then. Run before shipping a change
    to a judge's prompt or model. Reads decisions.jsonl; prints to the terminal only."""
    import decisions
    import engine
    if judge not in engine.JUDGES:
        print(f"No judge named {judge!r}. Judges: {', '.join(engine.JUDGES)}")
        return 1
    entries = decisions.read(judge=judge, questions_only=True, limit=last)
    if not entries:
        print(f"No recorded {judge} decisions yet (they accumulate as she runs).")
        return 1
    names = judge_field_names(judge)
    changed = skipped = 0
    for e in entries:
        fields = e.get("fields", {})
        if set(fields) != names:
            skipped += 1     # recorded under an older prompt with different fields
            continue
        try:
            now_said = engine.ask(judge, record=False, **fields)
            before, after = engine._parse_llm_json(e["reply"]), engine._parse_llm_json(now_said)
        except Exception as err:
            print(f"⚠️  {e['at']}: couldn't replay ({type(err).__name__}: {str(err)[:100]})")
            continue
        if before == after:
            print(f"=  {e['at']}  same verdict")
            continue
        changed += 1
        print(f"≠  {e['at']}\n     then: {json.dumps(before, ensure_ascii=False)[:600]}"
              f"\n     now:  {json.dumps(after, ensure_ascii=False)[:600]}")
    print(f"\n{changed} of {len(entries) - skipped} replayed {judge} decision(s) changed"
          + (f" ({skipped} skipped: recorded under an older prompt)" if skipped else "")
          + ". Wording differs run to run; read the changed ones for a different decision.")
    return 0


# ---- running scenarios ---------------------------------------------------------------

def load_scenarios(directory=SCENARIO_DIR) -> list:
    out = []
    for fn in sorted(os.listdir(directory)):
        if not fn.endswith((".yaml", ".yml")):
            continue
        area = os.path.splitext(fn)[0]
        with open(os.path.join(directory, fn)) as f:
            for sc in yaml.safe_load(f) or []:
                sc.setdefault("area", area)
                out.append(sc)
    return out


def _seed(sb, setup: dict):
    from skills import commitment_manager as cm
    for c in setup.get("commitments", []) or []:
        cid = cm.add(c["description"], kind=c.get("kind", "promise"), who=c.get("who"),
                     due_date=c.get("due_date"), due_time=c.get("due_time"),
                     recurring=c.get("recurrence"), source="eval")
        status = c.get("status", "open")
        if status == "done":
            cm.complete(cid)
        elif status == "dropped":
            cm.drop(cid)
        if c.get("snoozed_until"):
            cm.snooze(cid, c["snoozed_until"])
    for m in setup.get("matters", []) or []:
        import matters
        mid = matters.create({k: m.get(k) for k in matters.FIELDS})
        if m.get("status") == "closed":
            matters.close(mid, "closed in setup")
    if setup.get("rules"):
        import instructions
        items = instructions._load()
        for text in setup["rules"]:
            items.append({"id": max([i["id"] for i in items] or [0]) + 1,
                          "instruction": text, "updated": date.today().isoformat()})
        instructions._save(items)


def _compose(turn: dict) -> str:
    if "photo" in turn:
        from telegram_bot import compose_photo_message
        return compose_photo_message(turn["photo"], turn.get("user", ""))
    return turn["user"]


def _respond(agent, thread_id: str, text: str, use_quick: bool):
    """One turn, routed exactly like the Telegram bot: cheap fast path first, then the
    full agent. Returns (reply, path)."""
    from langchain_core.messages import HumanMessage
    from agent_core import quick_answer, thread_config, extract_text
    if use_quick:
        ans = quick_answer(agent, thread_id, text)
        if ans is not None:
            return ans, "quick"
    out = agent.invoke({"messages": [HumanMessage(content=text)]},
                       config=thread_config(thread_id))
    return extract_text(out["messages"][-1].content), "agent"


def run_scenario(sc: dict, brain: str, trial: int, today: date, use_quick=True,
                 judge_tier="standard", live_context=False, open_model=None) -> dict:
    if sc.get("judge"):
        return run_judge_scenario(sc, today, judge_tier, open_model)
    from evals.sandbox import Sandbox
    sc = resolve(sc, today)
    thread_id = f"eval-{sc['id']}-t{trial}"
    turns_out, history, log = [], [], io.StringIO()
    actual_brain = "?"
    with Sandbox(overrides=sc.get("tools"), live_context=live_context) as sb, \
            running_on(open_model):
        _seed(sb, sc.get("setup") or {})
        with contextlib.redirect_stdout(log):
            agent = sb.build_agent(brain)
        actual_brain = open_model or (
            "subscription" if type(agent).__name__ == "SubscriptionBrain" else "api")
        for i, turn in enumerate(sc["turns"]):
            sb.turn = i
            n_fallbacks = len(sb.fallbacks)
            text = _compose(turn)
            shown = f"[photo] {turn.get('user', '')}".strip() if "photo" in turn else text
            quick = use_quick and turn.get("quick", True) and "photo" not in turn
            t0, err = time.time(), None
            try:
                with contextlib.redirect_stdout(log):
                    reply, path = _respond(agent, thread_id, text, quick)
            except Exception as e:
                reply, path, err = "", "error", f"{type(e).__name__}: {str(e)[:300]}"
            seconds = round(time.time() - t0, 1)
            calls = [c for c in sb.calls if c["turn"] == i]
            db = sb.commitments()
            served = "quick" if path == "quick" else (
                "api-fallback" if len(sb.fallbacks) > n_fallbacks else actual_brain)
            expect = turn.get("expect") or {}
            fails = ([f"agent raised {err}"] if err else
                     check_turn(expect, reply, path, calls, db, sb.standing_rules(), today))
            judged = None
            if expect.get("judge") and not err:
                ok, reason = run_judge(expect["judge"], sc.get("why"), history, shown,
                                       calls, db, reply, tier=judge_tier)
                judged = {"pass": ok, "reason": reason}
                if not ok:
                    fails.append(f"judge: {reason}")
            turns_out.append({"user": shown, "reply": reply, "path": path, "served_by": served,
                              "calls": calls, "failures": fails, "judge": judged,
                              "seconds": seconds,
                              "fallback": sb.fallbacks[n_fallbacks:] or None})
            history.append((shown, reply))
            if err:
                break
    return {"passed": all(not t["failures"] for t in turns_out), "turns": turns_out,
            "brain": actual_brain, "log": log.getvalue()[-4000:]}


# ---- reporting -----------------------------------------------------------------------

def _total_spend() -> float:
    try:
        import cost_tracker
        return sum(m.get("usd", 0) for day in cost_tracker._load().values()
                   for m in day.values())
    except Exception:
        return 0.0


def _git_sha() -> str:
    try:
        return subprocess.run(["git", "rev-parse", "--short", "HEAD"], cwd=ROOT,
                              capture_output=True, text=True, timeout=5).stdout.strip()
    except Exception:
        return "?"


def _previous_results(brain: str, ids) -> dict:
    """Each scenario's most recent prior result on this brain: {id: record}. Per scenario,
    not per file — a targeted `--only` run must not hide the rest of the suite's history."""
    found = {}
    if not os.path.isdir(RESULTS_DIR):
        return found
    for fn in sorted(os.listdir(RESULTS_DIR), reverse=True):
        if not fn.endswith(".json") or len(found) == len(ids):
            continue
        try:
            with open(os.path.join(RESULTS_DIR, fn)) as f:
                prev = json.load(f)
        except Exception:
            continue
        if prev.get("brain") != brain:
            continue
        for sid, rec in prev.get("scenarios", {}).items():
            if sid in ids and sid not in found:
                found[sid] = rec
    return found


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="python3 -m evals", description=__doc__.split("\n")[0])
    ap.add_argument("--only", help="substring filter on scenario id or area")
    ap.add_argument("--brain", choices=["env", "subscription", "api"], default="env",
                    help="which brain to test (default: whatever ARIA_BRAIN in .env says)")
    ap.add_argument("--trials", type=int, default=1, help="runs per scenario (flakiness)")
    ap.add_argument("--judge-tier", default="standard", choices=["light", "standard", "heavy", "daily"],
                    help="who grades; daily is Sonnet on your subscription, not the API")
    ap.add_argument("--on", metavar="MODEL", dest="open_model",
                    help="run her on an open model instead, chat and background judges alike: "
                         "tinfoil/gpt-oss-120b, or an OpenRouter id like qwen/qwen4-35b-a3b "
                         "(invented scenarios only; Claude grades)")
    ap.add_argument("--no-quick", action="store_true", help="skip the fast path")
    ap.add_argument("--live-context", action="store_true",
                    help="use copies of YOUR real profile/rules/people instead of fixtures")
    ap.add_argument("--list", action="store_true", help="list scenarios and exit")
    ap.add_argument("--replay", metavar="JUDGE",
                    help="re-ask a background judge its recent real questions and show "
                         "which verdicts change (run before changing its prompt or model)")
    ap.add_argument("--last", type=int, default=20, help="how many decisions --replay re-asks")
    args = ap.parse_args(argv)
    try:
        sys.stdout.reconfigure(line_buffering=True)   # live progress even when piped
    except Exception:
        pass

    from dotenv import load_dotenv
    load_dotenv(os.path.join(ROOT, ".env"))

    if args.open_model and (args.replay or args.live_context):
        ap.error("--on sends invented scenarios only: not with --replay or --live-context")
    if args.replay:
        return replay(args.replay, args.last)

    scenarios = load_scenarios()
    if args.open_model:
        key = ("TINFOIL_API_KEY" if args.open_model.startswith("tinfoil/")
               else "OPENROUTER_API_KEY")
        if not os.getenv(key):
            ap.error(f"--on {args.open_model} needs {key} in .env")
    elif args.brain == "env":
        args.open_model = os.getenv("ARIA_MODEL", "").strip() or None     # what production runs
    if not args.open_model:
        os.environ["ARIA_MODEL"] = ""       # --brain asked for one of Claude's
    if args.only:
        q = args.only.lower()
        scenarios = [s for s in scenarios if q in s["id"].lower() or q in s["area"].lower()]
    if args.list:
        for s in scenarios:
            print(f"{s['area']}/{s['id']}: {s.get('why', '')}")
        return 0
    if not scenarios:
        print("No scenarios matched.")
        return 1

    today = date.today()
    wanted = args.brain if args.brain != "env" else (
        "subscription" if os.getenv("ARIA_BRAIN", "").lower() == "subscription" else "api")
    print(f"Aria evals: {len(scenarios)} scenario(s) × {args.trials} trial(s), "
          f"{'all on ' + args.open_model if args.open_model else 'brain=' + wanted}, "
          f"{today.isoformat()}\n")

    spend0, t_start = _total_spend(), time.time()
    results, brains_seen, fallback_turns = {}, set(), 0
    for sc in scenarios:
        runs = []
        for trial in range(args.trials):
            r = run_scenario(sc, args.brain, trial, today, use_quick=not args.no_quick,
                             judge_tier=args.judge_tier, live_context=args.live_context,
                             open_model=args.open_model)
            runs.append(r)
            if r["brain"]:
                brains_seen.add(r["brain"])
            fallback_turns += sum(1 for t in r["turns"] if t["served_by"] == "api-fallback")
        passed = sum(r["passed"] for r in runs)
        secs = sum(t["seconds"] for r in runs for t in r["turns"])
        mark = "✅" if passed == len(runs) else ("⚠️ " if passed else "❌")
        print(f"{mark} {sc['area']}/{sc['id']}  {passed}/{len(runs)}  ({secs:.0f}s)")
        for r in runs:
            if r["passed"]:
                continue
            for i, t in enumerate(r["turns"]):
                for f in t["failures"]:
                    print(f"     turn {i + 1}: {f}")
            last = r["turns"][-1] if r["turns"] else None
            if last:
                print(f"     reply: {' '.join((last['reply'] or '').split())[:220]}")
            break  # one failing trial's detail is enough on the console
        results[sc["id"]] = {"area": sc["area"], "why": sc.get("why"), "passed": passed,
                             "trials": len(runs), "runs": runs}

    total = len(results)
    full = sum(1 for r in results.values() if r["passed"] == r["trials"])
    spend = _total_spend() - spend0
    elapsed = time.time() - t_start
    brain = "/".join(sorted(brains_seen)) or args.open_model or "judges"

    prev = _previous_results(brain, set(results))
    regressions, fixes = [], []
    for sid, r in results.items():
        p = prev.get(sid)
        if not p:
            continue
        was, now = p["passed"] == p["trials"], r["passed"] == r["trials"]
        if was and not now:
            regressions.append(sid)
        if now and not was:
            fixes.append(sid)

    print(f"\n{full}/{total} scenarios passed ({100 * full // max(total, 1)}%) · "
          f"brain={brain} · API spend ≈ ${spend:.2f} · {elapsed / 60:.1f} min")
    if wanted == "subscription" and not args.open_model and "api" in brains_seen:
        print("⚠️  Asked for the subscription brain but got the API brain — is Claude Code "
              "logged in? (run /login)")
    if fallback_turns:
        print(f"⚠️  {fallback_turns} turn(s) fell back to the API brain mid-run "
              "(subscription limit or login) — those results describe the API brain.")
    if prev:
        print(f"vs each scenario's previous result ({len(prev)} with history): "
              f"regressions: {', '.join(regressions) or 'none'} · "
              f"fixed: {', '.join(fixes) or 'none'}")

    os.makedirs(RESULTS_DIR, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    path = os.path.join(RESULTS_DIR, f"{stamp}.json")
    with open(path, "w") as f:
        json.dump({"started": datetime.fromtimestamp(t_start).isoformat(), "git": _git_sha(),
                   "brain": brain, "trials": args.trials, "today": today.isoformat(),
                   "api_spend_usd": round(spend, 4), "seconds": round(elapsed),
                   "passed": full, "total": total, "regressions": regressions,
                   "fixes": fixes, "scenarios": results}, f, indent=2, default=str)
    print(f"Results: {os.path.relpath(path, ROOT)}")
    return 0 if full == total else 1
