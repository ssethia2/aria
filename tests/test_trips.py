"""Changes to a trip, told as they arrive (trips.py). Offline."""
import json
import unittest
from datetime import datetime
from unittest.mock import patch
from zoneinfo import ZoneInfo

import trips
from email_filter import is_bulk
from tests import test_senders as ts

QUIET = (23, 8)


def at(day, hour, minute=0):
    """A time on the user's clock, which is the host's."""
    return datetime(2026, 11, day, hour, minute).astimezone()


def trip(what="time", departs=None, whose="user", now="new"):
    return {"what": what, "whose": whose, "now": now, "departs": departs}


class TestRead(unittest.TestCase):
    def test_the_time_is_read_in_the_zone_it_leaves_from(self):
        t = trips.read({"what": "time", "whose": "user", "now": "00:45",
                        "departs": "2026-11-17T00:45", "zone": "Africa/Johannesburg"})
        self.assertEqual(t["departs"], datetime(2026, 11, 16, 17, 45, tzinfo=ZoneInfo("America/New_York")))

    def test_no_trip_or_a_broken_one(self):
        for claim in (None, {}, "delayed", {"what": "check-in"}, []):
            self.assertIsNone(trips.read(claim))
        for departs, zone in ((None, None), ("soon", "Europe/Lisbon"), ("2026-11-17T00:45", "Lisbon Airport")):
            self.assertIsNone(trips.read({"what": "time", "departs": departs, "zone": zone})["departs"])


class TestMisread(unittest.TestCase):
    def test_the_new_time_must_be_in_the_email_and_not_crossed_out(self):
        for text, hour, minute, wrong in (
                ("Your new departure time is 00h45. Was 00:30", 0, 45, False),
                ("will now depart at 08:40 AM", 8, 40, False), ("now leaves at 8:40 pm", 20, 40, False),
                ("now leaves at 6 PM", 18, 0, False), ("JAI to DEL 1715-1815", 17, 15, False),
                ("11:55\n[crossed out: 10:00]\nJFK", 11, 55, False),
                ("11:55\n[crossed out: 10:00]\nJFK", 10, 0, True),
                ("will now depart at 08:40 AM", 20, 40, True), ("Your flight is delayed", 9, 0, True)):
            self.assertEqual(trips.misread(trip(departs=at(17, hour, minute)), text), wrong, text)

    def test_only_a_new_time_is_checked(self):
        self.assertFalse(trips.misread(trip("gate", at(17, 9)), "Now gate 4"))
        self.assertFalse(trips.misread(trip("cancelled"), "Cancelled"))


class TestWakes(unittest.TestCase):
    def wakes(self, t, now):
        return trips.wakes(t, now, QUIET)

    def test_only_when_morning_would_be_too_late(self):
        self.assertTrue(self.wakes(trip(departs=at(17, 11)), at(17, 3)))
        self.assertTrue(self.wakes(trip("cancelled", at(17, 11)), at(16, 23, 30)))
        self.assertFalse(self.wakes(trip(departs=at(17, 18)), at(17, 3)))
        self.assertFalse(self.wakes(trip("cancelled", at(20, 6)), at(17, 3)))

    def test_a_gate_only_shortly_before(self):
        self.assertTrue(self.wakes(trip("gate", at(17, 5)), at(17, 3)))
        self.assertFalse(self.wakes(trip("gate", at(17, 9)), at(17, 3)))

    def test_never_for_someone_elses_trip_a_hotel_or_one_that_left(self):
        self.assertFalse(self.wakes(trip(departs=at(17, 5), whose="Kim"), at(17, 3)))
        self.assertFalse(self.wakes(trip("booking", at(17, 5)), at(17, 3)))
        self.assertFalse(self.wakes(trip(departs=at(17, 2)), at(17, 3)))

    def test_a_change_with_no_time_is_told(self):
        self.assertTrue(self.wakes(trip("cancelled"), at(17, 3)))
        self.assertFalse(self.wakes(trip("gate"), at(17, 3)))


