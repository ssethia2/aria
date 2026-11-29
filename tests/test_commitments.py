"""Tests for the commitment store — capture, due logic, recurrence, migration.

Uses a throwaway SQLite file; no network.
Run: python3 -m unittest discover tests
"""
import os
import sqlite3
import tempfile
import unittest
from datetime import datetime, timedelta
from unittest.mock import patch

from skills import commitment_manager as cm


class TempDBMixin:
    def setUp(self):
        fd, self.db = tempfile.mkstemp(suffix=".db")
        os.close(fd)
        os.unlink(self.db)
        self._patch = patch.object(cm, 'DB_PATH', self.db)
        self._patch.start()

    def tearDown(self):
        self._patch.stop()
        if os.path.exists(self.db):
            os.unlink(self.db)


class TestStore(TempDBMixin, unittest.TestCase):
    def test_add_and_open_ordering_undated_last(self):
        cm.add("undated promise")
        cm.add("due soon", due_date="2026-06-11")
        cm.add("due later", due_date="2026-06-20")
        descs = [c['description'] for c in cm.get_open_commitments()]
        self.assertEqual(descs, ["due soon", "due later", "undated promise"])

    def test_due_includes_overdue_excludes_future(self):
        cm.add("overdue", due_date="2026-06-01")
        cm.add("today", due_date="2026-06-10")
        cm.add("future", due_date="2026-06-15")
        cm.add("undated")
        due = [c['description'] for c in cm.get_due_commitments(today="2026-06-10")]
        self.assertEqual(due, ["overdue", "today"])

    def test_upcoming_window(self):
        cm.add("tomorrow", due_date="2026-06-11")
        cm.add("next month", due_date="2026-07-20")
        up = [c['description'] for c in cm.get_upcoming_commitments(days=7, today="2026-06-10")]
        self.assertEqual(up, ["tomorrow"])

    def test_timed_due_now_gates_on_time(self):
        cm.add("call at 3", due_date="2026-06-10", due_time="15:00")
        cm.add("call at 5", due_date="2026-06-10", due_time="17:00")
        cm.add("dateless timed-less")
        now = datetime(2026, 6, 10, 15, 1)
        due = [c['description'] for c in cm.get_timed_due_now(now)]
        self.assertEqual(due, ["call at 3"])

    def test_complete_closes_normal(self):
        cid = cm.add("one-off", due_date="2026-06-10")
        msg = cm.complete(cid)
        self.assertIn("done", msg)
        self.assertEqual(cm.get_open_commitments(), [])

    def test_complete_yearly_rolls_to_next_year(self):
        cid = cm.add("Mom's birthday", kind='people_date',
                     due_date="2026-07-03", recurring='yearly')
        msg = cm.complete(cid)
        self.assertIn("2027-07-03", msg)
        open_ = cm.get_open_commitments()
        self.assertEqual(len(open_), 1)
        self.assertEqual(open_[0]['due_date'], "2027-07-03")

    def test_next_date_per_recurrence(self):
        self.assertEqual(cm._next_date("2026-06-12", "daily"), "2026-06-13")
        self.assertEqual(cm._next_date("2026-06-12", "weekly"), "2026-06-19")
        self.assertEqual(cm._next_date("2026-06-12", "monthly"), "2026-07-12")
        self.assertEqual(cm._next_date("2026-12-31", "monthly"), "2027-01-31")
        self.assertEqual(cm._next_date("2026-06-12", "yearly"), "2027-06-12")
        self.assertEqual(cm._next_date("2026-06-12", "every_3_days"), "2026-06-15")

    def test_normalize_recurrence(self):
        self.assertEqual(cm.normalize_recurrence("Weekly"), "weekly")
        self.assertEqual(cm.normalize_recurrence("every 3 days"), "every_3_days")
        self.assertIsNone(cm.normalize_recurrence("sometimes"))

    def test_advance_recurring_skips_missed_periods_in_one_jump(self):
        # Weekly reminder due 3 weeks ago + bot offline → roll to next future, once.
        cid = cm.add("weekly check-in", due_date="2026-05-22", recurring="weekly")
        cm.advance_recurring(cid, today="2026-06-12")
        due = cm.get_open_commitments()[0]['due_date']
        self.assertGreater(due, "2026-06-12")          # strictly future
        self.assertEqual(due, "2026-06-19")             # next weekly slot

    def test_pingable_includes_recurring_after_default_hour(self):
        cm.add("daily standup nudge", due_date="2026-06-12", recurring="daily")
        morning = cm.get_pingable_now(datetime(2026, 6, 12, 10, 0))
        self.assertEqual(len(morning), 1)
        self.assertTrue(morning[0]['is_recurring'])
        early = cm.get_pingable_now(datetime(2026, 6, 12, 6, 0))  # before 9am
        self.assertEqual(early, [])

    def test_recurring_complete_rolls_forward(self):
        cid = cm.add("water plants", due_date="2026-06-12", recurring="every_3_days")
        msg = cm.complete(cid)
        self.assertIn("2026-06-15", msg)
        self.assertEqual(cm.get_open_commitments()[0]['due_date'], "2026-06-15")

    def test_recurring_excluded_from_due_and_never_overdue(self):
        cm.add("HubSpot check-in", due_date="2026-06-01", recurring="weekly")  # stored date is past
        cm.add("one-off", due_date="2026-06-01")
        due = [c['description'] for c in cm.get_due_commitments(today="2026-06-13")]
        self.assertIn("one-off", due)
        self.assertNotIn("HubSpot check-in", due)             # recurring not in due/overdue
        rec = [c for c in cm.get_open_commitments() if c['recurring']][0]
        line = cm.format_line(rec, today="2026-06-13")
        self.assertNotIn("OVERDUE", line)
        self.assertIn("repeats weekly", line)
        self.assertIn("next 2026-06", line)                   # shows a future occurrence

    def test_has_open_reply_owed_dedupes_thread(self):
        cm.add("Reply to Kim: Launch plan", kind="reply_owed", who="Kim", due_date="2026-06-13")
        self.assertTrue(cm.has_open_reply_owed("Kim", "Re: Launch plan"))      # Re: variant
        self.assertTrue(cm.has_open_reply_owed("kim", "launch plan"))          # case-insensitive
        self.assertFalse(cm.has_open_reply_owed("Kim", "Different topic"))
        self.assertFalse(cm.has_open_reply_owed("Bob", "Launch plan"))           # different person

    def test_resolve_replied_completes_answered_threads(self):
        a = cm.add("Reply to Kim: Launch plan", kind="reply_owed", who="Kim", due_date="2026-06-13")
        cm.add("Reply to Bob: Lunch?", kind="reply_owed", who="Bob", due_date="2026-06-13")
        # checker says the user replied only to the Kim thread
        resolved = cm.resolve_replied(lambda subj, since: "Launch plan" in subj)
        self.assertEqual(resolved, ["Reply to Kim: Launch plan"])
        open_descs = [c['description'] for c in cm.get_open_commitments()]
        self.assertNotIn("Reply to Kim: Launch plan", open_descs)
        self.assertIn("Reply to Bob: Lunch?", open_descs)

    def test_drop_removes_from_open(self):
        cid = cm.add("never mind")
        self.assertTrue(cm.drop(cid))
        self.assertEqual(cm.get_open_commitments(), [])

    def test_format_line_marks_overdue(self):
        cid = cm.add("renew passport", due_date="2026-06-01")
        c = cm.get_open_commitments()[0]
        line = cm.format_line(c, today="2026-06-10")
        self.assertIn("OVERDUE", line)
        self.assertIn(f"#{cid}", line)


