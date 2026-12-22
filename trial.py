"""A second model answering the background judges' real questions, for a while, unheard.

To find out whether another model could do Aria's background work, it is asked the same
questions on the same days as the one she acts on. Its answers are only written down
(`trial.jsonl`, local, gitignored): nothing she does depends on them, and they can't slow her
or stop her. Set in .env, and off without both:

    ARIA_TRIAL_MODEL=tinfoil/deepseek-v4-1-flash
    ARIA_TRIAL_UNTIL=2027-01-05

Each question carries what she was judging, email and calendar text included, so only a model
on sealed hardware (tinfoil/…) is accepted (ADR 0016).

    python3 trial.py            # how often the two agree so far, judge by judge
    python3 trial.py --differ   # every question they decided differently
"""
import json
import os
import queue
import sys
import threading
import time
from datetime import datetime

LOG_PATH = os.path.join(os.path.dirname(__file__), "trial.jsonl")
DAY_LIMIT = 300              # questions a day: a runaway loop can't run up a bill
_WAITING = 50                # held at once; past that a question is skipped, never queued up
# What a chat asks for (the user's own application answers) is not background work.
_LEFT_OUT = {"application-answers"}

_queue = queue.Queue(maxsize=_WAITING)
_lock = threading.Lock()
_worker = None
_asked = {}


def model(now: datetime = None):
    """The model on trial, or None when there is no trial today."""
    name = os.getenv("ARIA_TRIAL_MODEL", "").strip()
    until = os.getenv("ARIA_TRIAL_UNTIL", "").strip()
    if not name or not until or (now or datetime.now()).strftime("%Y-%m-%d") > until:
        return None
    if not name.startswith("tinfoil/"):
        print(f"[trial] {name} isn't on sealed hardware: no trial")
        return None
    return name


def put(judge: str, prompt: str, fields: dict, acted_on: str):
    """Give the model on trial the question just answered. Returns at once; never raises."""
    global _worker
    try:
        now = datetime.now()
        if judge in _LEFT_OUT or not model(now):
            return
        import tenant
        if tenant.is_guest():
            return
        with _lock:
            day = now.strftime("%Y-%m-%d")
            if _asked.get(day, 0) >= DAY_LIMIT:
                return
            _asked[day] = _asked.get(day, 0) + 1
            if _worker is None or not _worker.is_alive():
                _worker = threading.Thread(target=_work, name="trial", daemon=True)
                _worker.start()
        _queue.put_nowait({"at": now.isoformat(timespec="seconds"), "judge": judge,
                           "prompt": prompt, "fields": fields, "acted_on": acted_on})
    except queue.Full:
        print(f"[trial] still busy; skipped one {judge}")
    except Exception as e:
        print(f"[trial] couldn't ask about {judge}: {e}")


def _work():
    while True:
        _answer(_queue.get())
        _queue.task_done()


def _answer(q: dict):
    prompt = q.pop("prompt")
    start = time.monotonic()
    try:
        from llm_router import get_llm, reply_text
        q["model"] = model()
        if not q["model"]:
            return                               # it ended while this one waited
        q["reply"] = str(reply_text(get_llm(temperature=0, model=q["model"]).invoke(prompt)))
    except Exception as e:
        q["error"] = f"{type(e).__name__}: {str(e)[:200]}"
    q["seconds"] = round(time.monotonic() - start, 1)
    try:
        line = (json.dumps(q, ensure_ascii=False, default=str) + "\n").encode()
        fd = os.open(LOG_PATH, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
        try:
            os.write(fd, line)
        finally:
            os.close(fd)
    except Exception as e:
        print(f"[trial] couldn't write an answer down: {e}")


# ---- reading it -------------------------------------------------------------------------

def decision(judge: str, reply: str):
    """What the code would act on in an answer, wording aside. Raises if it can't be read."""
    from engine import _parse_llm_json
    v = _parse_llm_json(reply)
    if judge == "email-screen":
        return sorted((str(i["id"]), bool(i.get("needs_reply")), bool(i.get("alert_now")),
                       str((i.get("deadline") or {}).get("date") or "")) for i in v)
    if judge in ("email-proof", "reconcile"):
        return sorted({int(str(i["commitment_id"]).lstrip("#")) for i in v})
    if judge == "sent-mail":
        return sorted((str(i["email_id"]), str(i["type"])) for i in v)
    if judge in ("moment", "insight"):
        return bool(v["send"])
    if judge == "chase":
        return [bool(v["send"]), sorted(map(str, v.get("commitment_ids") or [])) if v["send"] else []]
    if judge == "reflection":
        return bool(v["suggestions"])
    if judge == "weekly-reflection":
        return [bool(v.get("note")), bool(v.get("rule"))]
    if judge == "matters":
        return sorted((str(i["matter"]), bool(i.get("closed")), str(i.get("move"))) for i in v)
    if judge == "role-fit":
        return int(v["fit"]) >= 4
    if judge == "role-titles":
        return sorted(str(k) for k in v["keep"])
    return json.dumps(v, sort_keys=True)


def read() -> list:
    try:
        with open(LOG_PATH, encoding="utf-8") as f:
            return [json.loads(line) for line in f if line.strip()]
    except FileNotFoundError:
        return []


def compare(rows: list) -> dict:
    """{judge: {"asked", "same", "failed", "unreadable", "differ": [rows]}}"""
    out = {}
    for r in rows:
        t = out.setdefault(r["judge"], {"asked": 0, "same": 0, "failed": 0, "unreadable": 0,
                                        "differ": []})
        t["asked"] += 1
        if "error" in r:
            t["failed"] += 1
            continue
        try:
            theirs = decision(r["judge"], r["reply"])
        except Exception:
            t["unreadable"] += 1
            continue
        try:
            same = theirs == decision(r["judge"], r["acted_on"])
        except Exception:
            same = False
        t["same"] += same
        if not same:
            t["differ"].append(r)
    return out


def main(argv=None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    rows = read()
    if not rows:
        print("Nothing yet." if model() else "No trial is running (ARIA_TRIAL_MODEL, ARIA_TRIAL_UNTIL).")
        return 0
    table = compare(rows)
    print(f"{len(rows)} questions, {rows[0]['at'][:10]} to {rows[-1]['at'][:10]}\n"
          f"{'judge':<20}{'asked':>7}{'same':>7}{'differ':>8}{'failed':>8}{'unreadable':>12}")
    for judge, t in sorted(table.items(), key=lambda kv: -kv[1]["asked"]):
        print(f"{judge:<20}{t['asked']:>7}{t['same']:>7}{len(t['differ']):>8}{t['failed']:>8}{t['unreadable']:>12}")
    seconds = sorted(r["seconds"] for r in rows if "error" not in r)
    if seconds:
        print(f"\nmedian answer {seconds[len(seconds) // 2]}s")
    if "--differ" in argv:
        for judge, t in table.items():
            for r in t["differ"]:
                print(f"\n=== {r['at']} {judge}\nshe acted on: {r['acted_on'][:600]}\non trial:     {r['reply'][:600]}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
