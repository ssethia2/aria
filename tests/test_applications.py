"""His job applications (applications.py): what he says, what his mail shows, what he sees.

No network; the judges are fakes and every store is a throwaway. All companies are invented.
"""
import os
import tempfile
import unittest
from datetime import datetime, timedelta
from unittest.mock import patch

import applications as apps
import jobs
import matters
import tables
from skills import commitment_manager as cm

NOW = datetime(2026, 12, 2, 10, 0)
MAIL = [{"id": "e1", "direction": "received", "from": "Acme <no-reply@acme.example>",
         "subject": "Thanks for applying", "text": "We received your application."}]


class _Store(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self._p = patch.object(cm, "DB_PATH", os.path.join(self.dir, "c.db"))
        self._p.start()
        cm.init_db()
        self._d = patch("decisions.note")
        self._d.start()
        self._me = patch("moments.my_name", return_value="Jo Park")
        self._me.start()
        self._gf = patch("skills.google_files.connected", return_value=False)
        self._gf.start()                       # Sheets not connected: tables are kept here

    def tearDown(self):
        self._gf.stop()
        self._me.stop()
        self._d.stop()
        self._p.stop()

    def _apps(self):
        """The record as the code reads it, with each row's matter and scouted role."""
        links = apps._links()
        out = []
        for a in apps._apps(apps._table()):
            link = links.get(a["id"], {})
            out.append(a | {"matter_id": link.get("matter_id"), "lead_id": link.get("lead_id")})
        return out

    def _sheet(self):
        return tables.table(apps.TABLE).rows()


class TestWhatHeSays(_Store):
    def test_he_applied_then_it_moves_on(self):
        self.assertIn("Tracking A1 Northwind — Staff Engineer: applied",
                      apps.track("Northwind", "Staff Engineer", now=NOW))
        self.assertIn("interviewing (was applied)",
                      apps.track("Northwind Inc.", "", "interviewing", now=NOW))
        self.assertEqual(len(self._apps()), 1)          # "Northwind Inc." is the same one

    def test_his_word_can_move_it_back_and_reopen_it(self):
        apps.track("Acme", "Backend Engineer", "rejected", now=NOW)
        self.assertEqual(self._sheet()[0]["Stage"], "Rejected")
        self.assertIn("interviewing (was rejected)",
                      apps.track("Acme", "Backend Engineer", "interviewing", now=NOW))
        self.assertEqual(self._sheet()[0]["Stage"], "Interviewing")

    def test_a_different_role_at_the_same_company_is_its_own(self):
        apps.track("Acme", "Backend Engineer", now=NOW)
        apps.track("Acme", "Data Analyst", now=NOW)
        self.assertEqual(len(self._apps()), 2)

    def test_notes_are_kept_and_phases_checked(self):
        apps.track("Acme", note="referred by Kim", now=NOW)
        self.assertIn("still applied, noted", apps.track("Acme", note="range 180k", now=NOW))
        self.assertEqual(self._sheet()[0]["Notes"], "referred by Kim; range 180k")
        self.assertIn("phase must be one of", apps.track("Acme", phase="maybe"))
        self.assertEqual(apps.phase_of("Final Round"), "final")
        self.assertEqual(apps.phase_of("onsite"), "final")

    def test_a_scouted_role_he_applied_to_is_tracked(self):
        with jobs.closing(jobs._conn()) as conn:
            cur = conn.execute(
                "INSERT INTO job_leads (board_id, job_key, company, title, url, first_seen, "
                "status) VALUES (1, 'ashby:acme:1', 'Acme', 'Platform Engineer', "
                "'https://jobs.example/1', ?, 'shown')", (jobs._now(),))
            conn.commit()
        out = jobs.mark(f"R{cur.lastrowid}", "applied")
        self.assertIn("Tracking A1 Acme — Platform Engineer: applied", out)
        self.assertEqual(self._apps()[0]["lead_id"], cur.lastrowid)
        self.assertEqual(self._sheet()[0]["Posting"], "https://jobs.example/1")


class TestWhatHisMailShows(_Store):
    def test_mail_moves_it_forward_never_back(self):
        apps.track("Acme", "Backend Engineer", "interviewing", now=NOW)
        self.assertIsNone(apps.from_mail(None, "Acme", "", "applied", now=NOW))
        self.assertIn("interviewing → final", apps.from_mail(None, "Acme", "", "final", now=NOW))
        self.assertIn("final → rejected", apps.from_mail(None, "Acme", "", "rejected", now=NOW))
        self.assertIsNone(apps.from_mail(None, "Acme", "", "rejected", now=NOW))  # no news

    def test_mail_about_one_it_never_saw_starts_it_and_links_the_matter(self):
        self.assertIn("(new)", apps.from_mail(7, "Blue Door", "Designer", "screening", now=NOW))
        self.assertIsNone(apps.from_mail(7, "Blue Door Inc", "", "screening", now=NOW))
        self.assertEqual(self._apps()[0]["matter_id"], 7)

    def test_the_matters_fold_files_it(self):
        matters.apply([{"matter": "new", "email_ids": ["e1"], "title": "Acme application",
                        "stage": "applied", "move": "theirs", "phase": "applied",
                        "company": "Acme", "role": "Backend Engineer"}],
                      MAIL, set(), NOW)
        rows = self._apps()
        self.assertEqual((rows[0]["company"], rows[0]["phase"]), ("Acme", "applied"))
        self.assertEqual(rows[0]["matter_id"], matters.open_matters()[0]["id"])

    def test_a_no_on_one_never_tracked_is_still_recorded(self):
        matters.apply([{"matter": "new", "email_ids": ["e1"], "title": "Acme application",
                        "closed": True, "why": "rejected", "phase": "rejected",
                        "company": "Acme", "role": None}], MAIL, set(), NOW)
        self.assertEqual(matters.open_matters(), [])
        self.assertEqual(self._apps()[0]["phase"], "rejected")

    def test_someone_elses_job_hunt_is_not_his(self):
        matters.apply([{"matter": "new", "email_ids": ["e1"], "title": "Kim's Acme application",
                        "owner": "Kim Lee", "phase": "interviewing", "company": "Acme"}],
                      MAIL, set(), NOW)
        self.assertEqual(self._apps(), [])

    def test_whats_under_way_is_adopted_once_and_dated_from_its_mail(self):
        mid = matters.create({"title": "Northwind interview process", "stage": "onsite next"},
                             now=NOW - timedelta(days=12))
        matters.create({"title": "Porto trip"}, now=NOW)
        verdict = f'[{{"matter": {mid}, "company": "Northwind", "role": null, "phase": "final"}}]'
        with patch("engine.ask", return_value=verdict) as ask:
            self.assertEqual(apps.adopt_once(now=NOW), 1)
            self.assertEqual(apps.adopt_once(now=NOW), 0)
        ask.assert_called_once()
        self.assertEqual((self._apps()[0]["phase"], self._apps()[0]["matter_id"]), ("final", mid))
        self.assertEqual(self._sheet()[0]["Applied"], "2026-11-20")


class TestWhatHeSees(_Store):
    def test_by_phase_furthest_first_with_the_next_step_and_silence(self):
        mid = matters.create({"title": "Acme process", "next_step": "Acme proposes onsite dates",
                              "move": "theirs"}, now=NOW)
        apps.from_mail(mid, "Acme", "Backend Engineer", "interviewing", now=NOW)
        apps.track("Northwind", "Staff Engineer", now=NOW - timedelta(days=30))
        apps.track("Blue Door", phase="rejected", now=NOW)
        text = apps.render("open", now=NOW)
        self.assertTrue(text.startswith("2 in progress (1 applied, 1 interviewing), 1 ended."))
        self.assertLess(text.index("Interviewing:"), text.index("Applied:"))
        self.assertIn("next: Acme proposes onsite dates — their move, not the user's", text)
        self.assertIn("no word in 30 days", text)
        self.assertNotIn("Blue Door", text)
        self.assertIn("Blue Door: rejected", apps.render("ended", now=NOW))

    def test_days_are_said_plainly(self):
        self.assertEqual(apps._day("2026-12-02T08:00:00", NOW), "today")
        self.assertEqual(apps._day("2026-12-01 23:00:00", NOW), "yesterday")
        self.assertEqual(apps._day("2026-12-03", NOW), "tomorrow")
        self.assertEqual(apps._day("2026-11-30T09:00:00", NOW), "Mon Nov 30")

    def test_one_application_has_its_history(self):
        apps.track("Acme", "Backend Engineer", now=NOW)
        apps.from_mail(None, "Acme", "", "screening", now=NOW)
        text = apps.render("A1")
        self.assertIn("A1 Acme — Backend Engineer: screening", text)
        self.assertIn("applied (from the user)", text)
        self.assertIn("screening (from their email)", text)
        self.assertIn("No application A9", apps.render("A9"))

    def test_nothing_yet_says_how_they_get_added(self):
        self.assertIn("No applications on record yet", apps.render())


if __name__ == "__main__":
    unittest.main()
