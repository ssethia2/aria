"""The job scout (jobs.py, skills/job_boards.py, engine.JobScoutMonitor).

Network and models are mocked: the boards, the search and the judges are fakes.
All companies are invented.

Run: python3 -m unittest discover tests
"""
import os
import tempfile
import unittest
from datetime import datetime
from unittest.mock import MagicMock, patch

import engine
import jobs
from skills import commitment_manager as cm
from skills import job_boards as jb


def _resp(status=200, body=None):
    r = MagicMock(status_code=status)
    r.json.return_value = body
    r.raise_for_status = MagicMock()
    return r


class TestBoards(unittest.TestCase):
    def test_each_system_reads_into_one_shape(self):
        gh = {'jobs': [{'id': 11, 'title': 'Backend Engineer', 'location': {'name': 'Lisbon'},
                        'absolute_url': 'https://x/11', 'first_published': '2026-11-30T10:00:00'}]}
        lever = [{'id': 'ab', 'text': 'Platform Engineer',
                  'categories': {'location': 'Remote'}, 'workplaceType': 'remote',
                  'hostedUrl': 'https://jobs.lever.co/acme/ab', 'createdAt': 1764500000000,
                  'descriptionPlain': 'Build the platform.',
                  'lists': [{'text': 'You have', 'content': '<li>Go</li><li>Postgres</li>'}]}]
        ashby = {'jobs': [{'id': 'z9', 'title': 'Staff Engineer', 'location': 'Porto',
                           'isRemote': True, 'jobUrl': 'https://jobs.ashbyhq.com/acme/z9',
                           'publishedAt': '2026-11-29', 'descriptionPlain': 'Lead things.',
                           'compensation': {'compensationTierSummary': '€90K – €110K'}},
                          {'id': 'hidden', 'title': 'Unlisted', 'isListed': False}]}
        with patch.object(jb.requests, 'get', side_effect=[_resp(body=gh), _resp(body=lever),
                                                           _resp(body=ashby)]):
            g = jb.postings('greenhouse', 'acme')
            l = jb.postings('lever', 'acme')
            a = jb.postings('ashby', 'acme')
        self.assertEqual(g[0], {'id': '11', 'title': 'Backend Engineer', 'location': 'Lisbon',
                                'url': 'https://x/11', 'posted': '2026-11-30T10:00:00', 'text': ''})
        self.assertEqual(l[0]['location'], 'Remote, remote')
        self.assertIn('Postgres', l[0]['text'])
        self.assertTrue(l[0]['posted'].startswith('2025-'))
        self.assertEqual([p['id'] for p in a], ['z9'])          # unlisted roles stay out
        self.assertIn('Pay: €90K', a[0]['text'])
        self.assertEqual(a[0]['location'], 'Porto, remote')

    def test_no_such_board_is_none(self):
        with patch.object(jb.requests, 'get', return_value=_resp(404)):
            self.assertIsNone(jb.postings('ashby', 'nobody'))

    def test_a_board_is_read_from_a_posting_link(self):
        self.assertEqual(jb.board_of('https://jobs.ashbyhq.com/Northwind/123'), ('ashby', 'northwind'))
        self.assertEqual(jb.board_of('https://job-boards.greenhouse.io/acme/jobs/9'),
                         ('greenhouse', 'acme'))
        self.assertEqual(jb.board_of('https://jobs.lever.co/blue-door/abc'), ('lever', 'blue-door'))
        self.assertIsNone(jb.board_of('https://boards.greenhouse.io/embed/job_app?for=acme'))
        self.assertIsNone(jb.board_of('https://www.example.com/jobs'))

    def test_find_board_tries_the_names_a_company_uses(self):
        tried = []

        def fake(ats, token):
            tried.append((ats, token))
            return [{'id': '1'}] if (ats, token) == ('lever', 'blue-door-labs') else None
        with patch.object(jb, 'postings', side_effect=fake):
            self.assertEqual(jb.find_board('Blue Door Labs, Inc.'), ('lever', 'blue-door-labs', 1))
        self.assertEqual(tried[0], ('ashby', 'bluedoorlabs'))


