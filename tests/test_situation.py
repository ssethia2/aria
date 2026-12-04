"""Tests for situation.py: the mail and calendar around open commitments. No network."""
import unittest
from unittest.mock import MagicMock, patch

import situation


def item(cid, description, who=None):
    return {"id": cid, "description": description, "who": who, "recurring": None,
            "created_at": "2026-11-03 10:00:00"}


class TestSearchTerms(unittest.TestCase):
    def test_person_first_then_words_only_this_item_has(self):
        items = [item(1, "Schedule Acme interview", who="Kim"),
                 item(2, "Prepare for Northwind interview")]
        self.assertEqual(situation.search_terms(items[0], items), ["kim", "acme"])
        self.assertNotIn("interview", situation.search_terms(items[1], items))


class TestRender(unittest.TestCase):
    def test_marks_his_own_mail_and_lists_the_calendar(self):
        sit = {"calendar": ["Thu Nov 12, 2:00 PM — Acme interview"],
               "mail": {1: [{"id": "a", "direction": "sent", "who": "Kim <kim@acme.example>",
                             "subject": "Re: Interview slots", "snippet": "Thursday 2pm works",
                             "ts": 1794000000}]}}
        text = situation.render([item(1, "Schedule Acme interview")], sit)
        self.assertIn("THE USER SENT to Kim", text)
        self.assertIn("Re: Interview slots", text)
        self.assertIn("Thu Nov 12, 2:00 PM — Acme interview", text)

    def test_nothing_found_renders_empty(self):
        self.assertEqual(situation.render([item(1, "x y z")], {"calendar": [], "mail": {}}), "")


class TestAround(unittest.TestCase):
    def setUp(self):
        situation._cache.clear()

    def test_failures_degrade_to_nothing(self):
        with patch("skills.google_calendar.fetch_events", side_effect=RuntimeError("down")), \
             patch("skills.email_manager.get_gmail_service", side_effect=RuntimeError("down")):
            self.assertEqual(situation.around([item(1, "Schedule Acme interview")]),
                             {"calendar": [], "mail": {}})

    def test_best_matches_kept_oldest_first(self):
        service = MagicMock()
        msgs = service.users.return_value.messages.return_value
        payloads = {
            "new": {"labelIds": ["SENT"], "internalDate": "2000000", "snippet": "Thursday works",
                    "payload": {"headers": [{"name": "To", "value": "kim@acme.example"},
                                            {"name": "Subject", "value": "Re: Acme interview"}]}},
            "old": {"labelIds": ["INBOX"], "internalDate": "1000000", "snippet": "pick a slot",
                    "payload": {"headers": [{"name": "From", "value": "Kim <kim@acme.example>"},
                                            {"name": "Subject", "value": "Acme interview"}]}}}

        listing = {"messages": [{"id": "new"}, {"id": "old"}]}

        def new_batch(callback):
            batch, queued = MagicMock(), []
            batch.add.side_effect = lambda req, request_id: queued.append(request_id)
            batch.execute.side_effect = lambda: [
                callback(k, payloads.get(k, listing), None) for k in queued]
            return batch
        service.new_batch_http_request.side_effect = new_batch
        mail = situation._mail_for(service, {7: ["acme"]})[7]
        self.assertEqual([m["id"] for m in mail], ["old", "new"])
        self.assertEqual(mail[1]["direction"], "sent")
        self.assertIn("newer_than:21d {acme}", msgs.list.call_args.kwargs["q"])

    def test_the_persons_own_mail_is_not_crowded_out_by_topic_matches(self):
        """Ten newsletters matching "minutes" used to fill the only search, so the
        recruiter's two replies never reached the judge."""
        service = MagicMock()
        msgs = service.users.return_value.messages.return_value
        payloads = {f"n{i}": {"labelIds": ["INBOX"], "internalDate": str(9_000_000 + i),
                              "snippet": "quotes in minutes",
                              "payload": {"headers": [{"name": "From", "value": "News <n@news.example>"},
                                                      {"name": "Subject", "value": "Save in minutes"}]}}
                    for i in range(10)}
        payloads["sam"] = {"labelIds": ["INBOX"], "internalDate": "5000000",
                           "snippet": "You're through to the onsite",
                           "payload": {"headers": [{"name": "From", "value": "Sam Rivera <sam@acme.example>"},
                                                   {"name": "Subject", "value": "Acme next steps"}]}}
        lists = {"7": {"messages": [{"id": f"n{i}"} for i in range(10)]},
                 "7:who": {"messages": [{"id": "sam"}]}}

        def new_batch(callback):
            batch, queued = MagicMock(), []
            batch.add.side_effect = lambda req, request_id: queued.append(request_id)
            batch.execute.side_effect = lambda: [
                callback(k, lists.get(k) or payloads[k], None) for k in queued]
            return batch
        service.new_batch_http_request.side_effect = new_batch
        mail = situation._mail_for(service, {7: ["rivera", "minutes"]}, {7: ["rivera", "sam"]})[7]
        self.assertIn("sam", [m["id"] for m in mail])
        queries = [c.kwargs["q"] for c in msgs.list.call_args_list]
        self.assertTrue(any("from:rivera to:rivera from:sam to:sam" in q for q in queries))

    def test_wording_of_a_wait_is_not_searched_on(self):
        c = item(1, "Waiting on Sam Rivera: answer on whether it can be moved 15 minutes earlier",
                 who="Sam Rivera")
        terms = situation.search_terms(c, [c])
        self.assertFalse({"answer", "whether", "minutes", "earlier", "waiting"} & set(terms))


