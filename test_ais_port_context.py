"""Tests for official solar and NOAA-predicted-tide event context."""
from datetime import date
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

import ais_port_context as context


class ContextTests(unittest.TestCase):
    def test_solar_and_tide_context_marks_darkness_and_interpolates_tide(self):
        solar = {'civil_dawn_utc': '2026-06-01T09:00:00+00:00',
                 'civil_dusk_utc': '2026-06-02T01:00:00+00:00',
                 'sunrise_utc': '2026-06-01T09:30:00+00:00', 'sunset_utc': '2026-06-02T00:30:00+00:00'}
        tide = {'station_id': 'fixture', 'predictions': [
            {'utc': '2026-06-01T00:00:00+00:00', 'height_m': 1},
            {'utc': '2026-06-01T01:00:00+00:00', 'height_m': 3}]}
        dark = context.event_context({'solar': solar, 'tide': tide}, '2026-06-01T00:30:00Z')
        self.assertEqual(dark['dark_at_closest_approach'], 'True')
        self.assertEqual(dark['predicted_tide_height_m'], 2.0)
        daylight = context.event_context({'solar': solar, 'tide': tide}, '2026-06-01T12:00:00Z')
        self.assertEqual(daylight['dark_at_closest_approach'], 'False')

    def test_collect_context_records_source_failures(self):
        class BrokenCache:
            def fetch(self, url):
                raise OSError('offline fixture')
        result = context.collect_port_context(date(2026, 6, 1), (-74, 40, -73, 41), BrokenCache())
        self.assertEqual({item['kind'] for item in result['errors']}, {'solar', 'tide'})

    def test_solar_context_rolls_western_utc_sunset_into_next_day(self):
        class FixtureCache:
            def __init__(self, root):
                self.root = root

            def fetch(self, url):
                target = self.root / 'solar.json'
                target.write_text(json.dumps({'properties': {'data': {'sundata': [
                    {'phen': 'Rise', 'time': '09:27'}, {'phen': 'Set', 'time': '00:18'},
                    {'phen': 'Begin civil twilight', 'time': '08:55'},
                    {'phen': 'End civil twilight', 'time': '00:51'}]}}}))
                return target, {}
        with TemporaryDirectory() as directory:
            solar = context._sun_context(date(2026, 6, 1), 40.37, -73.74, FixtureCache(Path(directory)))
        self.assertEqual(solar['sunset_utc'], '2026-06-02T00:18:00+00:00')
        self.assertEqual(solar['civil_dusk_utc'], '2026-06-02T00:51:00+00:00')


if __name__ == '__main__':
    unittest.main()
