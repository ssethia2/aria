"""Tests for the Google Calendar connector — dual-write rule, color, dedupe.

Google API is mocked; these run offline.
Run: python3 -m unittest discover tests
"""
import os
import tempfile
import time
import unittest
from datetime import date, datetime, timedelta
from unittest.mock import MagicMock, patch

from skills import google_calendar as gc


class TempConfigMixin:
    def setUp(self):
        fd, self.cfg = tempfile.mkstemp(suffix=".json")
        os.close(fd)
        os.unlink(self.cfg)
        self._p = patch.object(gc, 'CONFIG_PATH', self.cfg)
        self._p.start()
        self._today = patch.object(gc, '_today', return_value=date(2026, 6, 1))  # fixtures are June
        self._today.start()

    def tearDown(self):
        self._today.stop()
        self._p.stop()
        if os.path.exists(self.cfg):
            os.unlink(self.cfg)


def _service():
    service = MagicMock()
    service.events.return_value.insert.return_value.execute.return_value = {'id': 'ev1'}
    return service


class TestStandingRule(TempConfigMixin, unittest.TestCase):
    def test_event_lands_on_both_calendars_yellow_on_shared_only(self):
        gc._save_config({'shared_calendar_id': 'gf123', 'shared_calendar_label': 'us'})
        service = _service()
        with patch.object(gc, 'get_calendar_service', return_value=service):
            msg = gc.create_calendar_event.invoke({
                'title': 'Dinner', 'date_iso': '2026-06-14', 'start_time': '19:00'})

        calls = service.events.return_value.insert.call_args_list
        self.assertEqual(len(calls), 2)
        by_cal = {c.kwargs['calendarId']: c.kwargs['body'] for c in calls}
        self.assertIn('primary', by_cal)
        self.assertIn('gf123', by_cal)
        self.assertNotIn('colorId', by_cal['primary'])          # personal: default color
        self.assertEqual(by_cal['gf123']['colorId'], gc.YELLOW)  # shared: yellow
        self.assertIn('personal', msg)
        self.assertIn('us (yellow)', msg)

    def test_personal_only_deviation_skips_shared(self):
        gc._save_config({'shared_calendar_id': 'gf123'})
        service = _service()
        with patch.object(gc, 'get_calendar_service', return_value=service):
            msg = gc.create_calendar_event.invoke({
                'title': 'Secret gift shopping', 'date_iso': '2026-06-20',
                'calendars': 'personal_only'})
        calls = service.events.return_value.insert.call_args_list
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0].kwargs['calendarId'], 'primary')
        self.assertNotIn('yellow', msg)

    def test_shared_only_deviation_skips_personal(self):
        gc._save_config({'shared_calendar_id': 'gf123'})
        service = _service()
        with patch.object(gc, 'get_calendar_service', return_value=service):
            gc.create_calendar_event.invoke({
                'title': 'Her thing', 'date_iso': '2026-06-20',
                'calendars': 'shared_only'})
        calls = service.events.return_value.insert.call_args_list
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0].kwargs['calendarId'], 'gf123')
        self.assertEqual(calls[0].kwargs['body']['colorId'], gc.YELLOW)

    def test_unconfigured_shared_creates_personal_and_flags_setup(self):
        service = _service()
        with patch.object(gc, 'get_calendar_service', return_value=service):
            msg = gc.create_calendar_event.invoke({
                'title': 'Dentist', 'date_iso': '2026-06-15'})
        self.assertEqual(service.events.return_value.insert.call_count, 1)
        self.assertIn("not configured", msg)

    def test_timed_event_has_times_allday_has_dates(self):
        timed = gc._event_body('X', '2026-06-14', '19:00', '21:00')
        self.assertIn('dateTime', timed['start'])
        self.assertIn('2026-06-14T19:00', timed['start']['dateTime'])
        self.assertIn('2026-06-14T21:00', timed['end']['dateTime'])
        allday = gc._event_body('Y', '2026-06-14')
        self.assertEqual(allday['start'], {'date': '2026-06-14'})
        self.assertEqual(allday['end'], {'date': '2026-06-15'})

    def test_location_lands_on_both_copies(self):
        gc._save_config({'shared_calendar_id': 'gf123'})
        service = _service()
        with patch.object(gc, 'get_calendar_service', return_value=service):
            gc.create_calendar_event.invoke({'title': 'Guitar lesson', 'date_iso': '2026-06-14',
                                             'start_time': '10:00', 'location': 'Blue Door Studio'})
        bodies = [c.kwargs['body'] for c in service.events.return_value.insert.call_args_list]
        self.assertEqual([b.get('location') for b in bodies], ['Blue Door Studio'] * 2)

    def test_default_duration_is_one_hour(self):
        body = gc._event_body('X', '2026-06-14', '19:00')
        self.assertIn('2026-06-14T20:00', body['end']['dateTime'])

    def test_past_date_refused_before_any_api_call(self):
        # Live bug: on Friday 2026-10-16, "monday" became 2026-10-12 (already gone).
        service = _service()
        with patch.object(gc, 'get_calendar_service', return_value=service), \
             patch.object(gc, '_today', return_value=date(2026, 10, 16)):
            msg = gc.create_calendar_event.invoke({
                'title': 'HH Call', 'date_iso': '2026-10-12', 'start_time': '09:00'})
        self.assertIn('Not created', msg)
        self.assertIn('Monday 2026-10-12 is in the past', msg)
        self.assertIn('today is Friday 2026-10-16', msg)
        service.events.assert_not_called()

    def test_today_and_explicit_past_are_allowed(self):
        gc._save_config({})
        for args in ({'date_iso': '2026-06-01'},                        # today
                     {'date_iso': '2026-05-20', 'allow_past': True}):   # asked for the past
            service = _service()
            with patch.object(gc, 'get_calendar_service', return_value=service):
                msg = gc.create_calendar_event.invoke({'title': 'X', **args})
            self.assertNotIn('Not created', msg)
            service.events.return_value.insert.assert_called()

    def test_bad_date_rejected_before_any_api_call(self):
        service = _service()
        with patch.object(gc, 'get_calendar_service', return_value=service):
            msg = gc.create_calendar_event.invoke({
                'title': 'X', 'date_iso': 'Saturday'})
        self.assertIn('Error', msg)
        service.events.assert_not_called()