class TestMailContext(unittest.TestCase):
    def test_each_email_gets_its_thread_memory_and_person_notes(self):
        service = MagicMock()
        service.users.return_value.threads.return_value.get.return_value.execute.return_value = {
            "messages": [{"id": "a", "labelIds": ["SENT"], "snippet": "Thursday 2pm works"},
                         {"id": "m1", "labelIds": ["INBOX"], "snippet": "Invite sent"}]}
        emails = [{"id": "m1", "sender": "Kim Lee <kim@acme.example>",
                   "subject": "Acme interview", "thread_id": "t1"}]
        with patch("memory.recall", return_value="- He is interviewing with Acme") as recall, \
             patch("people._load", return_value=[{"name": "Kim Lee", "relation": "recruiter"}]):
            situation.enrich_mail(emails, service)
        e = emails[0]
        self.assertTrue(e["he_replied_in_thread"])
        self.assertEqual(e["earlier_in_thread"][0]["snippet"], "Thursday 2pm works")
        self.assertIn("interviewing with Acme", e["you_remember"])
        self.assertIn("recruiter", e["sender_notes"])
        self.assertNotIn("thread_id", e)
        self.assertIn("Kim Lee Acme interview", recall.call_args[0][0])

    def test_nothing_known_adds_nothing(self):
        emails = [{"id": "m1", "sender": "x@y.example", "subject": "hello"}]
        with patch("memory.recall", return_value=""), patch("people._load", return_value=[]):
            situation.enrich_mail(emails)
        self.assertEqual(emails, [{"id": "m1", "sender": "x@y.example", "subject": "hello",
                                   "he_replied_in_thread": False}])


class TestKnow(unittest.TestCase):
    def _know(self, about="Acme interview", mail=None, fail_mail=False):
        mail_patch = (patch.object(situation, "_mail_about", side_effect=RuntimeError("down"))
                      if fail_mail else patch.object(situation, "_mail_about", return_value=mail or []))
        with patch("memory.recall", return_value="- He applied to Acme (noted 2026-10-20)"), \
             patch("email_backend.using_app_password", return_value=False), \
             patch("skills.email_manager.get_gmail_service", return_value=MagicMock()), \
             mail_patch, \
             patch("skills.google_calendar.fetch_events", return_value=[
                 "Thu Nov 12, 2:00 PM — Acme interview", "Fri Nov 13, 9:00 AM — Dentist"]), \
             patch("skills.commitment_manager.get_open_commitments", return_value=[
                 {"id": 4, "description": "Send Acme references", "who": None, "kind": "promise",
                  "due_date": None, "due_time": None, "recurring": None},
                 {"id": 5, "description": "Renew passport", "who": None, "kind": "promise",
                  "due_date": None, "due_time": None, "recurring": None}]), \
             patch("skills.commitment_manager.recently_closed", return_value=[
                 {"id": 2, "description": "Finish Acme assessment", "status": "done",
                  "closed_at": "2026-11-01 10:00:00"}]), \
             patch("people._load", return_value=[{"name": "Kim Lee", "relation": "Acme recruiter"}]):
            return situation.know(about)

    def test_one_call_returns_every_source_filtered_to_the_subject(self):
        out = self._know(mail=[{"id": "a", "direction": "sent", "who": "kim@acme.example",
                                "subject": "Re: Acme interview", "snippet": "Thursday works",
                                "ts": 1794000000}])
        for expected in ("He applied to Acme", "THE USER SENT to kim@acme.example",
                         "Thu Nov 12, 2:00 PM — Acme interview", "Send Acme references",
                         "done 2026-11-01: Finish Acme assessment"):
            self.assertIn(expected, out)
        self.assertNotIn("Dentist", out)
        self.assertNotIn("Renew passport", out)

    def test_an_empty_or_broken_source_says_so_and_the_rest_still_answer(self):
        out = self._know(fail_mail=True)
        self.assertIn("couldn't be read just now", out)
        self.assertIn("Your notes on people: nothing found.", out)
        self.assertIn("Acme interview", out)

    def test_needs_something_to_look_up(self):
        self.assertIn("Give me a name", situation.know("the"))

    def test_owner_has_the_tool_and_guests_do_not(self):
        import agent_core
        self.assertIn("look_up", {t.name for t in agent_core.build_tools(guest=False)})
        self.assertNotIn("look_up", {t.name for t in agent_core.build_tools(guest=True)})


if __name__ == "__main__":
    unittest.main()
