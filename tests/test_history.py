#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""core.history.HistoryStore, app.notify's level filter, and the blocked queue outcome."""

import os
import unittest

import tests
from app import notify
from core import history, queue_store


class History(unittest.TestCase):
    def setUp(self):
        self.path = os.path.join(tests.make_tmpdir(self), 'h.json')

    def test_newest_first_capped_and_survives_a_restart(self):
        s = history.HistoryStore(self.path)
        for i in range(history.MAX_ENTRIES + 5):
            s.add(i, 't%d' % i, 'ok')
        again = history.HistoryStore(self.path).list()
        self.assertEqual((len(again), again[0]['sn']), (history.MAX_ENTRIES, history.MAX_ENTRIES + 4))

    def test_corrupt_file_and_unknown_outcome(self):
        with open(self.path, 'w') as f:
            f.write('{nope')
        s = history.HistoryStore(self.path)
        self.assertEqual(s.list(), [])
        with self.assertRaises(ValueError):
            s.add(1, 't', 'weird')

    def test_rev_moves_on_every_change(self):
        s = history.HistoryStore(self.path)
        s.add(1, 't', 'failed', 'why')
        self.assertEqual((s.rev, s.clear(), s.rev), (1, 1, 2))


class NotifyLevels(unittest.TestCase):
    def test_levels(self):
        got = {lv: [k for k in ('done', 'problem') if notify.wanted(lv, k)] for lv in ('off', 'problems', 'all', 'junk')}
        self.assertEqual(got, {'off': [], 'problems': ['problem'], 'all': ['done', 'problem'], 'junk': []})


class BlockedRun(unittest.TestCase):
    def test_blocked_item_and_the_rest_go_back(self):
        items = [{'id': 'db:%d' % i, 'sn': i} for i in range(1, 5)]
        pending = {i: {} for i in range(1, 5)}
        back, done = [], []
        r = queue_store.run_items(items, lambda i: 'ok' if i['sn'] == 1 else 'blocked', pending,
                                  requeue=back.extend, on_done=done.append)
        self.assertEqual(([i['sn'] for i in back], [i['sn'] for i in done], pending), ([2, 3, 4], [1], {}))
        self.assertEqual(r['requeued'], 3)


if __name__ == '__main__':
    unittest.main()