class _Store(unittest.TestCase):
    def setUp(self):
        self._p = patch.object(cm, 'DB_PATH', os.path.join(tempfile.mkdtemp(), 'c.db'))
        self._p.start()

    def tearDown(self):
        self._p.stop()

    def _board(self, company='Acme', ats='ashby', token='acme', origin='his'):
        with jobs.closing(jobs._conn()) as conn:
            conn.execute("INSERT INTO job_boards (company, ats, token, origin, added_at) "
                         "VALUES (?, ?, ?, ?, ?)", (company, ats, token, origin, jobs._now()))
            conn.commit()

    def _lead(self, title, fit=None, stage=None, status='new', company='Acme', posted='2026-11-30',
              why='Fits.', concern='', note=None):
        with jobs.closing(jobs._conn()) as conn:
            cur = conn.execute(
                "INSERT INTO job_leads (board_id, job_key, company, title, location, url, posted, "
                "first_seen, stage, fit, why, concern, status, note, updated_at) "
                "VALUES (1, ?, ?, ?, 'Remote', 'https://x', ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (f'ashby:acme:{title}', company, title, posted, jobs._now(), stage, fit, why,
                 concern, status, note, jobs._now()))
            conn.commit()
            return cur.lastrowid

    def _rows(self):
        with jobs.closing(jobs._conn()) as conn:
            return [dict(r) for r in conn.execute("SELECT * FROM job_leads ORDER BY id")]


class TestSearch(_Store):
    def test_only_what_he_says_changes(self):
        jobs.set_search(roles='Senior backend work at a startup', titles=['Backend Engineer'])
        s = jobs.set_search(where='Remote in Europe', titles=None, avoid='')
        self.assertEqual(s, {'roles': 'Senior backend work at a startup',
                             'titles': ['Backend Engineer'], 'where': 'Remote in Europe'})
        self.assertTrue(jobs.ready())

    def test_a_changed_search_rejudges_only_what_he_hasnt_seen(self):
        jobs.set_search(titles=['Backend Engineer'])
        unseen = self._lead('Backend Engineer', fit=4, stage='judged')
        seen = self._lead('Platform Engineer', fit=5, stage='judged', status='shown')
        jobs.set_search(avoid='No on-site roles')
        rows = {r['id']: r for r in self._rows()}
        self.assertIsNone(rows[unseen]['stage'])
        self.assertEqual(rows[seen]['fit'], 5)


class TestWatching(_Store):
    def test_a_company_with_a_board_is_watched(self):
        with patch.object(jb, 'find_board', return_value=('greenhouse', 'northwind', 14)):
            self.assertIn('watching (14 open roles', jobs.watch('Northwind'))
            self.assertIn('already watching', jobs.watch('northwind'))

    def test_a_company_without_one_says_so(self):
        with patch.object(jb, 'find_board', return_value=None):
            self.assertIn('no public', jobs.watch('Blue Door Studio'))

    def test_search_hits_become_boards_it_found(self):
        jobs.set_search(titles=['Backend Engineer'])
        with patch.object(jb, 'boards_in', return_value={('ashby', 'northwind'), ('lever', 'acme')}):
            added = jobs.discover(jobs.get_search())
        self.assertEqual(sorted(added), [('ashby', 'northwind'), ('lever', 'acme')])
        with jobs.closing(jobs._conn()) as conn:
            self.assertEqual({r['company'] for r in conn.execute("SELECT company FROM job_boards")},
                             {'Northwind', 'Acme'})

    def test_a_failed_search_waits_for_next_time(self):
        with patch.object(jb, 'boards_in', side_effect=Exception('rate limited')):
            self.assertEqual(jobs.discover({'titles': ['Backend Engineer']}), [])