class TestFetchDedupe(TempConfigMixin, unittest.TestCase):
    def test_mirrored_events_collapse_to_one_line(self):
        gc._save_config({'shared_calendar_id': 'gf123'})
        service = MagicMock()
        event = {'summary': 'Dinner', 'start': {'dateTime': '2026-06-14T19:00:00-07:00'}}
        service.events.return_value.list.return_value.execute.return_value = {
            'items': [event]}
        with patch.object(gc, 'get_calendar_service', return_value=service):
            lines = gc.fetch_events(days=1)
        self.assertEqual(len(lines), 1)      # appears on both calendars, listed once
        self.assertIn('Dinner', lines[0])

    def test_copies_written_in_each_calendars_own_zone_collapse_and_are_not_hers(self):
        # Live: his two calendars are set to different time zones, so one lesson came back
        # as two lines, the second tagged as shared-only.
        gc._save_config({'shared_calendar_id': 'gf123'})
        service = MagicMock()

        def list_events(calendarId=None, **kw):
            when = ('2026-06-15T17:00:00+09:00' if calendarId == 'primary'
                    else '2026-06-15T04:00:00-04:00')
            m = MagicMock()
            m.execute.return_value = {'items': [{'summary': 'Guitar lesson',
                                                 'start': {'dateTime': when}}]}
            return m
        service.events.return_value.list.side_effect = list_events
        with patch.object(gc, 'get_calendar_service', return_value=service):
            lines = gc.fetch_events(days=1)
        self.assertEqual(len(lines), 1)
        self.assertNotIn('[shared only]', lines[0])

    def test_no_service_returns_none(self):
        with patch.object(gc, 'get_calendar_service', return_value=None):
            self.assertIsNone(gc.fetch_events())

    def _two_calendar_service(self):
        """personal has 'Dentist' + mirrored 'Dinner'; shared has 'Dinner' + Ashley's
        'Girls night' (shared-only)."""
        service = MagicMock()
        dinner = {'summary': 'Dinner', 'start': {'dateTime': '2026-07-20T19:00:00-04:00'}}
        dentist = {'summary': 'Dentist', 'start': {'dateTime': '2026-07-20T09:00:00-04:00'}}
        girls = {'summary': 'Girls night', 'start': {'dateTime': '2026-07-21T20:00:00-04:00'}}

        def list_events(calendarId=None, **kw):
            items = [dentist, dinner] if calendarId == 'primary' else [dinner, girls]
            m = MagicMock(); m.execute.return_value = {'items': items}
            return m

        service.events.return_value.list.side_effect = list_events
        return service

    def test_shared_only_events_are_tagged_in_merged_view(self):
        gc._save_config({'shared_calendar_id': 'gf123'})
        with patch.object(gc, 'get_calendar_service',
                          return_value=self._two_calendar_service()):
            lines = gc.fetch_events(days=3)
        self.assertEqual(len(lines), 3)                       # dinner deduped
        girls = next(l for l in lines if 'Girls night' in l)
        self.assertIn('[shared only]', girls)                 # attribution preserved
        self.assertNotIn('[shared only]', next(l for l in lines if 'Dinner' in l))
        self.assertLess(lines.index(next(l for l in lines if 'Dentist' in l)),
                        lines.index(girls))                   # chronological across cals

    def test_scoped_shared_fetch_only_hits_shared_calendar(self):
        gc._save_config({'shared_calendar_id': 'gf123'})
        service = self._two_calendar_service()
        with patch.object(gc, 'get_calendar_service', return_value=service):
            lines = gc.fetch_events(days=3, calendar='shared')
        called_ids = [c.kwargs.get('calendarId')
                      for c in service.events.return_value.list.call_args_list]
        self.assertEqual(called_ids, ['gf123'])               # personal never queried
        self.assertEqual(len(lines), 2)                       # dinner + girls night, no tag
        self.assertFalse(any('[shared only]' in l for l in lines))

    def test_scoped_shared_without_config_is_empty(self):
        with patch.object(gc, 'get_calendar_service', return_value=MagicMock()):
            self.assertEqual(gc.fetch_events(days=3, calendar='shared'), [])

    def test_times_read_in_his_timezone_over_the_next_24_hours(self):
        # The briefing ran in his evening abroad and listed a New York 6:30 PM call as
        # "Tue 18:30" — it was 3:30 AM Wednesday where he was.
        service = MagicMock()
        call = {'summary': 'Late call', 'start': {'dateTime': '2026-11-03T18:30:00-05:00',
                                                 'timeZone': 'America/New_York'}}
        service.events.return_value.list.return_value.execute.return_value = {'items': [call]}
        tz = os.environ.get('TZ')
        os.environ['TZ'] = 'Asia/Dubai'
        time.tzset()
        try:
            with patch.object(gc, 'get_calendar_service', return_value=service):
                lines = gc.fetch_events(hours=24, calendar='personal')
        finally:
            if tz is None:
                os.environ.pop('TZ')
            else:
                os.environ['TZ'] = tz
            time.tzset()
        self.assertEqual(lines, ['Wed 3:30 AM — Late call'])
        kw = service.events.return_value.list.call_args.kwargs
        window = datetime.fromisoformat(kw['timeMax']) - datetime.fromisoformat(kw['timeMin'])
        self.assertEqual(window, timedelta(hours=24))

    def test_tool_rejects_bad_scope(self):
        self.assertIn("Error", gc.get_calendar_events.invoke(
            {"days": 1, "calendar": "girlfriend"}))


class TestConfig(TempConfigMixin, unittest.TestCase):
    def test_configure_tool_roundtrip(self):
        msg = gc.configure_shared_calendar.invoke({
            'calendar_id': 'abc@group.calendar.google.com', 'label': 'Satvik+GF'})
        self.assertIn('Saved', msg)
        self.assertEqual(gc._load_config()['shared_calendar_id'],
                         'abc@group.calendar.google.com')


if __name__ == '__main__':
    unittest.main()
