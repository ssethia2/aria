"""Tests for fetch-based calendar edit/delete (no stored IDs).

Run: python3 -m unittest discover tests
"""
import os
import tempfile
import unittest
from datetime import date, datetime, timedelta, timezone
from unittest.mock import MagicMock, patch

from skills import google_calendar as gc


def _service_with(events_by_cal):
    """events_by_cal: {calendar_id: [event dicts]}."""
    service = MagicMock()
    def list_call(calendarId, **kw):
        m = MagicMock()
        m.execute.return_value = {'items': events_by_cal.get(calendarId, [])}
        return m
    service.events.return_value.list.side_effect = list_call
    return service


def _ev(eid, summary, start_dt):
    return {'id': eid, 'summary': summary, 'start': {'dateTime': start_dt}}


class TempConfig(unittest.TestCase):
    def setUp(self):
        fd, self.cfg = tempfile.mkstemp(suffix='.json'); os.close(fd); os.unlink(self.cfg)
        self._p = patch.object(gc, 'CONFIG_PATH', self.cfg); self._p.start()
        self._today = patch.object(gc, '_today', return_value=date(2026, 6, 1))  # fixtures are June
        self._today.start()
        gc._save_config({'shared_calendar_id': 'gf123'})

    def tearDown(self):
        self._today.stop()
        self._p.stop()
        if os.path.exists(self.cfg):
            os.unlink(self.cfg)


class TestDelete(TempConfig):
    def test_deletes_both_copies_of_one_event(self):
        events = {
            'primary': [_ev('p1', 'Dentist', '2026-06-20T15:00:00-04:00')],
            'gf123':   [_ev('s1', 'Dentist', '2026-06-20T15:00:00-04:00')],
        }
        service = _service_with(events)
        with patch.object(gc, 'get_calendar_service', return_value=service):
            msg = gc.delete_calendar_event.invoke({'query': 'dentist'})
        delete = service.events.return_value.delete
        self.assertEqual(delete.call_count, 2)                 # both calendars
        deleted_ids = {c.kwargs['eventId'] for c in delete.call_args_list}
        self.assertEqual(deleted_ids, {'p1', 's1'})
        self.assertIn('2 calendar', msg)

    def test_ambiguous_lists_options(self):
        events = {'primary': [
            _ev('p1', 'Lunch', '2026-06-20T12:00:00-04:00'),
            _ev('p2', 'Dinner', '2026-06-20T19:00:00-04:00')]}
        service = _service_with(events)
        with patch.object(gc, 'get_calendar_service', return_value=service):
            msg = gc.delete_calendar_event.invoke({'query': 'with Priya'})
        self.assertIn('which one', msg.lower())
        service.events.return_value.delete.assert_not_called()

    def test_no_match(self):
        service = _service_with({})
        with patch.object(gc, 'get_calendar_service', return_value=service):
            msg = gc.delete_calendar_event.invoke({'query': 'ghost'})
        self.assertIn('No event', msg)


class TestUpdate(TempConfig):
    def test_move_into_the_past_refused(self):
        service = _service_with({'primary': [_ev('p1', 'HH Call', '2026-06-12T09:00:00-04:00')]})
        with patch.object(gc, 'get_calendar_service', return_value=service):
            msg = gc.update_calendar_event.invoke({'query': 'hh call', 'new_date_iso': '2026-05-25'})
        self.assertIn('Not moved', msg)
        service.events.return_value.patch.assert_not_called()

    def test_rename_patches_both_copies(self):
        events = {
            'primary': [_ev('p1', 'Dinner', '2026-06-20T19:00:00-04:00')],
            'gf123':   [_ev('s1', 'Dinner', '2026-06-20T19:00:00-04:00')],
        }
        service = _service_with(events)
        with patch.object(gc, 'get_calendar_service', return_value=service):
            msg = gc.update_calendar_event.invoke({'query': 'dinner', 'new_title': 'Anniversary dinner'})
        patch_call = service.events.return_value.patch
        self.assertEqual(patch_call.call_count, 2)
        self.assertEqual(patch_call.call_args.kwargs['body']['summary'], 'Anniversary dinner')

    def test_reschedule_sets_new_start(self):
        events = {'primary': [_ev('p1', 'Dentist', '2026-06-20T15:00:00-04:00')]}
        service = _service_with(events)
        with patch.object(gc, 'get_calendar_service', return_value=service):
            gc.update_calendar_event.invoke({'query': 'dentist', 'new_date_iso': '2026-06-21',
                                             'new_start_time': '16:00'})
        body = service.events.return_value.patch.call_args.kwargs['body']
        self.assertIn('2026-06-21T16:00', body['start']['dateTime'])

    def test_nothing_to_change(self):
        events = {'primary': [_ev('p1', 'Dentist', '2026-06-20T15:00:00-04:00')]}
        service = _service_with(events)
        with patch.object(gc, 'get_calendar_service', return_value=service):
            msg = gc.update_calendar_event.invoke({'query': 'dentist'})
        self.assertIn('Nothing to change', msg)

    def test_timed_patch_nulls_allday_date_field(self):
        # Making an all-day event timed must null the old `date` key, or Google 400s on
        # an event carrying both date and dateTime (the bug behind the bad calendar turn).
        events = {'primary': [_ev('p1', 'Trip', '2026-06-20')]}   # all-day (date only)
        service = _service_with(events)
        with patch.object(gc, 'get_calendar_service', return_value=service):
            gc.update_calendar_event.invoke({'query': 'trip', 'new_date_iso': '2026-06-21',
                                             'new_start_time': '09:00'})
        body = service.events.return_value.patch.call_args.kwargs['body']
        self.assertIn('dateTime', body['start'])
        self.assertIsNone(body['start']['date'])      # counterpart explicitly cleared
        self.assertIsNone(body['end']['date'])

    def test_api_error_returns_graceful_message_not_raw(self):
        events = {'primary': [_ev('p1', 'Dentist', '2026-06-20T15:00:00-04:00')]}
        service = _service_with(events)
        service.events.return_value.patch.return_value.execute.side_effect = Exception("HttpError 400")
        with patch.object(gc, 'get_calendar_service', return_value=service):
            msg = gc.update_calendar_event.invoke({'query': 'dentist', 'new_title': 'X'})
        self.assertNotIn('400', msg)                  # no raw error leaked
        self.assertIn('try again', msg.lower())


