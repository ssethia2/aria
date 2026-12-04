"""Tests for the first-run wizard's env-rendering (the testable core).

Run: python3 -m unittest discover tests
"""
import unittest

from unittest.mock import patch

import setup_wizard as wiz


class TestRenderEnv(unittest.TestCase):
    TEMPLATE = [
        "# comment line\n",
        "TELEGRAM_BOT_TOKEN=\n",
        "ANTHROPIC_API_KEY=\n",
        "# another comment\n",
        "GEMINI_API_KEY=\n",
    ]

    def test_fills_provided_keys_keeps_comments(self):
        out = wiz.render_env(self.TEMPLATE, {
            'TELEGRAM_BOT_TOKEN': '123:abc', 'ANTHROPIC_API_KEY': 'sk-ant'})
        self.assertIn("TELEGRAM_BOT_TOKEN=123:abc", out)
        self.assertIn("ANTHROPIC_API_KEY=sk-ant", out)
        self.assertIn("# comment line", out)
        self.assertIn("# another comment", out)

    def test_unprovided_key_stays_blank(self):
        out = wiz.render_env(self.TEMPLATE, {'TELEGRAM_BOT_TOKEN': 'x'})
        self.assertIn("GEMINI_API_KEY=\n", out)

    def test_does_not_touch_comment_lines_with_equals(self):
        out = wiz.render_env(["# KEY=ignore me\n", "REAL=\n"], {'REAL': 'v'})
        self.assertIn("# KEY=ignore me", out)
        self.assertIn("REAL=v", out)


class TestExistingValues(unittest.TestCase):
    def test_parses_keys_skips_comments(self):
        import os, tempfile
        fd, path = tempfile.mkstemp()
        os.close(fd)
        with open(path, 'w') as f:
            f.write("# c\nFOO=bar\nBAZ=qux\n#X=y\n")
        try:
            vals = wiz._existing_values(path)
        finally:
            os.unlink(path)
        self.assertEqual(vals, {'FOO': 'bar', 'BAZ': 'qux'})


class TestAboutYou(unittest.TestCase):
    """The questions about the person she works for: what's typed lands in the profile and
    .env, Enter keeps what's there, and a malformed answer is asked again."""

    def _run(self, answers, profile=None, env=None, place=None):
        replies = iter(answers)
        asked = []

        def ask(question, current):
            asked.append((question, current))
            return next(replies) or current
        with patch('builtins.print'):
            out = wiz.about_you(ask, profile or {}, env or {}, place_of=lambda city: place)
        return out, asked

    def test_answers_land_in_the_profile_and_env(self):
        (profile, env), _ = self._run(
            ["Sam Rivera", "she/her", "Lisbon", "07:30", "22-7", "detailed"],
            place={'timezone': 'Europe/Lisbon', 'country_code': 'PT'})
        self.assertEqual(profile, {'name': 'Sam Rivera', 'pronouns': 'she/her', 'location': 'Lisbon',
                                   'timezone': 'Europe/Lisbon', 'temperature_unit': 'celsius',
                                   'reply_style': 'detailed'})
        self.assertEqual(env, {'BRIEFING_TIME': '07:30', 'QUIET_HOURS': '22-7'})

    def test_enter_keeps_what_is_there_and_defaults_fill_the_rest(self):
        start = {'name': 'Kim Lee', 'location': 'Porto', 'timezone': 'Europe/Lisbon'}
        (profile, env), asked = self._run([""] * 6, profile=start)
        self.assertEqual(profile, dict(start, reply_style='brief'))
        self.assertEqual(env, {'BRIEFING_TIME': '08:00', 'QUIET_HOURS': '23-8'})
        self.assertEqual(asked[0][1], 'Kim Lee')

    def test_the_example_name_is_not_offered_as_theirs(self):
        _, asked = self._run([""] * 6, profile={'name': 'Your Name'})
        self.assertEqual(asked[0][1], '')

    def test_a_malformed_answer_is_asked_again(self):
        (profile, env), asked = self._run(
            ["Jo", "", "", "7am", "7:15", "all night", "23-8", "short", "brief"])
        self.assertEqual(env, {'BRIEFING_TIME': '07:15', 'QUIET_HOURS': '23-8'})
        self.assertEqual(profile['reply_style'], 'brief')
        self.assertEqual(len(asked), 9)

    def test_a_city_that_cannot_be_placed_is_still_saved(self):
        (profile, _), _ = self._run(["Jo", "", "Northwind Falls", "", "", ""], place=None)
        self.assertEqual(profile['location'], 'Northwind Falls')
        self.assertNotIn('timezone', profile)

    def test_a_us_home_reads_fahrenheit(self):
        (profile, _), _ = self._run(["Jo", "", "Austin", "", "", ""],
                                    place={'timezone': 'America/Chicago', 'country_code': 'US'})
        self.assertEqual(profile['temperature_unit'], 'fahrenheit')


if __name__ == '__main__':
    unittest.main()
