"""An application form on the web: read its questions, and fill it once the user has said yes.

Greenhouse, Lever and Ashby only: their forms need no account, and each lays its questions out
the same way for every company. `read` opens the form and types nothing. These forms send a
file to the company the moment it is attached, and some save each answer as it is typed, so
nothing of the user's goes near the page until apply.py holds their approval; `send` is the
only thing here that fills one in, and only apply.py calls it.

`send` is built so that what goes out is what they approved, or nothing does:
  - the form is read again first, and must ask exactly what it asked when they approved;
  - every answer is read back from the page after it is typed;
  - submit is pressed once. "Submitted" is only ever said on seeing the confirmation. If
    neither a confirmation nor a refusal shows, the answer is "unsure", never a second try.
All three sites check for bots. She doesn't disguise herself or answer those checks: when one
stops her she says so, and the user finishes the form themselves.
"""
import re
from collections import Counter
from urllib.parse import parse_qs, urlparse

OPTIONS_SHOWN = 60          # a longer list (countries, schools) is typed into, not listed
SUBMIT_WAIT = 30            # seconds to wait for the page to say what happened
SETTLE = 2500               # ms for a page to finish: the form rendering, a search answering
UPLOAD = 3500               # ms for an attached file to upload

_POSTING = (
    ('lever', re.compile(r'^(?P<host>jobs(?:\.eu)?\.lever\.co)$'), re.compile(r'^/([\w.-]+)/([\w-]{8,})')),
    ('ashby', re.compile(r'^(?P<host>jobs\.ashbyhq\.com)$'), re.compile(r'^/([^/]+)/([\w-]{8,})')),
    ('greenhouse', re.compile(r'^(?P<host>(?:job-)?boards(?:\.eu)?\.greenhouse\.io)$'),
     re.compile(r'^/([\w.-]+)/jobs/(\d+)')),
)

_CONFIRMED = re.compile(
    r"thank(s| you) for (applying|your (application|interest|submission))"
    r"|application (was |has been |is )?(successfully )?(submitted|received|sent)"
    r"|(we('ve| have)|successfully) received your application", re.I)
_CONFIRMED_URL = re.compile(r'/(thanks|confirmation|success)\b', re.I)
_NOT_UPLOADED = re.compile(r"fail(ed)? to upload|upload failed|(couldn'?t|could not|unable to) "
                           r"upload|file is too (big|large)", re.I)
_STOPPED = re.compile(
    r"security code|verification code|verify (that )?you('re| are)|not a robot|captcha"
    r"|flagged|possible spam|suspicious|unusual (activity|traffic)", re.I)


# Place names as the pickers spell them, so "New York, NY" finds "New York, New York, USA".
_STATES = dict(zip(
    "al ak az ar ca co ct de fl ga hi id il in ia ks ky la me md ma mi mn ms mo mt ne nv nh nj nm "
    "ny nc nd oh ok or pa ri sc sd tn tx ut vt va wa wv wi wy dc".split(),
    "alabama,alaska,arizona,arkansas,california,colorado,connecticut,delaware,florida,georgia,"
    "hawaii,idaho,illinois,indiana,iowa,kansas,kentucky,louisiana,maine,maryland,massachusetts,"
    "michigan,minnesota,mississippi,missouri,montana,nebraska,nevada,new hampshire,new jersey,"
    "new mexico,new york,north carolina,north dakota,ohio,oklahoma,oregon,pennsylvania,"
    "rhode island,south carolina,south dakota,tennessee,texas,utah,vermont,virginia,washington,"
    "west virginia,wisconsin,wyoming,district of columbia".split(',')))
_COUNTRIES = {'usa': 'united states', 'us': 'united states', 'uk': 'united kingdom',
              'gbr': 'united kingdom', 'prt': 'portugal', 'can': 'canada'}


class FormError(Exception):
    """The form can't be read or used, with a reason fit to tell the user."""


