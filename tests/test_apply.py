"""Applications she fills in and only the user sends (apply.py, skills/application_form.py,
ADR 0014). The approval rules run on a stubbed form; the browser runs against made-up forms on
a local server that counts what it receives. No network. All names are invented."""
import http.server
import json
import os
import tempfile
import threading
import unittest
from unittest.mock import MagicMock, patch
from urllib.parse import parse_qs, urlparse

import apply
import engine
from skills import application_form as form
from skills import commitment_manager as cm

CV = ("Alex Example\nalex@example.com | +1 212 555 0123 | linkedin.com/in/alexexample\n"
      "Northwind, Senior Engineer, 2019 to now. Built payment services in Go.")
JOB = {'id': '7', 'title': 'Backend Engineer', 'location': 'Remote', 'text': 'Go services.',
       'url': 'https://job-boards.greenhouse.io/acme/jobs/7', 'posted': ''}
LINK = JOB['url']


def q(label, kind='text', required=True, options=(), n=1):
    return {'label': label, 'kind': kind, 'required': required, 'options': list(options),
            'help': '', 'key': f"{kind}|{label.lower()}|{n}"}


FIELDS = [q('Email'), q('Resume/CV', 'file'), q('Do you need visa sponsorship?', 'choice', True, ['Yes', 'No']),
          q('Why Acme?', 'long'), q('Gender', 'combo', False, ['Male', 'Female', 'Decline to say'])]
DRAFTED = [{'n': 1, 'from': 'resume', 'answer': 'alex@example.com'},
           {'n': 4, 'from': 'written', 'answer': 'I have built payment services in Go.'}]


