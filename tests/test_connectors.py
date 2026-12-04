"""Tests for the weather and research connectors (network mocked).

Run: python3 -m unittest discover tests
"""
import os
import unittest
from unittest.mock import MagicMock, patch

from skills import weather_manager as wm
from skills import research_manager as rm


@patch.dict(os.environ, {'ARIA_HOSTED': ''})   # on the Mac: the IP may say where he is
class TestWeather(unittest.TestCase):
    def _forecast_response(self):
        return {'daily': {
            'time': ['2026-06-11'],
            'temperature_2m_max': [75.2], 'temperature_2m_min': [58.1],
            'precipitation_probability_max': [40], 'weather_code': [61]}}

    def test_profile_location_geocoded_and_formatted(self):
        geo = MagicMock()
        geo.json.return_value = {'results': [
            {'latitude': 42.3, 'longitude': -71.0, 'name': 'Boston'}]}
        forecast = MagicMock()
        forecast.json.return_value = self._forecast_response()
        with patch.object(wm, 'load_profile', return_value={'location': 'Boston'}), \
             patch.object(wm.requests, 'get', side_effect=[geo, forecast]):
            lines = wm.fetch_weather_lines(days=1)
        self.assertIn('Today: rainy, high 75°F / low 58°F', lines[0])
        self.assertIn('40% chance of rain', lines[0])
        self.assertIn('Boston', lines[0])

    def test_the_unit_set_at_setup_is_the_one_used(self):
        geo = MagicMock()
        geo.json.return_value = {'results': [
            {'latitude': 38.7, 'longitude': -9.1, 'name': 'Lisbon'}]}
        forecast = MagicMock()
        forecast.json.return_value = self._forecast_response()
        with patch.object(wm, 'load_profile',
                          return_value={'location': 'Lisbon', 'temperature_unit': 'celsius'}), \
             patch.object(wm, '_keeps_local_time', return_value=True), \
             patch.object(wm.requests, 'get', side_effect=[geo, forecast]) as get:
            lines = wm.fetch_weather_lines(days=1)
        self.assertIn('high 75°C', lines[0])
        self.assertEqual(get.call_args.kwargs['params']['temperature_unit'], 'celsius')
        self.assertEqual((wm.unit_for('US'), wm.unit_for('pt'), wm.unit_for(None)),
                         ('fahrenheit', 'celsius', 'celsius'))

    def test_failure_returns_none_not_raise(self):
        with patch.object(wm, 'load_profile', return_value={}), \
             patch.object(wm.requests, 'get', side_effect=Exception('net down')):
            self.assertIsNone(wm.fetch_weather_lines())

    def test_low_rain_chance_omitted(self):
        resp = self._forecast_response()
        resp['daily']['precipitation_probability_max'] = [5]
        resp['daily']['weather_code'] = [0]
        forecast = MagicMock()
        forecast.json.return_value = resp
        ip = MagicMock()
        ip.json.return_value = {'lat': 1, 'lon': 2, 'city': 'X'}
        with patch.object(wm, 'load_profile', return_value={}), \
             patch.object(wm.requests, 'get', side_effect=[ip, forecast]):
            lines = wm.fetch_weather_lines()
        self.assertNotIn('rain', lines[0])
        self.assertIn('clear', lines[0])


@patch.dict(os.environ, {'ARIA_HOSTED': ''})
class TestWhereHeIs(unittest.TestCase):
    """Live: abroad, with a VPN exiting in another country, the forecast was for the VPN's
    city. Every guess at where he is must keep the machine's clock."""

    def setUp(self):
        import os, time
        self._tz = os.environ.get('TZ')
        os.environ['TZ'] = 'Asia/Tokyo'
        time.tzset()

    def tearDown(self):
        import os, time
        if self._tz is None:
            os.environ.pop('TZ')
        else:
            os.environ['TZ'] = self._tz
        time.tzset()

    def _resolve(self, profile, *replies):
        resp = []
        for body in replies:
            m = MagicMock()
            m.json.return_value = body
            resp.append(m)
        with patch.object(wm, 'load_profile', return_value=profile), \
             patch.object(wm.requests, 'get', side_effect=resp) as get:
            return wm._resolve_location(), get

    def test_a_vpn_address_an_ocean_away_falls_back_to_his_time_zone(self):
        vpn = {'lat': 50.1, 'lon': 8.7, 'city': 'Frankfurt', 'timezone': 'Europe/Berlin'}
        here = {'results': [{'latitude': 35.7, 'longitude': 139.7, 'name': 'Tokyo',
                             'timezone': 'Asia/Tokyo'}]}
        (lat, lon, place), get = self._resolve({}, vpn, here)
        self.assertEqual((lat, lon), (35.7, 139.7))
        self.assertIn('Tokyo (going by your time zone', place)
        self.assertEqual(get.call_args.kwargs['params']['name'], 'Tokyo')

    def test_a_saved_city_he_has_left_is_passed_over(self):
        lisbon = {'results': [{'latitude': 38.7, 'longitude': -9.1, 'name': 'Lisbon',
                               'timezone': 'Europe/Lisbon'}]}
        ip = {'lat': 34.7, 'lon': 135.5, 'city': 'Osaka', 'timezone': 'Asia/Tokyo'}
        (_, _, place), _ = self._resolve({'location': 'Lisbon'}, lisbon, ip)
        self.assertEqual(place, 'Osaka')

    def test_the_city_he_said_wins_when_it_keeps_his_clock(self):
        osaka = {'results': [{'latitude': 34.7, 'longitude': 135.5, 'name': 'Osaka',
                              'timezone': 'Asia/Tokyo'}]}
        (_, _, place), get = self._resolve({'location': 'Osaka'}, osaka)
        self.assertEqual(place, 'Osaka')
        self.assertEqual(get.call_count, 1)                 # no IP lookup needed


class TestResearch(unittest.TestCase):
    def test_fetch_strips_chrome_and_truncates(self):
        html = ('<html><head><style>x{}</style></head><body><nav>menu</nav>'
                '<p>real content here</p><script>junk()</script>'
                '<footer>footer</footer></body></html>')
        resp = MagicMock(text=html)
        resp.raise_for_status = MagicMock()
        with patch.object(rm.requests, 'get', return_value=resp):
            out = rm.fetch_webpage.invoke({'url': 'https://x.com'})
        self.assertIn('real content here', out)
        self.assertNotIn('menu', out)
        self.assertNotIn('junk', out)

    def test_fetch_failure_is_graceful(self):
        with patch.object(rm.requests, 'get', side_effect=Exception('refused')):
            out = rm.fetch_webpage.invoke({'url': 'https://x.com'})
        self.assertIn("Couldn't fetch", out)


if __name__ == '__main__':
    unittest.main()
