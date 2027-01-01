"""The chat side of their job search: what the user is looking for, which companies to watch, what
the scout found and what the user thinks of each role (jobs.py), and their applications and where
each one stands (applications.py)."""
from typing import Dict, List, Optional

from langchain_core.tools import tool

import applications
import apply
import jobs


@tool
def set_job_search(roles: str = "", titles: Optional[List[str]] = None, where: str = "",
                   avoid: str = "", background: str = "") -> str:
    """Save what the user is looking for in their job search; the scout finds roles by it. Only
    the fields you pass change, so save each part as the user says it, in their words.

    Args:
        roles: the kind of role: function, level, domain, kind of company.
        titles: 2-4 job titles to search for, e.g. ["Senior Backend Engineer", "Platform Engineer"].
        where: places and work arrangements the user would take, e.g. "NYC or remote in the US".
        avoid: what rules a role out, e.g. "no crypto; not on-site five days a week".
        background: their experience, for judging fit: roles, years, level, strongest
            skills, in at most 10 lines. When the user sends their résumé, summarize it here.
    Call with nothing to see what is saved."""
    s = jobs.set_search(roles=roles, titles=titles, where=where, avoid=avoid,
                        background=background)
    out = "Job search:\n" + jobs.render_search(s)
    missing = [k for k in ('titles', 'where') if not s.get(k)]
    if missing:
        return out + f"\nStill missing: {' and '.join(missing)}. Ask them before you look."
    return out + "\nThe scout looks within a few hours; find_roles_now looks right away."


@tool
def watch_companies(add: Optional[List[str]] = None, stop: Optional[List[str]] = None) -> str:
    """Companies whose open roles the scout should watch (add), or stop watching (stop).
    It finds each company's public job board and reads it every few hours. Companies the user
    hasn't named are found on their own; use this for the ones the user names."""
    lines = [jobs.watch(c) for c in add or [] if c.strip()]
    lines += [jobs.unwatch(c) for c in stop or [] if c.strip()]
    return "\n".join(lines) or "Name at least one company."


@tool
def find_roles_now() -> str:
    """Look for roles that fit right now, instead of waiting for the scout's daily
    message: searches for companies, reads their boards and judges what's new. Takes a
    minute or two. Returns the roles that fit, with ids like R12. Only once the user has said
    where they'd work (a city, remote, or anywhere): until then ask, don't search."""
    if jobs.ready() and not jobs.get_search().get('where'):
        return ("Not searched: they haven't said where they'd work. Ask them (a city, remote, or "
                "anywhere), save it with set_job_search, then look.")
    result = jobs.run(discover_boards=True, fit_limit=8)
    if result.get('busy'):
        return "Already looking; the roles that fit come in the daily message, or ask again in a few minutes."
    if not result.get('ready'):
        return "Nothing to search by yet: ask them what roles the user wants (set_job_search) first."
    found = jobs.report()
    if found:
        return found
    return (f"Nothing at 4/5 or better yet. This pass: {result['found_boards']} new companies "
            f"found, {result['new_roles']} new postings, {result['kept']} past the title "
            f"screen, {result['judged']} read in full. The rest are read over the next few "
            f"hours, and the good ones come in the daily message.")


@tool
def job_leads(which: str = "best", limit: int = 10) -> str:
    """Roles the scout has found. which: 'best' (fit 4-5, not yet acted on), 'maybe'
    (fit 3), 'saved', 'applied' or 'passed'."""
    return jobs.leads(which, limit)


@tool
def mark_role(role_id: str, status: str, reason: str = "") -> str:
    """Record what the user thinks of a role the scout found (ids like R12): 'saved'
    (interested), 'applied', or 'passed' (not for them). Pass their reason whenever the user gives
    one ("too junior", "on-site only"): every reason the user passes for teaches the scout what
    the user wants."""
    return jobs.mark(role_id, status, reason)


@tool
def track_application(company: str, role: str = "", phase: str = "applied",
                      note: str = "") -> str:
    """Record a job application the user made, or news about one the user is in: the user applied somewhere,
    has a recruiter call, is interviewing, reached the final round, got an offer or a no,
    or pulled out. Most steps file themselves from their email; use this for what the user tells
    you, and when the user corrects one. For a role the scout found (ids like R12) that the user
    applied to, use mark_role instead.

    Args:
        company: the company hiring.
        role: the job title, when the user says it.
        phase: applied | screening (a recruiter or first call) | interviewing | final
            (final round or onsite) | offer | rejected | withdrawn (the user pulled out) |
            declined (the user turned down an offer) | accepted.
        note: anything worth keeping, in their words ("referred by Kim", "range 180-200k")."""
    try:
        return applications.track(company, role, phase, note)
    except Exception as e:
        return f"Not saved: the applications sheet couldn't be reached ({e}). Try again shortly."


@tool
def my_applications(which: str = "open") -> str:
    """Their job applications and where each one stands. which: 'open' (in progress, by
    stage, with each one's next step), 'ended', 'all', or an id like A3 for that one's
    history. The record is a Google Sheet the user can open (its link is at the end)."""
    try:
        applications.adopt_once()
    except Exception as e:
        print(f"[applications] adopting what's under way failed: {e}")
    try:
        return applications.render(which)
    except Exception as e:
        return f"The applications sheet couldn't be reached ({e}). Try again shortly."


@tool
def prepare_application(role_or_link: str, again: bool = False) -> str:
    """Fill in a job application for the user to check and send. Use it when the user asks you to
    apply for a role or fill in its application. You draft every answer from their resume and what
    they have answered before; they get the full draft in Telegram with a Submit button, and only
    their tap sends it. You never submit an application yourself, with any tool. Works for
    postings on Greenhouse, Lever and Ashby. Takes up to a minute.

    Args:
        role_or_link: a role the scout found (R12), or the posting's link.
        again: true only when you were told they already applied and they say to go ahead anyway."""
    return apply.prepare(role_or_link, again)


@tool
def use_resume(name_or_link: str = "") -> str:
    """Choose the resume attached to the user's job applications, from their Google Drive: their
    Google Doc is attached as a PDF. Use it when prepare_application says there's no resume, or
    when they name a different one to use. (A PDF they send in Telegram has its own button.)

    Args:
        name_or_link: the Doc's link or name. Leave it empty to look for one; when there are
            several you get the list, and they choose."""
    return apply.resume_from_drive(name_or_link)


@tool
def answer_application(answers: Dict[str, str], application: str = "") -> str:
    """Put the user's own answers into an application you prepared, or change an answer: they get
    the updated draft. Only what the user told you, never your guess: these are often about pay,
    visas or start dates.

    Args:
        answers: question number to answer, e.g. {"5": "No", "8": "Two weeks after an offer"}. When a
            question lists choices, give the choice that says what they said. "" leaves an
            optional one blank.
        application: which one, when there are several (its number)."""
    return apply.answer(answers, application)