class TestLegacyMigration(TempDBMixin, unittest.TestCase):
    def _make_legacy(self):
        conn = sqlite3.connect(self.db)
        conn.execute('''CREATE TABLE reminders (
            id INTEGER PRIMARY KEY AUTOINCREMENT, task TEXT NOT NULL,
            target_date TEXT NOT NULL, created_at TEXT NOT NULL,
            completed BOOLEAN NOT NULL DEFAULT 0)''')
        conn.execute("INSERT INTO reminders (task, target_date, created_at, completed) "
                     "VALUES ('old open', '2026-06-12', '2026-06-01 10:00:00', 0)")
        conn.execute("INSERT INTO reminders (task, target_date, created_at, completed) "
                     "VALUES ('old done', '2026-06-01', '2026-06-01 10:00:00', 1)")
        conn.commit()
        conn.close()

    def test_open_reminders_migrate_once(self):
        self._make_legacy()
        open_ = cm.get_open_commitments()   # triggers init + migration
        self.assertEqual(len(open_), 1)
        self.assertEqual(open_[0]['description'], 'old open')
        self.assertEqual(open_[0]['source'], 'migrated')
        cm.init_db()                         # idempotent — no duplicates
        self.assertEqual(len(cm.get_open_commitments()), 1)


class TestV2EventsAndTools(TempDBMixin, unittest.TestCase):
    """Commitment-keeper v2: event audit trail, reschedule/snooze/reopen, slip counts."""

    def test_lifecycle_events_logged(self):
        cid = cm.add("call mom", due_date="2026-08-01")
        cm.complete(cid)
        events = [e["event"] for e in cm.events_for(cid)]
        self.assertEqual(events, ["created", "completed"])

    def test_reschedule_moves_date_logs_and_clears_snooze(self):
        cid = cm.add("dentist", due_date="2026-08-01")
        cm.snooze(cid, "2026-08-15")
        desc = cm.reschedule(cid, "2026-08-20", "14:00")
        self.assertEqual(desc, "dentist")
        row = cm.get_open_commitments()[0]
        self.assertEqual((row["due_date"], row["due_time"]), ("2026-08-20", "14:00"))
        self.assertIsNone(row["snoozed_until"])          # snooze cleared by reschedule
        events = [e["event"] for e in cm.events_for(cid)]
        self.assertEqual(events, ["created", "snoozed", "rescheduled"])
        self.assertIn("2026-08-01 -> 2026-08-20 14:00", cm.events_for(cid)[-1]["detail"])

    def test_slip_counts_count_reschedules(self):
        cid = cm.add("gym", due_date="2026-08-01")
        for d in ("2026-08-02", "2026-08-03", "2026-08-04"):
            cm.reschedule(cid, d)
        self.assertEqual(cm.slip_counts([cid])[cid], 3)

    def test_reopen_restores_done_item_with_history(self):
        cid = cm.add("write note for Ashley")
        cm.complete(cid)
        self.assertEqual(cm.get_open_commitments(), [])
        desc = cm.reopen(cid)
        self.assertEqual(desc, "write note for Ashley")
        self.assertEqual(cm.get_open_commitments()[0]["id"], cid)   # same id, not a copy
        self.assertEqual([e["event"] for e in cm.events_for(cid)],
                         ["created", "completed", "reopened"])

    def test_a_let_go_item_he_brings_back_is_firm(self):
        # Live: reopened as soft, it was let go again within the hour.
        cid = cm.add("Reply to Northwind: availability request", kind="reply_owed",
                     source="email")
        cm.drop(cid)
        cm.reopen(cid)
        self.assertFalse(cm.is_soft(cm.get_open_commitments()[0]))

    def test_reopen_refuses_open_or_missing(self):
        cid = cm.add("still open")
        self.assertIsNone(cm.reopen(cid))      # open → nothing to reopen
        self.assertIsNone(cm.reopen(99999))    # missing

    def test_serial_reschedules_surface_in_patterns(self):
        from datetime import date as _date
        cid = cm.add("renew passport", due_date="2026-08-01")
        for d in ("2026-08-05", "2026-08-10", "2026-08-15"):
            cm.reschedule(cid, d)
        p = cm.commitment_patterns(today=_date(2026, 7, 13))
        self.assertEqual(p["serial_reschedules"].get(cid), 3)
        self.assertTrue(any("rescheduled 3 times" in f for f in p["findings"]))

    def test_tool_wrappers_roundtrip(self):
        cid = cm.add("book flights", due_date="2026-08-01")
        out = cm.reschedule_commitment.invoke({"commitment_id": cid,
                                               "new_due_date_iso": "2026-08-09"})
        self.assertIn("Rescheduled 'book flights' to 2026-08-09", out)
        out = cm.snooze_commitment.invoke({"commitment_id": cid,
                                           "until_date_iso": "2026-08-05"})
        self.assertIn("Snoozed", out)
        cm.complete(cid)
        out = cm.reopen_commitment.invoke({"commitment_id": cid})
        self.assertIn("Reopened", out)

    def test_bad_dates_rejected(self):
        self.assertIn("Error", cm.reschedule_commitment.invoke(
            {"commitment_id": 1, "new_due_date_iso": "next friday"}))
        self.assertIn("Error", cm.snooze_commitment.invoke(
            {"commitment_id": 1, "until_date_iso": "08/05"}))