def locate(url: str, job_key: str = ''):
    """(system, company's board, posting id, the form's address), or None if the link isn't a
    posting on one of the three. job_key ('greenhouse:acme:123') settles a posting that lives
    on the company's own site."""
    parts = urlparse((url or '').strip())
    for ats, host, path in _POSTING:
        if host.match(parts.netloc.lower()):
            m = path.match(parts.path)
            if m:
                return ats, m.group(1), m.group(2), _form_url(ats, parts.netloc.lower(), *m.groups())
            q = parse_qs(parts.query)                       # Greenhouse's embedded form
            if ats == 'greenhouse' and q.get('for') and q.get('token'):
                return ats, q['for'][0], q['token'][0], _form_url(
                    ats, parts.netloc.lower(), q['for'][0], q['token'][0])
    ats, _, rest = (job_key or '').partition(':')
    board, _, posting = rest.partition(':')
    hosts = {'greenhouse': 'job-boards.greenhouse.io', 'lever': 'jobs.lever.co',
             'ashby': 'jobs.ashbyhq.com'}
    if ats in hosts and board and posting:
        return ats, board, posting, _form_url(ats, hosts[ats], board, posting)
    return None


def _form_url(ats, host, board, posting):
    if ats == 'lever':
        return f'https://{host}/{board}/{posting}/apply'
    if ats == 'ashby':
        return f'https://{host}/{board}/{posting}/application'
    return f"https://{host.replace('boards.', 'job-boards.') if host.startswith('boards') else host}" \
           f'/embed/job_app?for={board}&token={posting}'


# Finds every question and tags its controls data-aria-q="<number>" for `send` to use. A
# question is one control, or a set of radios/checkboxes/yes-no buttons that answer together.
_READ_JS = r"""() => {
  const clean = s => (s || '').replace(/\s+/g, ' ').trim();
  const bare = s => clean(clean(s).replace(/\s*[*✱]\s*$/, '').replace(/[*✱]\s*$/, ''));
  const BOX = '.application-question, .ashby-application-form-field-entry, fieldset, .field-wrapper, .select, .file-upload';
  const TITLE = '.ashby-application-form-question-title, .application-label, legend, .upload-label, .label, label';
  const shown = e => { const r = e.getBoundingClientRect(), s = getComputedStyle(e);
                       return r.width > 0 && r.height > 0 && s.visibility !== 'hidden'; };
  document.querySelectorAll('[data-aria-q]').forEach(e => e.removeAttribute('data-aria-q'));
  const out = [], groups = {};
  const optionText = c => clean((c.labels && c.labels[0] && c.labels[0].innerText) || c.value);
  const add = (els, kind, title, box, options) => {
    if (!clean(title)) return;
    const n = out.length;
    els.forEach(e => e.setAttribute('data-aria-q', n));
    const t = box && box.querySelector(TITLE);
    const required = /[*✱]\s*$/.test(clean(title)) || els.some(e => e.required || e.getAttribute('aria-required') === 'true')
      || !!(t && /required/i.test(t.className + '')) || !!(t && t.querySelector('.required'));
    let help = clean(box ? box.innerText : '');
    if (help.length > 700) help = help.slice(0, 700);
    out.push({label: bare(title), kind, required, options: options || [], help: (options || []).length ? '' : help});
  };
  const titleOf = (c, box) => {
    if (box) { const t = [...box.querySelectorAll(TITLE)].find(x => !(x.tagName === 'LABEL' && x.querySelector('input')));
               if (t && clean(t.innerText)) return t.innerText; }
    return (c.labels && c.labels[0] && c.labels[0].innerText) || c.getAttribute('aria-label') || '';
  };
  for (const c of document.querySelectorAll('input, select, textarea, [role=group]')) {
    const type = (c.type || '').toLowerCase(), box = c.closest(BOX);
    if (c.getAttribute('role') === 'group') {
      const buttons = [...c.querySelectorAll('button[data-option], button[aria-pressed]')];
      if (buttons.length && shown(c)) add(buttons, 'buttons', titleOf(c, box), box, buttons.map(b => clean(b.innerText)));
      continue;
    }
    if (c.closest('[role=group]') && c.closest('[role=group]').querySelector('button[aria-pressed]')) continue;
    if (['hidden', 'submit', 'button', 'image', 'reset', 'search', 'password'].includes(type)) continue;
    if (/captcha/i.test(c.name + c.id)) continue;
    if (type === 'file') { if (box) add([c], 'file', titleOf(c, box), box); continue; }
    if (c.getAttribute('aria-hidden') === 'true' || (c.tabIndex < 0 && !c.name)) continue;
    if (type === 'radio' || type === 'checkbox') {
      const key = type + ':' + (c.name || (box ? titleOf(c, box) : optionText(c)));
      if (!groups[key]) { groups[key] = {els: [], box, type}; out.push(groups[key]); }
      groups[key].els.push(c);
      continue;
    }
    if (!shown(c)) continue;
    if (c.tagName === 'SELECT')
      add([c], 'select', titleOf(c, box), box, [...c.options].filter(o => o.value !== '').map(o => clean(o.text)));
    else if (c.id === 'location-input')                 // Lever's place picker
      add([c], 'search', titleOf(c, box), box);
    else if (c.getAttribute('role') === 'combobox')
      add([c], 'combo', (c.labels && c.labels[0] && c.labels[0].innerText) || titleOf(c, box), box);
    else
      add([c], c.tagName === 'TEXTAREA' ? 'long' : 'text',
          (box && box.matches('.application-question, .ashby-application-form-field-entry') ? titleOf(c, box)
            : (c.labels && c.labels[0] && c.labels[0].innerText)) || titleOf(c, box), box);
  }
  // Radios and checkboxes were kept in page order as placeholders; describe them now.
  return out.map((g, n) => {
    if (!g.els) { document.querySelectorAll(`[data-aria-q="${n}"]`); return g; }
    const names = g.els.map(optionText);
    let title = titleOf(g.els[0], g.box);
    const sharesBox = g.box && [...g.box.querySelectorAll('input:not([type=hidden])')].some(e => !g.els.includes(e));
    if (!clean(title) || sharesBox) title = names.length > 1 ? names[0] : (names[0] || title);
    g.els.forEach(e => e.setAttribute('data-aria-q', n));
    const t = g.box && g.box.querySelector(TITLE);
    return {label: bare(title), kind: g.type === 'radio' ? 'choice' : (names.length > 1 ? 'many' : 'tick'),
            required: !sharesBox && (/[*✱]\s*$/.test(clean(title)) || g.els.some(e => e.required)
              || !!(t && (/required/i.test(t.className + '') || t.querySelector('.required')))),
            options: names, help: ''};
  });
}"""


