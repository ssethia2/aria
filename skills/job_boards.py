"""Public job boards: the open roles a company lists, read from its hiring system.

Most companies post through Greenhouse, Lever or Ashby, and all three publish each
company's open roles as public JSON made for careers pages: no key, no login, current to
the hour. A search engine is used only to find *which* companies list roles like the user's
(`boards_in`); what is open always comes from here, so a stale search result can never
surface a role that has closed.

A posting is {id, title, location, url, posted, text}. Greenhouse lists come without
the description (it is large); `details` fetches it for the few that reach the fit judge.
"""
import html
import re
from datetime import datetime, timezone

import requests

TIMEOUT = 20
ATS = ('ashby', 'greenhouse', 'lever')
_HEADERS = {'User-Agent': 'aria-job-scout'}

# Where each system's postings live on the web, for reading a board out of a search hit.
_BOARD_URL = re.compile(
    r'https?://(?:'
    r'jobs\.ashbyhq\.com/(?P<ashby>[\w.-]+)'
    r'|(?:boards|job-boards)\.greenhouse\.io/(?P<greenhouse>[\w.-]+)'
    r'|jobs\.lever\.co/(?P<lever>[\w.-]+)'
    r')', re.I)
_NOT_A_BOARD = {'embed', 'api', 'v1', 'jobs', 'search'}


def _get(url, params=None):
    """JSON from a board API, or None when the board doesn't exist."""
    r = requests.get(url, params=params, timeout=TIMEOUT, headers=_HEADERS)
    if r.status_code == 404:
        return None
    r.raise_for_status()
    return r.json()


def _plain(markup: str) -> str:
    """Readable text from a posting's HTML (Greenhouse escapes its HTML once more)."""
    text = html.unescape(html.unescape(markup or ''))
    text = re.sub(r'<(br|/p|/li|/h\d)\s*/?>', '\n', text, flags=re.I)
    text = re.sub(r'<[^>]+>', ' ', text)
    return re.sub(r'[ \t]+', ' ', re.sub(r'\n\s*\n+', '\n', text)).strip()


def _iso(ms) -> str:
    try:
        return datetime.fromtimestamp(int(ms) / 1000, tz=timezone.utc).isoformat(timespec='seconds')
    except (TypeError, ValueError):
        return ''


def postings(ats: str, token: str):
    """Every open role on one company's board, or None if it has no such board."""
    if ats == 'greenhouse':
        j = _get(f'https://boards-api.greenhouse.io/v1/boards/{token}/jobs')
        if j is None:
            return None
        return [{'id': str(p['id']), 'title': p.get('title', ''),
                 'location': (p.get('location') or {}).get('name', ''),
                 'url': p.get('absolute_url', ''),
                 'posted': p.get('first_published') or p.get('updated_at') or '',
                 'text': ''} for p in j.get('jobs', [])]
    if ats == 'lever':
        j = _get(f'https://api.lever.co/v0/postings/{token}', {'mode': 'json'})
        if j is None or not isinstance(j, list):
            return None
        out = []
        for p in j:
            cat = p.get('categories') or {}
            where = ', '.join(x for x in [cat.get('location'), p.get('workplaceType')] if x)
            lists = '\n'.join(f"{x.get('text', '')}:\n{_plain(x.get('content', ''))}"
                              for x in p.get('lists') or [])
            out.append({'id': str(p['id']), 'title': p.get('text', ''), 'location': where,
                        'url': p.get('hostedUrl', ''), 'posted': _iso(p.get('createdAt')),
                        'text': '\n'.join(x for x in [p.get('descriptionPlain', ''), lists,
                                                      p.get('additionalPlain', '')] if x)})
        return out
    if ats == 'ashby':
        j = _get(f'https://api.ashbyhq.com/posting-api/job-board/{token}',
                 {'includeCompensation': 'true'})
        if j is None:
            return None
        out = []
        for p in j.get('jobs', []):
            if p.get('isListed') is False:
                continue
            where = ', '.join(x for x in [p.get('location'),
                                          'remote' if p.get('isRemote') else None] if x)
            pay = ((p.get('compensation') or {}).get('compensationTierSummary') or '')
            out.append({'id': str(p['id']), 'title': p.get('title', ''), 'location': where,
                        'url': p.get('jobUrl', ''), 'posted': p.get('publishedAt', ''),
                        'text': '\n'.join(x for x in [p.get('descriptionPlain', ''),
                                                      f'Pay: {pay}' if pay else ''] if x)})
        return out
    raise ValueError(f'unknown hiring system {ats!r}')


def details(ats: str, token: str, posting: dict) -> str:
    """The posting's full text, fetching it if the list didn't carry it."""
    if posting.get('text') or ats != 'greenhouse':
        return posting.get('text', '')
    j = _get(f"https://boards-api.greenhouse.io/v1/boards/{token}/jobs/{posting['id']}")
    return _plain((j or {}).get('content', ''))


def posting(ats: str, token: str, posting_id: str):
    """One open role {id, title, location, url, posted, text}, or None if it isn't listed."""
    if ats == 'greenhouse':
        p = _get(f'https://boards-api.greenhouse.io/v1/boards/{token}/jobs/{posting_id}')
        return p and {'id': str(p['id']), 'title': p.get('title', ''),
                      'location': (p.get('location') or {}).get('name', ''),
                      'url': p.get('absolute_url', ''), 'posted': p.get('first_published') or '',
                      'text': _plain(p.get('content', ''))}
    return next((p for p in postings(ats, token) or [] if p['id'] == str(posting_id)), None)


def _slugs(company: str) -> list:
    """Board names a company is likely to use: 'Blue Door Labs' -> bluedoorlabs, blue-door-labs, bluedoor."""
    words = re.sub(r'[^a-z0-9 ]', ' ', company.lower()).split()
    words = [w for w in words if w not in ('inc', 'llc', 'ltd', 'corp', 'the', 'co')] or words
    out = [''.join(words), '-'.join(words)]
    if len(words) > 1:
        out.append(''.join(words[:-1]) if words[-1] in ('labs', 'ai', 'hq', 'app') else words[0])
    return list(dict.fromkeys(s for s in out if s))


def find_board(company: str):
    """(ats, token, open roles) for the company's public board, or None if none is found."""
    for slug in _slugs(company):
        for ats in ATS:
            try:
                found = postings(ats, slug)
            except Exception:
                continue
            if found is not None:
                return ats, slug, len(found)
    return None


def board_of(url: str):
    """(ats, token) for a posting or board URL on one of the three systems, else None."""
    m = _BOARD_URL.match(url or '')
    if not m:
        return None
    for ats in ATS:
        token = m.group(ats)
        if token and token.lower() not in _NOT_A_BOARD:
            return ats, token.lower()
    return None


SEARCH_SITES = {'ashby': 'jobs.ashbyhq.com', 'greenhouse': 'greenhouse.io',
                'lever': 'jobs.lever.co'}


def boards_in(query: str, max_results: int = 15) -> set:
    """Boards whose postings a web search for `query` turns up: {(ats, token)}."""
    from ddgs import DDGS
    hits = DDGS().text(query, max_results=max_results) or []
    return {b for b in (board_of(h.get('href', '')) for h in hits) if b}
