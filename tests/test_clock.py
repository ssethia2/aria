"""Whose clock a hosted Aria keeps (clock.py).

On a server the machine's zone is its data centre's, so the zone comes from where he said
he is. On the Mac nothing changes: the Mac's own zone follows him.

Run: python3 -m unittest discover tests
"""
import json
import os
import tempfile
import time
import unittest
from datetime import datetime
from unittest.mock import MagicMock, patch

import clock
import memory
from skills import email_manager
from skills import weather_manager as wm

OSAKA = {'latitude': 34.7, 'longitude': 135.5, 'name': 'Osaka', 'timezone': 'Asia/Tokyo'}
LISBON = {'latitude': 38.7, 'longitude': -9.1, 'name': 'Lisbon', 'timezone': 'Europe/Lisbon'}


class _ClockCase(unittest.TestCase):
    def setUp(self):
        self._tz = os.environ.get('TZ')
        os.environ['TZ'] = 'UTC'                       # a server in its data centre
        time.tzset()
        self.profile = os.path.join(tempfile.mkdtemp(), 'profile.json')
        self._patches = [patch.object(memory, 'PROFILE_PATH', self.profile)]
        for p in self._patches:
            p.start()

    def tearDown(self):
        for p in self._patches:
            p.stop()
        if self._tz is None:
            os.environ.pop('TZ', None)
        else:
            os.environ['TZ'] = self._tz
        time.tzset()

    def _saved(self, **profile):
        with open(self.profile, 'w') as f:
            json.dump(profile, f)

    def _read(self):
        with open(self.profile) as f:
            return json.load(f)

    def _offset_hours(self):
        return datetime.now().astimezone().utcoffset().total_seconds() / 3600


@patch.dict(os.environ, {'ARIA_HOSTED': '1'})
class TestHosted(_ClockCase):
    def test_a_server_keeps_the_zone_he_is_in(self):
        self._saved(location='Osaka', timezone='Asia/Tokyo')
        self.assertEqual(clock.keep_his_clock(), 'Asia/Tokyo')
        self.assertEqual(self._offset_hours(), 9)

    def test_a_saved_city_without_a_zone_is_placed_once(self):
        self._saved(location='Osaka')
        with patch.object(wm, '_geocode', return_value=OSAKA) as geo:
            self.assertEqual(clock.keep_his_clock(), 'Asia/Tokyo')
        geo.assert_called_once_with('Osaka')
        self.assertEqual(self._read()['timezone'], 'Asia/Tokyo')
        self.assertEqual(self._offset_hours(), 9)

    def test_nowhere_saved_keeps_the_host_zone(self):
        self._saved()
        self.assertIsNone(clock.keep_his_clock())
        self.assertEqual(self._offset_hours(), 0)

    def test_saying_where_he_is_moves_the_clock_and_tells_her_the_time(self):
        self._saved(location='Osaka', timezone='Asia/Tokyo')
        clock.keep_his_clock()
        with patch.object(wm, '_geocode', return_value=LISBON):
            out = email_manager.update_memory.invoke({'key': 'location', 'value': 'Lisbon'})
        self.assertIn('Europe/Lisbon', out)
        self.assertEqual(self._read(), {'location': 'Lisbon', 'timezone': 'Europe/Lisbon'})
        self.assertEqual(os.environ['TZ'], 'Europe/Lisbon')

    def test_a_place_that_cant_be_found_leaves_the_clock(self):
        self._saved(location='Osaka', timezone='Asia/Tokyo')
        clock.keep_his_clock()
        with patch.object(wm, '_geocode', side_effect=Exception('net down')):
            out = email_manager.update_memory.invoke({'key': 'location', 'value': 'Nowhere'})
        self.assertEqual(out, 'Memory successfully updated.')
        self.assertEqual(self._read()['timezone'], 'Asia/Tokyo')
        self.assertEqual(self._offset_hours(), 9)

    def test_quiet_hours_come_from_the_setting(self):
        for raw, want in (("22-7", (22, 7)), ("23:00-08:00", (23, 8)), ("", (23, 8)),
                          ("all night", (23, 8)), ("8-8", (23, 8))):
            with patch.dict(os.environ, {"QUIET_HOURS": raw}), patch('builtins.print'):
                self.assertEqual(clock.quiet_hours(), want, raw)

    def test_weather_never_asks_where_the_server_is(self):
        """The server's IP is its data centre: skip it, and go by his kept clock."""
        self._saved()
        clock._use('Asia/Tokyo')
        reply = MagicMock()
        reply.json.return_value = {'results': [dict(OSAKA, name='Tokyo')]}
        with patch.object(wm.requests, 'get', return_value=reply) as get:
            _, _, place = wm._resolve_location()
        self.assertEqual(get.call_count, 1)
        self.assertNotIn('ip-api', get.call_args.args[0])
        self.assertIn('Tokyo', place)


@patch.dict(os.environ, {'ARIA_HOSTED': ''})
class TestOnTheMac(_ClockCase):
    def test_the_mac_keeps_its_own_zone(self):
        self._saved(location='Osaka', timezone='Asia/Tokyo')
        self.assertIsNone(clock.keep_his_clock())
        self.assertEqual(self._offset_hours(), 0)

    def test_saying_where_he_is_saves_the_zone_but_leaves_the_clock(self):
        self._saved()
        with patch.object(wm, '_geocode', return_value=OSAKA):
            out = email_manager.update_memory.invoke({'key': 'location', 'value': 'Osaka'})
        self.assertEqual(out, 'Memory successfully updated.')
        self.assertEqual(self._read()['timezone'], 'Asia/Tokyo')
        self.assertEqual(self._offset_hours(), 0)


if __name__ == '__main__':
    unittest.main()