def _open(p, url):
    browser = p.chromium.launch(headless=True)
    page = browser.new_page(viewport={'width': 1200, 'height': 1600})
    try:
        r = page.goto(url, wait_until='domcontentloaded', timeout=40000)
        if r is not None and r.status in (404, 410):
            raise FormError("That posting is gone: the page no longer exists.")
        page.wait_for_selector('input[type=file], textarea, input[type=email]', timeout=15000)
        page.wait_for_timeout(SETTLE)                 # the rest of the form renders after the first field
    except FormError:
        browser.close()
        raise
    except Exception as e:
        browser.close()
        raise FormError("I couldn't find an application form on that page; the role may have "
                        "closed.") from e
    return browser, page


def _q(page, n):
    return page.locator(f'[data-aria-q="{n}"]')


def _listbox(page, n):
    """The open dropdown's options belonging to this field (a page may hold other lists)."""
    if _q(page, n).first.get_attribute('id') == 'location-input':        # Lever
        return page.locator('.dropdown-location:visible')
    owner = _q(page, n).first.get_attribute('aria-controls') or \
        _q(page, n).first.get_attribute('aria-owns')
    if owner:
        return page.locator(f'[id="{owner}"] [role=option]')
    return page.locator('[role=listbox]:visible [role=option]')


def _questions(page) -> list:
    """The form's questions in order, with each dropdown opened once to list its choices."""
    fields = page.evaluate(_READ_JS)
    for n, f in enumerate(fields):
        if f['kind'] != 'combo':
            continue
        try:
            _q(page, n).first.click(timeout=4000)
            page.wait_for_timeout(350)
            f['options'] = [' '.join(t.split()) for t in _listbox(page, n).all_inner_texts()]
        except Exception:
            f['options'] = []
        page.keyboard.press('Escape')
        if not f['options'] or len(f['options']) > OPTIONS_SHOWN:
            f['kind'], f['options'] = 'search', []
    seen = {}
    for f in fields:                                # the same words asked twice are two questions
        key = f"{f['kind']}|{f['label'].lower()}"
        seen[key] = seen.get(key, 0) + 1
        f['key'] = f"{key}|{seen[key]}"
    return fields


def read(url: str) -> list:
    """The questions on the form at this address: [{key, label, kind, required, options, help}].
    kind: text | long | select | combo | search | choice | many | tick | buttons | file."""
    from playwright.sync_api import sync_playwright
    with sync_playwright() as p:
        browser, page = _open(p, url)
        try:
            fields = _questions(page)
        finally:
            browser.close()
    if not any(f['kind'] == 'file' for f in fields) or len(fields) < 3:
        raise FormError("I couldn't make sense of that application form.")
    return fields