def _local(day, hh, mm=0):
    """A moment at his local wall-clock time."""
    return datetime(2026, 6, day, hh, mm).astimezone()


def _written_in(moment, ahead_hours):
    """That moment as Google writes it from a calendar set `ahead_hours` from his zone."""
    return moment.astimezone(timezone(moment.utcoffset() + timedelta(hours=ahead_hours))).isoformat()


class TestCopiesInOtherTimeZones(TempConfig):
    """Live: his two calendars are set to different time zones, so each copy of one lesson
    came back with its own offset. The edit saw two events, asked which one, and changed
    nothing; she told him the tool couldn't edit them at all."""

    def lessons(self):
        mon, thu = _local(15, 10), _local(18, 8)
        return {'primary': [_ev('p1', 'Guitar lesson', _written_in(mon, 3.5)),
                            _ev('p2', 'Guitar lesson', _written_in(thu, 3.5))],
                'gf123':   [_ev('s1', 'Guitar lesson', _written_in(mon, -7)),
                            _ev('s2', 'Guitar lesson', _written_in(thu, -7))]}

    def test_copies_written_in_different_zones_are_one_event(self):
        events = self.lessons()
        events = {cal: evs[:1] for cal, evs in events.items()}       # just Monday's
        service = _service_with(events)
        with patch.object(gc, 'get_calendar_service', return_value=service):
            msg = gc.update_calendar_event.invoke({'query': 'guitar',
                                                   'new_location': 'Blue Door Studio'})
        patch_call = service.events.return_value.patch
        self.assertEqual({c.kwargs['eventId'] for c in patch_call.call_args_list}, {'p1', 's1'})
        self.assertEqual(patch_call.call_args.kwargs['body'], {'location': 'Blue Door Studio'})
        self.assertIn('location', msg)
        self.assertIn('2 calendar', msg)

    def test_two_lessons_ask_which_in_his_time_not_the_calendars(self):
        service = _service_with(self.lessons())
        with patch.object(gc, 'get_calendar_service', return_value=service):
            msg = gc.update_calendar_event.invoke({'query': 'guitar', 'new_location': 'X'})
        self.assertIn('which one', msg.lower())
        self.assertIn('10:00 AM', msg)
        self.assertIn('8:00 AM', msg)
        self.assertEqual(msg.count('Guitar lesson'), 2)               # each lesson once
        self.assertNotIn('+', msg)                                     # no raw offsets
        service.events.return_value.patch.assert_not_called()

    def test_at_time_picks_one_of_two_on_a_day_and_a_wrong_time_changes_nothing(self):
        day = {'primary': [_ev('p1', 'Guitar lesson', _local(15, 10).isoformat()),
                           _ev('p2', 'Guitar lesson', _local(15, 17).isoformat())]}
        service = _service_with(day)
        with patch.object(gc, 'get_calendar_service', return_value=service):
            gc.delete_calendar_event.invoke({'query': 'guitar', 'at_time': '17:00'})
            msg = gc.update_calendar_event.invoke({'query': 'guitar', 'at_time': '12:00',
                                                   'new_title': 'X'})
        delete = service.events.return_value.delete
        self.assertEqual([c.kwargs['eventId'] for c in delete.call_args_list], ['p2'])
        self.assertIn('starts at 12:00', msg)
        service.events.return_value.patch.assert_not_called()

    def test_a_new_time_keeps_his_day_when_the_calendar_is_already_on_tomorrow(self):
        late = _local(15, 23)                                          # already tomorrow 6 hours east
        service = _service_with({'primary': [_ev('p1', 'Call', _written_in(late, 6))]})
        with patch.object(gc, 'get_calendar_service', return_value=service):
            gc.update_calendar_event.invoke({'query': 'call', 'new_start_time': '22:00'})
        body = service.events.return_value.patch.call_args.kwargs['body']
        self.assertIn('2026-06-15T22:00', body['start']['dateTime'])

    def test_notes_can_be_set_and_bad_times_are_refused_before_any_call(self):
        service = _service_with({'primary': [_ev('p1', 'Dentist', '2026-06-20T15:00:00-04:00')]})
        with patch.object(gc, 'get_calendar_service', return_value=service):
            gc.update_calendar_event.invoke({'query': 'dentist', 'new_description': 'bring forms'})
            self.assertEqual(service.events.return_value.patch.call_args.kwargs['body'],
                             {'description': 'bring forms'})
            self.assertIn('Error', gc.update_calendar_event.invoke(
                {'query': 'dentist', 'at_time': '10am', 'new_title': 'X'}))
            self.assertIn('Error', gc.delete_calendar_event.invoke(
                {'query': 'dentist', 'at_time': '25:00'}))


if __name__ == '__main__':
    unittest.main()