class TestReopenFindsClosedItems(TempDBMixin, unittest.TestCase):
    """Closed items never appear in list_commitments, so reopen must be able to find them
    (evals: the agent guessed an OPEN item's id, or asked the user for an id)."""

    def setUp(self):
        super().setUp()
        self.card = cm.add("Write birthday card for Mom", due_date="2026-10-17")
        self.flights = cm.add("Book flights to Denver", due_date="2026-10-20")
        cm.complete(self.card)

    def test_reopen_by_description_query(self):
        out = cm.reopen_commitment.invoke({"description_query": "the birthday card for Mom"})
        self.assertIn(f"Reopened #{self.card}", out)
        self.assertEqual({c["id"] for c in cm.get_open_commitments()},
                         {self.card, self.flights})

    def test_wrong_id_lists_recently_closed_instead_of_dead_end(self):
        out = cm.reopen_commitment.invoke({"commitment_id": self.flights})   # open item
        self.assertIn(f"#{self.flights} isn't a completed/dropped", out)
        self.assertIn(f"#{self.card} Write birthday card for Mom (done)", out)
        self.assertEqual(len(cm.get_open_commitments()), 1)                  # nothing changed

    def test_wrong_id_plus_query_self_corrects(self):
        out = cm.reopen_commitment.invoke({"commitment_id": self.flights,
                                           "description_query": "birthday card"})
        self.assertIn(f"Reopened #{self.card}", out)

    def test_ambiguous_query_asks_which(self):
        gift = cm.add("Buy birthday gift for Rohan")
        cm.drop(gift)
        out = cm.reopen_commitment.invoke({"description_query": "birthday"})
        self.assertIn("which one", out)
        self.assertEqual(len(cm.get_open_commitments()), 1)                  # nothing reopened

    def test_no_match_lists_closed(self):
        out = cm.reopen_commitment.invoke({"description_query": "dentist"})
        self.assertIn("No closed item matched", out)
        self.assertIn("Write birthday card for Mom", out)

    def test_recently_closed_newest_first_and_includes_dropped(self):
        later = cm.add("Renew passport")
        cm.drop(later)
        ids = [c["id"] for c in cm.recently_closed()]
        self.assertEqual(ids[0], later)
        self.assertIn(self.card, ids)
        self.assertNotIn(self.flights, ids)


if __name__ == '__main__':
    unittest.main()