def _norm(s) -> str:
    return ' '.join(str(s or '').split()).lower()


def _words(place: str) -> Counter:
    """The words of a choice, with a trailing part like NY or USA written out."""
    parts = [' '.join(p.split()).lower() for p in str(place).split(',')]
    parts = parts[:1] + [_STATES.get(p) or _COUNTRIES.get(p) or p for p in parts[1:]]
    return Counter(re.findall(r'\w+', ' '.join(parts)))


def _near(want: str, options: list):
    """The one choice in a long list that is what was asked for, or None: all of its words
    must be there, as often as asked ("New York, New York" is the city, not the state), and
    the shortest such choice wins."""
    asked = _words(want)
    hits = [i for i, o in enumerate(options) if asked and not asked - _words(o)]
    return min(hits, key=lambda i: len(options[i])) if hits else None


def _fill_one(page, n, f, answer, files):
    """Put one answer in and read it back. Returns what is wrong, or None."""
    el, kind = _q(page, n), f['kind']
    if kind == 'file':
        path = files[answer]
        el.first.set_input_files(path)
        page.wait_for_timeout(UPLOAD)                 # it uploads, and may prefill other fields
        name = path.replace('\\', '/').rsplit('/', 1)[-1]
        said = page.inner_text('body')              # it can show the name and still have failed
        ok = name.lower() in page.content().lower() and not _NOT_UPLOADED.search(said)
        return None if ok else "the file didn't attach"
    if kind in ('text', 'long'):
        el.first.fill(answer)
        el.first.blur()
        got = el.first.input_value()
        same = _norm(got) == _norm(answer) or (re.sub(r'\D', '', got) and
                                               re.sub(r'\D', '', got)[-9:] == re.sub(r'\D', '', answer)[-9:]
                                               and not re.search(r'[a-z]', answer, re.I))
        return None if same else f"it holds {got[:60]!r}"
    if kind == 'select':
        el.first.select_option(label=answer)
        got = el.first.evaluate("e => e.options[e.selectedIndex].text")
        return None if _norm(got) == _norm(answer) else f"it holds {got[:60]!r}"
    if kind in ('combo', 'search'):
        el.first.click()
        if kind == 'search':
            el.first.fill('')
            el.first.press_sequentially(answer.split(',')[0], delay=40)
            page.wait_for_timeout(SETTLE)
        else:
            page.wait_for_timeout(350)
        texts = [' '.join(t.split()) for t in _listbox(page, n).all_inner_texts()]
        at = next((i for i, t in enumerate(texts) if _norm(t) == _norm(answer)), None)
        if at is None and kind == 'search':
            at = _near(answer, texts)
        if at is None:
            page.keyboard.press('Escape')
            return "that choice isn't in its list"
        _listbox(page, n).nth(at).click()
        page.wait_for_timeout(300)
        held = el.first.evaluate("""e => { const b = e.closest('.select, .field-wrapper, .ashby-application-form-field-entry')
            || e.parentElement.parentElement; return (e.value || '') + ' ' + b.innerText; }""")
        code = re.search(r'\+\d+$', texts[at])       # a phone's country shows only its code
        took = _norm(texts[at])[:40] in _norm(held) or (code and code.group(0) in held.split())
        if took and _norm(texts[at]) != _norm(answer):
            f['picked'] = texts[at]
        return None if took else "the choice didn't take"
    if kind == 'buttons':
        at = [_norm(o) for o in f['options']].index(_norm(answer))
        el.nth(at).click()
        page.wait_for_timeout(200)
        return None if el.nth(at).get_attribute('aria-pressed') == 'true' else "the choice didn't take"
    # choice | many | tick: set every box to what was approved, so a preset tick is undone
    want = {_norm(a) for a in (answer if isinstance(answer, list) else [answer])}
    for i, o in enumerate(f['options']):
        on = _norm(o) in want
        box = el.nth(i)
        if kind != 'choice' and box.is_checked() and not on:
            box.uncheck(force=True)
        elif on and not box.is_checked():
            try:
                box.check(timeout=3000)
            except Exception:
                box.check(force=True)
    held = {_norm(o) for i, o in enumerate(f['options']) if el.nth(i).is_checked()}
    return None if held == want else "the choice didn't take"