class TestIsNews(unittest.TestCase):
    AIR = "Northwind Air <info@northwind.example>"

    def test_one_telling_per_change(self):
        state, now = {}, datetime(2026, 11, 16, 12)
        first = trip(departs=at(17, 9), now="09:00")
        self.assertTrue(trips.is_news(state, self.AIR, first, now))
        self.assertFalse(trips.is_news(state, self.AIR, dict(first, now="9 AM", whose="Kim"), now))   # their copy
        self.assertTrue(trips.is_news(state, self.AIR, trip(departs=at(17, 10)), now))                # later still
        self.assertTrue(trips.is_news(state, self.AIR, trip("gate", at(17, 10), now="gate 4"), now))
        self.assertTrue(trips.is_news(state, self.AIR, trip("gate", at(17, 10), now="Gate 7"), now))

    def test_it_is_forgotten_after_a_few_days(self):
        state = {}
        trips.is_news(state, self.AIR, trip(departs=at(17, 9)), datetime(2026, 11, 16))
        trips.is_news(state, self.AIR, trip(departs=at(27, 9)), datetime(2026, 11, 26))
        self.assertEqual(len(state["trips_told"]), 1)


class TestBulkFilter(unittest.TestCase):
    def test_a_changed_flight_passes_whatever_header_it_carries(self):
        def bulk(subject, snippet=""):
            return is_bulk({"subject": subject, "snippet": snippet, "list_unsubscribe": "<https://u.example>"})
        self.assertFalse(bulk("Your flight NW 202 is delayed"))
        self.assertFalse(bulk("Flight Change Notification"))
        self.assertFalse(bulk("Important travel information", "Your flight NW 202 has been rescheduled to 9:15"))
        self.assertTrue(bulk("Up to 30% off winter trips"))
        self.assertTrue(bulk("Update on your upcoming flight", "Upgrade your cabin"))


class TestScreening(unittest.TestCase):
    """From the airline's email to the text."""
    setUp, run_with = ts.TestScreening.setUp, ts.TestScreening.run_with
    MAIL = [("m1", "Northwind Air <info@acme.example>", "Your flight is delayed", "NW 202 now leaves at 00:45.", ts.PASS)]
    HISTORY = ["from:acme.example before:"]

    def flag(self, **trip_fields):
        return {"email-screen": [{"id": "m1", "needs_reply": False,
                                  "reason": "Your flight NW 202 to Porto now leaves at 12:45 AM, not 12:30. https://x.example/a",
                                  "trip": {"what": "time", "whose": "user", "now": "00:45",
                                           "departs": "2026-11-17T00:45", "zone": "Europe/Lisbon", **trip_fields}}]}

    def test_a_delay_is_texted_though_the_user_never_wrote_to_the_airline(self):
        out, state = self.run_with(self.MAIL, self.flag(), known=self.HISTORY)
        self.assertEqual(out, ["🧳 Your flight NW 202 to Porto now leaves at 12:45 AM, not 12:30. "
                               "(Northwind Air: “Your flight is delayed”)"])
        again, _ = self.run_with([("m1b",) + self.MAIL[0][1:]], json.loads(
            json.dumps(self.flag()).replace('"m1"', '"m1b"')), known=self.HISTORY, state=state)
        self.assertEqual(again, [])                    # the copy for the other passenger

    def test_an_airline_new_to_the_user_comes_with_a_caution(self):
        out, _ = self.run_with(self.MAIL, self.flag())
        self.assertIn("Check this in their app", out[0])
        self.assertIn("nothing had come from acme.example before this week", out[0])

    def test_an_unproven_sender_never_wakes_the_user(self):
        for auth, urgent in ((ts.PASS, True), (ts.PASS.replace("dmarc=pass", "dmarc=fail"), False)):
            with patch("trips.wakes", return_value=True):
                self.run_with([self.MAIL[0][:4] + (auth,)], self.flag(), known=self.HISTORY)
            self.assertEqual([n.urgent for n in self.sent], [urgent])

    def test_a_time_the_email_does_not_give_is_not_passed_on(self):
        out, _ = self.run_with(self.MAIL, self.flag(departs="2026-11-17T09:15"), known=self.HISTORY)
        self.assertIn("Open it to check", out[0])
        self.assertNotIn("12:45", out[0])

    def test_no_trip_no_text(self):
        flag = self.flag()
        flag["email-screen"][0]["trip"] = None
        out, state = self.run_with(self.MAIL, flag, known=self.HISTORY)
        self.assertEqual((out, len(state["pending_digest"])), ([], 1))


if __name__ == "__main__":
    unittest.main()
