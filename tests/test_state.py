#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""app.state.AppState -- progress registry (with the remaining-time estimate) and pause().

``app.state`` imports nothing but ``threading``, so it is safe to import here
(unlike ``app.daemon`` / ``app.web.server``, which read the real config).
"""

import unittest

import tests  # noqa: F401  (installs the no-network guard)
from app.state import AppState
from core.types import ProgressEvent


class Eta(unittest.TestCase):
    def setUp(self):
        self.state = AppState()
        self.now = 0.0
        self.state._clock = lambda: self.now

    def feed(self, t, **event):
        self.now = float(t)
        self.state.on_progress(7, ProgressEvent(**event))
        return self.state.tasks_progress_rate.get(7)

    def test_no_estimate_until_the_percentage_has_moved(self):
        self.assertIsNone(self.feed(0, rate=0, filename='f', status='正在解析')['eta'])
        self.assertIsNone(self.feed(10, rate=10)['eta'])        # first sample: nothing to compare with

    def test_estimate_is_remaining_percent_over_observed_speed(self):
        self.feed(0, rate=0, filename='f', status='正在解析')
        self.feed(10, rate=10)
        # 30 % in 30 s = 1 %/s; 60 % left -> 60 s
        self.assertEqual(self.feed(40, rate=40)['eta'], 60)
        # 60 % in 60 s since the first sample; 30 % left -> 30 s
        self.assertEqual(self.feed(70, rate=70)['eta'], 30)
        self.assertEqual(self.feed(100, rate=100)['eta'], 0)

    def test_too_short_a_window_gives_no_estimate(self):
        self.feed(10, rate=10)
        self.assertIsNone(self.feed(12, rate=30)['eta'])        # 2 s of data is noise

    def test_a_restart_discards_the_old_speed(self):
        self.feed(10, rate=10)
        self.feed(40, rate=40)
        self.assertIsNone(self.feed(200, rate=2)['eta'])        # retry: percentage fell back
        # measured afresh from the restart: 8 % in 40 s; 90 % left -> 450 s
        self.assertEqual(self.feed(240, rate=10)['eta'], 450)

    def test_status_only_updates_keep_the_estimate(self):
        self.feed(10, rate=10)
        self.feed(40, rate=40)
        self.assertEqual(self.feed(41, status='正在下載')['eta'], 60)

    def test_done_removes_the_entry_and_its_bookkeeping(self):
        self.feed(10, rate=10)
        self.feed(40, rate=40)
        self.feed(50, done=True)
        self.assertEqual(self.state.tasks_progress_rate, {})
        self.assertEqual(self.state._progress_base, {})

    def test_registry_entries_stay_json_plain(self):
        entry = self.feed(10, rate=10, filename='f', status='s')
        self.assertEqual(set(entry), {'rate', 'filename', 'status', 'eta'})


class Pause(unittest.TestCase):
    def test_pause_sets_flag_and_reason_and_keeps_the_streak(self):
        s = AppState()
        s.record_failure(0, 'x')
        s.pause('user')
        self.assertEqual((s.batch_download_paused, s.pause_reason, s.consecutive_failures),
                         (True, 'user', 1))
        s.clear_pause()
        self.assertEqual((s.batch_download_paused, s.pause_reason, s.consecutive_failures),
                         (False, '', 0))


if __name__ == '__main__':
    unittest.main()