def fill(page, fields: list, answers: dict, files: dict) -> list:
    """Fill the open form from {key: answer}. Files go first, because a résumé can overwrite
    what is already typed. Returns what went wrong, one line per question; empty is all well."""
    wrong = []
    order = sorted(range(len(fields)), key=lambda n: fields[n]['kind'] != 'file')
    for n in order:
        f = fields[n]
        if f['key'] not in answers:
            continue
        try:
            problem = _fill_one(page, n, f, answers[f['key']], files)
        except Exception as e:
            problem = f"it couldn't be filled ({type(e).__name__})"
        if problem:
            wrong.append(f"{f['label'][:90]}: {problem}")
    return wrong


def _submit_button(page):
    found = page.get_by_role('button', name=re.compile(r'^\s*submit( my| your)? application\s*$', re.I))
    visible = [found.nth(i) for i in range(found.count()) if found.nth(i).is_visible()]
    return visible[0] if len(visible) == 1 else None


def _challenged(page) -> bool:
    """Whether a bot check is showing a puzzle (its frame is always there, but tiny or hidden)."""
    for frame in page.query_selector_all('iframe[src*=captcha], iframe[title*=challenge]'):
        box = frame.bounding_box()
        if box and frame.is_visible() and box['height'] > 250 and box['width'] > 250 and box['y'] > -100:
            return True
    return False


def _after(page, before: str) -> tuple:
    """(outcome, detail) once submit was pressed."""
    for _ in range(SUBMIT_WAIT):
        page.wait_for_timeout(1000)
        try:
            text, url = page.inner_text('body'), page.url
            fresh = '\n'.join(line for line in text.splitlines() if line.strip() and line not in before)
            said = _CONFIRMED.search(fresh)
            if said or (_CONFIRMED_URL.search(url) and _submit_button(page) is None):
                return 'submitted', said.group(0) if said else 'the confirmation page'
            stop = _STOPPED.search(fresh)
            if stop or _challenged(page):
                return 'stopped', stop.group(0) if stop else 'a bot check'
            errors = [e.inner_text().strip() for e in page.query_selector_all(
                '[role=alert], .helper-text--error, [class*=error-message], [class*=errorMessage]')
                if e.is_visible()]
            errors = [e for e in dict.fromkeys(errors) if e and e in fresh]
            if errors:
                return 'refused', '; '.join(errors)[:300]
        except Exception:
            continue                                # the page is changing under us: look again
    return 'unsure', 'the page never said whether it went through'


def send(url: str, approved: list, answers: dict, files: dict) -> dict:
    """Fill the form with the approved answers and press submit once.

    approved: the questions as they were when the user approved; answers: {key: answer}.
    Returns {outcome, detail, picture, picked}; picked: what a search list called an answer
    ('New York' became 'New York, NY, USA'). outcome: submitted | changed (it asks something else now;
    nothing sent) | unfilled (an answer wouldn't go in; not submitted) | stopped (a bot check)
    | refused (the form reported errors) | unsure."""
    from playwright.sync_api import sync_playwright

    def shape(fields):
        return [(f['key'], f['required'], f['options']) for f in fields]

    with sync_playwright() as p:
        browser, page = _open(p, url)

        def result(outcome, detail):
            try:
                picture = page.screenshot(full_page=False)
            except Exception:
                picture = None
            return {'outcome': outcome, 'detail': detail, 'picture': picture}

        try:
            fields = _questions(page)
            if shape(fields) != shape(approved):
                return result('changed', 'the form is not the one you approved')
            wrong = fill(page, fields, answers, files)
            if wrong:
                return result('unfilled', '; '.join(wrong)[:600])
            keys = {f['key'] for f in fields}       # an answer can make the form ask more
            now = page.evaluate(_READ_JS)
            more = [f['label'] for f in now if f['required'] and
                    not any(k.split('|')[1] == f['label'].lower() for k in keys)]
            if more:
                return result('changed', 'after those answers it also asks: ' + '; '.join(more)[:400])
            button = _submit_button(page)
            if button is None:
                return result('unfilled', "I couldn't find its submit button")
            before = page.inner_text('body')
            button.click()
            out = result(*_after(page, before))
            out['picked'] = {f['label']: f['picked'] for f in fields if f.get('picked')}
            return out
        finally:
            browser.close()
