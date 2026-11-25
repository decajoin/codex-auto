import datetime as dt
import tempfile
import unittest
from unittest.mock import Mock

import codex_auto as app
import window_schedule as schedule


class ScheduleTest(unittest.TestCase):
    def setUp(self):
        self.cfg = app.load_settings(app.ROOT / 'settings.example.json')
        self.zone, self.slots = schedule.load_schedule_config(self.cfg)

    def at(self, hour, minute=0, second=0):
        return dt.datetime(2026, 11, 12, hour, minute, second, tzinfo=self.zone)

    def test_config_driven_slots_support_int_and_hhmm(self):
        custom = app.normalize_config({
            'binary': '/usr/local/bin/codex',
            'accounts': {
                'a1': {'home': '/tmp/a1'},
                'a2': {'home': '/tmp/a2', 'aliases': ['second']},
            },
            'schedule': {
                'timezone': 'Asia/Shanghai',
                'slots': {'a1': [7, '12:00'], 'second': ['08:30', '14:30']},
            },
        })
        zone, slots = schedule.load_schedule_config(custom)
        self.assertEqual(schedule.format_slots(slots), {'a1': ['07:00', '12:00'], 'a2': ['08:30', '14:30']})
        self.assertEqual(schedule.due_slots(dt.datetime(2026, 11, 12, 8, 30, tzinfo=zone), zone, slots),
                         [('a2', '2026-11-12/08:30/a2')])

    def test_rejects_unknown_account_in_schedule(self):
        bad = dict(self.cfg, schedule={'slots': {'missing': ['07:00']}})
        with self.assertRaises(ValueError):
            schedule.load_schedule_config(bad)

    def test_no_catchup_and_explicit_timezone(self):
        self.assertEqual(schedule.due_slots(self.at(7, 1), self.zone, self.slots), [])
        utc = self.at(7).astimezone(dt.timezone.utc)
        self.assertEqual(schedule.due_slots(utc, self.zone, self.slots)[0][0], 'acc1')

    def test_at_most_once_even_if_skipped_and_future_slot_unchanged(self):
        runner = Mock(return_value=dict(exit_code=2, reason='现有窗口仍在运行'))
        with tempfile.TemporaryDirectory() as directory:
            store = app.Store(directory)
            schedule.tick(self.at(7), store, zone=self.zone, slots=self.slots, runner=runner)
            schedule.tick(self.at(7, 0, 50), store, zone=self.zone, slots=self.slots, runner=runner)
            self.assertEqual(runner.call_count, 1)
            schedule.tick(self.at(12), store, zone=self.zone, slots=self.slots, runner=runner)
            self.assertEqual(runner.call_count, 2)

    def test_failed_attempt_not_retried(self):
        runner = Mock(side_effect=RuntimeError('test'))
        with tempfile.TemporaryDirectory() as directory:
            store = app.Store(directory)
            result = schedule.tick(self.at(10), store, zone=self.zone, slots=self.slots, runner=runner)
            self.assertEqual(result[0]['exit_code'], 2)
            schedule.tick(self.at(10), store, zone=self.zone, slots=self.slots, runner=runner)
            self.assertEqual(runner.call_count, 1)

    def test_next_day_ordering(self):
        slots = schedule.upcoming(self.at(19, 1), self.zone, self.slots)
        self.assertEqual(slots[0]['at'], '2026-11-13T07:00:00+08:00')


if __name__ == '__main__':
    unittest.main()