class TestReading(_Store):
    def test_new_roles_are_kept_once_and_closed_ones_close(self):
        self._board()
        two = [{'id': '1', 'title': 'Backend Engineer', 'location': 'Remote', 'url': 'u1',
                'posted': '2026-11-30', 'text': ''},
               {'id': '2', 'title': 'Designer', 'location': 'Porto', 'url': 'u2',
                'posted': '2026-11-29', 'text': ''}]
        with patch.object(jb, 'postings', return_value=two):
            self.assertEqual(jobs.collect(), 2)
            self.assertEqual(jobs.collect(), 0)
        jobs.mark(2, 'saved', 'nice team')
        with patch.object(jb, 'postings', return_value=[]):
            jobs.collect()
        self.assertEqual([r['status'] for r in self._rows()], ['closed', 'saved'])

    def test_the_title_screen_keeps_what_could_fit(self):
        keep, drop = self._lead('Backend Engineer'), self._lead('Account Executive')
        with patch.object(jobs, '_ask', return_value={'keep': [f'R{keep}']}) as ask:
            self.assertEqual(jobs.screen_titles('Titles: Backend Engineer'), 1)
        self.assertIn(f'{drop} | Acme | Account Executive | Remote', ask.call_args.kwargs['postings'])
        self.assertEqual([r['stage'] for r in self._rows()], ['titles', 'dropped'])

    def test_an_unreadable_screen_leaves_them_for_next_time(self):
        self._lead('Backend Engineer')
        with patch.object(jobs, '_ask', side_effect=ValueError('not json')):
            jobs.screen_titles('x')
        self.assertIsNone(self._rows()[0]['stage'])

    def test_the_fit_judge_reads_the_posting_and_his_past_reasons(self):
        self._board()
        self._lead('Junior Engineer', fit=4, stage='judged', status='passed', note='too junior')
        lead = self._lead('Backend Engineer', stage='titles')
        board = [{'id': 'Backend Engineer', 'title': 'Backend Engineer', 'text': 'Go, Postgres.'}]
        with patch.object(jb, 'postings', return_value=board), \
             patch.object(jobs, '_ask', return_value={'fit': 5, 'why': 'Backend in Go.',
                                                      'concern': 'on call'}) as ask:
            self.assertEqual(jobs.judge_fit('Titles: Backend Engineer'), 1)
        fields = ask.call_args.kwargs
        self.assertIn('Junior Engineer — too junior', fields['passed'])
        self.assertIn('Go, Postgres.', fields['posting'])
        row = next(r for r in self._rows() if r['id'] == lead)
        self.assertEqual((row['stage'], row['fit'], row['concern']), ('judged', 5, 'on call'))


class TestWhatHeSees(_Store):
    def test_the_daily_message_has_the_best_first_and_marks_them_sent(self):
        self._lead('Okay role', fit=4, stage='judged')
        best = self._lead('Great role', fit=5, stage='judged', concern='Series A')
        self._lead('Weak role', fit=3, stage='judged')
        text = jobs.report()
        self.assertLess(text.index('Great role'), text.index('Okay role'))
        self.assertIn(f'R{best} · Acme: Great role (Remote)', text)
        self.assertIn('Catch: Series A.', text)
        self.assertNotIn('Weak role', text)
        self.assertIsNone(jobs.report())                      # each role is sent once

    def test_past_six_the_rest_wait(self):
        for i in range(8):
            self._lead(f'Role {i}', fit=5, stage='judged')
        self.assertIn('2 more as good', jobs.report())
        self.assertIsNotNone(jobs.report())

    def test_what_he_says_back_is_kept(self):
        lead = self._lead('Backend Engineer', fit=5, stage='judged', status='shown')
        self.assertIn('marked passed', jobs.mark(f'R{lead}', 'passed', 'on-site only'))
        self.assertEqual(self._rows()[0]['note'], 'on-site only')
        self.assertIn('Backend Engineer — on-site only', jobs.passed_reasons())
        self.assertIn('must be one of', jobs.mark(lead, 'maybe'))
        self.assertIn('No role R999', jobs.mark('R999', 'saved'))


class TestMonitor(_Store):
    def _monitor(self, hour):
        spawned = []
        m = engine.JobScoutMonitor(now_fn=lambda: datetime(2026, 12, 2, hour, 0),
                                   spawn=lambda fn, *a: spawned.append(a))
        return m, spawned

    def test_nothing_happens_before_he_says_what_he_wants(self):
        m, spawned = self._monitor(10)
        self.assertEqual(m.check({}), [])
        self.assertEqual(spawned, [])

    def test_it_scouts_every_few_hours_and_sends_once_a_day(self):
        jobs.set_search(titles=['Backend Engineer'])
        self._lead('Great role', fit=5, stage='judged')
        m, spawned = self._monitor(10)
        state = {}
        out = m.check(state)
        self.assertEqual(spawned, [(True,)])                 # first pass also searches
        self.assertIn('Great role', out[0].text)
        self.assertEqual(out[0].kind, 'report')
        self._lead('Another', fit=5, stage='judged')
        self.assertEqual(m.check(state), [])                 # one message a day
        self.assertEqual(len(spawned), 1)                    # and a pass every three hours

    def test_no_message_at_night(self):
        jobs.set_search(titles=['Backend Engineer'])
        self._lead('Great role', fit=5, stage='judged')
        m, _ = self._monitor(22)
        self.assertEqual(m.check({}), [])

    def test_one_pass_at_a_time(self):
        jobs.set_search(titles=['Backend Engineer'])
        with jobs._run_lock:
            self.assertEqual(jobs.run(), {'busy': True})


if __name__ == '__main__':
    unittest.main()