class _Apply(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.sent, self.form_sends = [], []
        self.model = {'answers': list(DRAFTED)}

        def send(url, fields, answers, files):
            self.form_sends.append((answers, files))
            return {'outcome': 'submitted', 'detail': 'ok', 'picture': b'png', 'picked': {}}
        for p in (patch.object(cm, 'DB_PATH', os.path.join(self.dir, 'c.db')),
                  patch.object(apply, 'FILES_DIR', os.path.join(self.dir, 'files')),
                  patch('notify.send_telegram', side_effect=lambda t, buttons=None:
                        self.sent.append((t, buttons)) or True),
                  patch.object(engine, 'ask', side_effect=lambda *a, **k: json.dumps(self.model)),
                  patch.object(apply.job_boards, 'posting', return_value=JOB),
                  patch.object(form, 'read', return_value=[dict(f) for f in FIELDS]),
                  patch.object(form, 'send', side_effect=send),
                  patch('applications.track', return_value='Tracking A1'),
                  patch('documents.text_of', return_value=(CV, 1))):
            p.start()
            self.addCleanup(p.stop)
        cm.init_db()

    def resume(self, data=b'%PDF one', name='Alex_Resume.pdf'):
        return apply.use_resume(apply.offer_resume(data, name))

    def tap(self):
        """The Submit button of the newest review, as (draft id, code)."""
        buttons = [b for _, b in self.sent if b][-1]
        _, draft, code = buttons[0][0]['callback_data'].split(':')
        return int(draft), code

    def ready(self):
        self.resume()
        apply.prepare(LINK)
        apply.answer({'3': 'no'})


class TestOnlyTheirTapSends(_Apply):
    def test_the_whole_way_through(self):
        self.resume()
        told = apply.prepare(LINK)
        self.assertIn('3. Do you need visa sponsorship?', told)
        text, buttons = self.sent[-1]
        self.assertIsNone(buttons)                              # incomplete: nothing to tap
        self.assertIn('I need these from you', text)
        apply.answer({'3': 'no'})
        self.assertIn('→ No (you just told me)', self.sent[-1][0])
        self.assertEqual(self.form_sends, [])
        self.assertEqual(apply.approve(*self.tap()), '')
        said, picture = apply.submit_approved(self.tap()[0])
        self.assertIn('Submitted: Backend Engineer at Acme', said)
        self.assertEqual(picture, b'png')
        answers, files = self.form_sends[0]
        self.assertEqual(answers[FIELDS[2]['key']], 'No')
        self.assertTrue(files['resume'].endswith('Alex_Resume.pdf'))

    def test_a_draft_nobody_approved_is_never_sent(self):
        self.ready()
        with self.assertRaises(PermissionError):
            apply.submit_approved(self.tap()[0])
        self.assertEqual(self.form_sends, [])

    def test_an_old_button_does_nothing_once_an_answer_or_the_resume_changed(self):
        self.ready()
        old = self.tap()
        apply.answer({'3': 'yes'})
        self.assertIn('changed', apply.approve(*old))
        self.assertEqual(apply.approve(old[0], 'made-up-code')[:10], 'That draft')
        new = self.tap()
        self.resume(b'%PDF two', 'Alex_Resume_v2.pdf')
        self.assertIn('changed', apply.approve(*new))

    def test_a_second_tap_sends_nothing(self):
        self.ready()
        tap = self.tap()
        self.assertEqual(apply.approve(*tap), '')
        self.assertIn('already', apply.approve(*tap))
        apply.submit_approved(tap[0])
        self.assertIn('already', apply.approve(*tap))
        with self.assertRaises(PermissionError):
            apply.submit_approved(tap[0])
        self.assertEqual(len(self.form_sends), 1)

    def test_no_tool_can_approve_or_submit(self):
        import inspect
        from skills import job_search
        src = inspect.getsource(job_search)
        self.assertNotIn('approve(', src)
        self.assertNotIn('submit_approved', src)
        from skills.browser_manager import _is_forbidden
        self.assertTrue(_is_forbidden('Submit application'))

    def test_only_the_owners_own_tap_counts(self):
        import telegram_bot as bot
        self.ready()
        draft, code = self.tap()

        def press(who, chat='1'):
            with patch.object(bot, '_answer_callback'), patch.object(bot, '_drop_buttons'), \
                    patch.object(bot, 'send_message'), patch.object(bot.threading, 'Thread') as t:
                bot.handle_callback({'id': 'c', 'from': {'id': who}, 'data': f'apply:{draft}:{code}',
                                     'message': {'chat': {'id': chat}, 'message_id': 5}}, {'1'})
                return t.called
        self.assertFalse(press(2))                              # someone else in an allowed group
        self.assertTrue(press(1))

    def test_an_interrupted_send_is_reported_and_not_retried(self):
        self.ready()
        tap = self.tap()
        apply.approve(*tap)
        self.assertIn("can't tell whether it went through", apply.recover())
        self.assertEqual(apply.recover(), '')
        self.assertIn('already', apply.approve(*tap))

    def test_an_unconfirmed_send_is_not_called_submitted_or_recorded(self):
        import applications
        self.ready()
        apply.approve(*self.tap())
        with patch.object(form, 'send', return_value={'outcome': 'unsure', 'detail': '', 'picture': None}):
            said, _ = apply.submit_approved(self.tap()[0])
        self.assertIn('never confirmed', said)
        applications.track.assert_not_called()
        self.assertIn('never confirmed', apply.prepare(LINK))   # nor prepared again unasked
        self.assertIn('is drafted', apply.prepare(LINK, again=True).replace('is ready', 'is drafted'))


class TestWhatSheMayAnswer(_Apply):
    def drafted(self, *answers):
        self.model = {'answers': list(answers)}
        self.resume()
        apply.prepare(LINK)
        return apply._latest()['answers']

    def test_a_guess_at_a_sensitive_question_is_thrown_out(self):
        for source in ('resume', 'written'):
            got = self.drafted({'n': 3, 'from': source, 'answer': 'No'},
                               {'n': 5, 'from': source, 'answer': 'Male'})
            self.assertEqual(set(got), {FIELDS[1]['key']})       # the resume file, nothing else

    def test_an_earlier_answer_must_be_a_real_one(self):
        got = self.drafted({'n': 3, 'from': 'remembered', 'id': 99, 'answer': 'No'})
        self.assertNotIn(FIELDS[2]['key'], got)
        apply.answer({'3': 'No'})                               # now they have said it
        got = self.drafted({'n': 3, 'from': 'remembered', 'id': 1, 'answer': 'No'})
        self.assertEqual(got[FIELDS[2]['key']]['answer'], 'No')
        self.assertIn('you said', apply.review(apply._latest()))

    def test_a_contact_detail_not_in_the_resume_is_thrown_out(self):
        got = self.drafted({'n': 1, 'from': 'resume', 'answer': 'alex.example@example.org'})
        self.assertNotIn(FIELDS[0]['key'], got)

    def test_an_answer_that_is_not_a_choice_is_refused(self):
        self.drafted()
        self.assertIn('takes one of: Yes, No', apply.answer({'3': 'maybe'}))

    def test_what_they_wrote_for_one_company_is_not_kept_for_another(self):
        self.drafted()
        apply.answer({'3': 'No', '4': 'Because of Acme.'})
        self.assertEqual([r['question'] for r in apply._remembered()], ['Do you need visa sponsorship?'])

    def test_a_draft_that_came_back_broken_is_asked_for_once_more(self):
        self.resume()
        for replies, said in ((['{"answers": [{"n": 1, "from', json.dumps(self.model)], 'is drafted'),
                              (['nonsense', '{"answers": ['], 'drafting the answers failed')):
            with patch.object(engine, 'ask', side_effect=replies):
                self.assertIn(said, apply.prepare(LINK))

    def test_what_counts_as_sensitive(self):
        for asked in ('Expected salary', 'Are you legally authorized to work in the US?', 'Veteran Status',
                      'When can you start?', 'How did you hear about us?', 'I certify this is accurate',
                      'Did you use AI to write this application?', 'Have you previously worked at Acme?',
                      'Can you come to our London office three days a week?'):
            self.assertTrue(apply.SENSITIVE.search(asked), asked)
        for plain in ('First Name', 'LinkedIn Profile', 'School', 'Why do you want to work at Acme?',
                      'Describe a system you built with LLMs'):
            self.assertFalse(apply.SENSITIVE.search(plain), plain)

    def test_without_a_resume_or_a_known_site_nothing_is_prepared(self):
        self.assertIn('no resume chosen yet', apply.prepare(LINK))
        self.resume()
        self.assertIn('Greenhouse, Lever and Ashby only', apply.prepare('https://acme.example/jobs/1'))
        self.assertIn('No role R9', apply.prepare('R9'))


class TestResume(_Apply):
    def test_only_the_file_they_confirmed_is_used(self):
        self.assertTrue(apply.looks_like_resume('Alex_Example_Resume_2026.pdf'))
        self.assertTrue(apply.looks_like_resume('alex.pdf', 'my cv'))
        self.assertFalse(apply.looks_like_resume('lease.pdf', 'can you read this'))
        code = apply.offer_resume(b'%PDF', '../../Alex Resume.pdf')
        self.assertIsNone(apply.resume())
        self.assertIn("isn't the last file", apply.use_resume('nope'))
        apply.use_resume(code)
        self.assertEqual(apply.resume()['name'], 'Alex Resume.pdf')
        self.resume(b'%PDF new', 'New Resume.pdf')
        self.assertEqual(os.listdir(os.path.join(apply.FILES_DIR, 'resume')), ['New Resume.pdf'])


class TestResumeFromDrive(_Apply):
    def setUp(self):
        super().setUp()
        from skills import google_files as gf
        self.docs = [self.doc('one', 'Resume Platform'), self.doc('two', 'Resume General')]
        self.pdf = b'%PDF first'
        for name, fake in (('connected', lambda: True), ('can_read_theirs', lambda: True),
                           ('find', lambda words, limit=8: [d for d in self.docs
                                                            if words.lower() in d['name'].lower()]),
                           ('describe', lambda fid: next(d for d in self.docs if d['id'] == fid)),
                           ('doc_as_pdf', lambda fid: self.pdf)):
            p = patch.object(gf, name, side_effect=fake)
            p.start()
            self.addCleanup(p.stop)

    def doc(self, fid, name, kind='doc'):
        return {'id': fid, 'name': name, 'kind': kind, 'url': f'https://docs.google.com/{fid}',
                'modified': '2026-10-20', 'edited': '2026-10-20T10:00:00Z'}

    def test_with_several_the_user_chooses(self):
        self.assertIn('use_resume', apply.prepare(LINK))
        told = apply.resume_from_drive()
        self.assertIn('Resume Platform', told)
        self.assertIn('Resume General', told)
        self.assertIsNone(apply.resume())
        self.assertIn('Resume General.pdf', apply.resume_from_drive('resume general'))
        self.assertEqual(apply.resume()['source'], 'two')
        apply.prepare(LINK)
        self.assertIn('Resume General.pdf (your Google Doc, as edited Oct 20)', self.sent[-1][0])

    def test_an_edit_to_the_doc_is_picked_up_by_the_next_application(self):
        apply.resume_from_drive('general')
        apply.prepare(LINK)
        apply.answer({'3': 'No'})
        old = self.tap()
        self.pdf, self.docs[1] = b'%PDF second', self.docs[1] | {'edited': '2026-12-01T09:00:00Z'}
        apply.prepare(LINK)
        self.assertIn('as edited Dec 1', self.sent[-1][0])
        with open(apply.resume()['path'], 'rb') as f:
            self.assertEqual(f.read(), b'%PDF second')
        self.assertTrue(apply.approve(*old))                    # the old button is dead

    def test_google_being_down_uses_the_last_copy(self):
        from skills import google_files as gf
        apply.resume_from_drive('general')
        with patch.object(gf, 'describe', side_effect=gf.Unavailable('down')):
            self.assertIn('is drafted', apply.prepare(LINK))

    def test_what_she_cannot_fetch_is_said_plainly(self):
        self.docs = [self.doc('s', 'Resume scores', 'sheet')]
        self.assertIn("isn't a Google Doc", apply.resume_from_drive('resume'))
        self.docs = []
        self.assertIn('No Google Doc of theirs', apply.resume_from_drive())
        self.assertIsNone(apply.resume())

    def test_a_draft_shown_again_names_the_file_that_would_go(self):
        apply.resume_from_drive('general')
        apply.prepare(LINK)
        self.assertIn('prepare it again', apply.resume_from_drive('platform'))
        apply.answer({'3': 'No'})
        self.assertIn('Resume Platform.pdf', self.sent[-1][0])
        self.assertNotIn('Resume General.pdf', self.sent[-1][0])

    def test_a_resume_changed_after_the_tap_is_not_sent(self):
        apply.resume_from_drive('general')
        apply.prepare(LINK)
        apply.answer({'3': 'No'})
        tap = self.tap()
        self.assertEqual(apply.approve(*tap), '')
        self.pdf = b'%PDF other'
        apply.resume_from_drive('platform')
        self.assertIn('Not sent', apply.submit_approved(tap[0])[0])
        self.assertEqual(self.form_sends, [])


class TestLinks(unittest.TestCase):
    def test_a_posting_leads_to_its_form(self):
        gh = 'https://job-boards.greenhouse.io/embed/job_app?for=acme&token=7'
        for url, key, want in (
                ('https://boards.greenhouse.io/acme/jobs/7?utm=x', '', gh), (LINK, '', gh), (gh, '', gh),
                ('https://acme.example/careers?gh_jid=7', 'greenhouse:acme:7', gh),
                ('https://jobs.lever.co/Acme/1234abcd-12/apply', '', 'https://jobs.lever.co/Acme/1234abcd-12/apply'),
                ('https://jobs.ashbyhq.com/acme/1234abcd-12', '', 'https://jobs.ashbyhq.com/acme/1234abcd-12/application')):
            self.assertEqual(form.locate(url, key)[3], want)
        for url in ('https://acme.example/careers?gh_jid=7', 'https://jobs.lever.co.evil.example/acme/1234abcd-12', ''):
            self.assertIsNone(form.locate(url))

    def test_a_place_is_the_city_asked_for(self):
        shown = ['New York, USA', 'New York, NY, USA', 'New York Mills, New York, United States']
        self.assertEqual(form._near('New York, New York, United States', shown), 1)
        self.assertIsNone(form._near('Lisbon, Portugal', shown))


# ---- the browser, on made-up forms -------------------------------------------------------

PAGE = """<html><body><h1>Backend Engineer</h1><p>Thank you for your interest in Acme.</p>
<form id=f onsubmit="return go(event)">
<div class=field-wrapper><label for=em>Email<span>*</span></label><input id=em type=text aria-required=true></div>
<div class=field-wrapper><div class=file-upload><div class=upload-label>Resume/CV*</div><input id=cv type=file onchange="up(this)"><p id=fn></p></div></div>
<div class=select><label id=c-label for=c>Country*</label><input id=c role=combobox aria-required=true aria-controls=lb onclick="lb.hidden=false"
  onkeydown="if(event.key=='Escape')lb.hidden=true"><ul id=lb role=listbox hidden><li role=option onclick="pick(this)">Portugal</li><li role=option onclick="pick(this)">Spain</li></ul></div>
<li class=application-question><div class=application-label>Sponsorship needed?<span class=required>✱</span></div>
 <label><input type=radio name=sp value=Yes required>Yes</label><label><input type=radio name=sp value=No required>No</label></li>
<div class=ashby-application-form-field-entry><label class="ashby-application-form-question-title _required_x">In Lisbon?</label>
 <div role=group><button type=button data-option=yes aria-pressed=false onclick="press(this)">Yes</button><button type=button data-option=no aria-pressed=false onclick="press(this)">No</button><input type=checkbox tabindex=-1 name=x style="opacity:0"></div></div>
<fieldset><legend>Languages</legend><label><input type=checkbox name=l value=a checked>Go</label><label><input type=checkbox name=l value=b>Python</label></fieldset>
EXTRA<textarea name=g-recaptcha-response style="display:none"></textarea>
<div id=msg role=alert></div><button type=submit>Submit application</button></form><script>
const mode='MODE';
function pick(o){c.value=o.innerText;lb.hidden=true}
function press(b){b.parentElement.querySelectorAll('button').forEach(x=>x.setAttribute('aria-pressed',x===b));
 if(mode=='more')document.getElementById('more').hidden=false}
function up(i){fn.innerText=i.files[0].name+(mode=='nofile'?' failed to upload':'');em.value='from-resume@example.com'}
async function go(e){e.preventDefault();
 const v={email:em.value,file:cv.files[0].name,country:c.value,sp:document.querySelector('[name=sp]:checked').value,
  lisbon:document.querySelector('[aria-pressed=true]').innerText,langs:[...document.querySelectorAll('[name=l]:checked')].map(x=>x.value)};
 if(mode=='refuse'){msg.innerText='Phone is required';return}
 await fetch('/sent',{method:'POST',body:JSON.stringify(v)});
 if(mode=='bot')msg.innerText='Please verify you are human';
 if(mode=='ok')document.body.innerHTML='<h2>Thank you for applying!</h2>'}
</script></body></html>"""


def _chromium() -> bool:
    try:
        from playwright.sync_api import sync_playwright
        with sync_playwright() as p:
            return os.path.exists(p.chromium.executable_path)
    except Exception:
        return False


@unittest.skipUnless(_chromium(), "Chromium for Playwright isn't installed")
class TestOnAMadeUpForm(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.received = received = []

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                mode = parse_qs(urlparse(self.path).query).get('mode', ['ok'])[0]
                extra = ('<div class=field-wrapper><label for=s>Salary*</label><input id=s type=text></div>'
                         if mode == 'new' else '<div class=field-wrapper id=more hidden><label for=m>'
                         'Which street?*</label><input id=m type=text></div>' if mode == 'more' else '')
                self.send_response(200)
                self.send_header('Content-Type', 'text/html; charset=utf-8')
                self.end_headers()
                self.wfile.write(PAGE.replace('MODE', mode).replace('EXTRA', extra).encode())

            def do_POST(self):
                received.append(json.loads(self.rfile.read(int(self.headers['Content-Length']))))
                self.send_response(204)
                self.end_headers()

            def log_message(self, *a):
                pass
        for name in ('SETTLE', 'UPLOAD'):
            p = patch.object(form, name, 150)
            p.start()
            cls.addClassCleanup(p.stop)
        cls.server = http.server.ThreadingHTTPServer(('127.0.0.1', 0), Handler)
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()
        cls.url = f'http://127.0.0.1:{cls.server.server_port}/?mode='
        cls.fields = form.read(cls.url + 'ok')
        cls.cv = os.path.join(tempfile.mkdtemp(), 'Alex_Resume.pdf')
        with open(cls.cv, 'wb') as f:
            f.write(b'%PDF-1.4')

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()

    def send(self, mode, **change):
        self.received.clear()
        said = {'Email': 'alex@example.com', 'Resume/CV': 'resume', 'Country': 'Portugal',
                'Sponsorship needed?': 'No', 'In Lisbon?': 'Yes', 'Languages': ['Python']} | change
        with patch.object(form, 'SUBMIT_WAIT', 3):
            return form.send(self.url + mode, self.fields, {f['key']: said[f['label']] for f in self.fields},
                             {'resume': self.cv})

    def test_the_questions_are_read(self):
        self.assertEqual([(f['label'], f['kind'], f['required'], f['options']) for f in self.fields], [
            ('Email', 'text', True, []), ('Resume/CV', 'file', True, []),
            ('Country', 'combo', True, ['Portugal', 'Spain']),
            ('Sponsorship needed?', 'choice', True, ['Yes', 'No']),
            ('In Lisbon?', 'buttons', True, ['Yes', 'No']), ('Languages', 'many', False, ['Go', 'Python'])])

    def test_what_arrives_is_what_was_approved_once(self):
        got = self.send('ok')
        self.assertEqual(got['outcome'], 'submitted')
        self.assertTrue(got['picture'])
        self.assertEqual(self.received, [{'email': 'alex@example.com', 'file': 'Alex_Resume.pdf',
                                          'country': 'Portugal', 'sp': 'No', 'lisbon': 'Yes', 'langs': ['b']}])

    def test_nothing_is_sent_when_something_is_off(self):
        for mode, change, outcome in (('new', {}, 'changed'), ('more', {}, 'changed'),
                                      ('nofile', {}, 'unfilled'), ('ok', {'Country': 'France'}, 'unfilled')):
            got = self.send(mode, **change)
            self.assertEqual((mode, got['outcome']), (mode, outcome))
            self.assertEqual(self.received, [])

    def test_she_says_submitted_only_on_seeing_it(self):
        for mode, outcome in (('bot', 'stopped'), ('refuse', 'refused'), ('silent', 'unsure')):
            self.assertEqual((mode, self.send(mode)['outcome']), (mode, outcome))
            self.assertLessEqual(len(self.received), 1)         # pressed once, whatever it said


if __name__ == '__main__':
    unittest.main()
