#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""core.queue_store -- the persistent manual download queue.

Every test gets a fresh ``QueueStore`` (not the module-level ``store``) and
points ``core.config.data_dir`` at a scratch directory, so the real
``data/download_queue.json`` is never read or written.
"""

import json
import os
import threading
import unittest
from unittest import mock

from tests import LOG, make_tmpdir
from core import config
from core import queue_store
from core.queue_store import QueueStore


class QueueTestCase(unittest.TestCase):
    def setUp(self):
        LOG.clear()
        self.data_dir = os.path.join(make_tmpdir(self), 'data')
        p = mock.patch.object(config, 'data_dir', self.data_dir)
        p.start()
        self.addCleanup(p.stop)
        self.path = os.path.join(self.data_dir, 'download_queue.json')

    def write_file(self, payload, raw=False):
        os.makedirs(self.data_dir, exist_ok=True)
        with open(self.path, 'w', encoding='utf-8') as f:
            f.write(payload if raw else json.dumps(payload, ensure_ascii=False))

    def read_file(self):
        with open(self.path, 'r', encoding='utf-8') as f:
            return json.load(f)


class AddAndIdentity(QueueTestCase):
    def test_add_returns_counts_and_lists_oldest_first(self):
        q = QueueStore()
        self.assertEqual(q.add([{'kind': 'db', 'sn': 111, 'title': 'A'},
                                {'kind': 'manual', 'sn': 222, 'title': 'B'}]), (2, 0))
        self.assertEqual(q.add([{'kind': 'db', 'sn': 333, 'title': 'C'}]), (1, 0))
        self.assertEqual([i['id'] for i in q.list()], ['db:111', 'manual:222', 'db:333'])

    def test_readding_same_kind_sn_replaces(self):
        q = QueueStore()
        q.add([{'kind': 'manual', 'sn': 500, 'title': 'X', 'options': {'mode': 'all'}}])
        self.assertEqual(q.add([{'kind': 'manual', 'sn': 500, 'title': 'X',
                                 'options': {'mode': 'latest'}}]), (0, 1))
        items = q.list()
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]['options'], {'mode': 'latest'})

    def test_same_sn_different_kind_is_a_different_item(self):
        q = QueueStore()
        self.assertEqual(q.add([{'kind': 'db', 'sn': 7}, {'kind': 'manual', 'sn': 7}]), (2, 0))
        self.assertEqual(sorted(i['id'] for i in q.list()), ['db:7', 'manual:7'])

    def test_string_sn_is_stored_as_int(self):
        q = QueueStore()
        q.add([{'kind': 'db', 'sn': '12345', 'title': 't'}])
        item = q.list()[0]
        self.assertEqual(item['sn'], 12345)
        self.assertEqual(item['id'], 'db:12345')

    def test_title_and_options_preserved(self):
        q = QueueStore()
        q.add([{'kind': 'manual', 'sn': 9, 'title': '某動畫 [3]', 'options': {'resolution': '720'}}])
        item = q.list()[0]
        self.assertEqual(item['title'], '某動畫 [3]')
        self.assertEqual(item['options'], {'resolution': '720'})

    def test_unusable_entries_are_skipped(self):
        q = QueueStore()
        bad = [
            {'kind': 'bogus', 'sn': 1},     # unknown kind
            {'sn': 1},                      # no kind
            {'kind': 'db', 'sn': 'abc'},    # non-numeric sn
            {'kind': 'db'},                 # no sn
            {'kind': 'db', 'sn': 0},        # sn must be positive
            {'kind': 'db', 'sn': -5},
            'db:5',                         # not a dict
            None,
        ]
        self.assertEqual(q.add(bad), (0, 0))
        self.assertEqual(q.list(), [])

    def test_add_none_or_empty(self):
        q = QueueStore()
        self.assertEqual(q.add(None), (0, 0))
        self.assertEqual(q.add([]), (0, 0))

    def test_no_mutation_means_no_file(self):
        q = QueueStore()
        q.add([{'kind': 'bogus', 'sn': 1}])
        q.list()
        self.assertFalse(os.path.exists(self.path))

    def test_list_returns_copies(self):
        q = QueueStore()
        q.add([{'kind': 'db', 'sn': 1, 'title': 'orig'}])
        q.list()[0]['title'] = 'tampered'
        self.assertEqual(q.list()[0]['title'], 'orig')


class RemoveTakeClear(QueueTestCase):
    def setUp(self):
        super().setUp()
        self.q = QueueStore()
        self.q.add([{'kind': 'db', 'sn': n} for n in (1, 2, 3)])

    def test_remove_counts_only_existing(self):
        self.assertEqual(self.q.remove(['db:1', 'db:3', 'db:999']), 2)
        self.assertEqual([i['id'] for i in self.q.list()], ['db:2'])

    def test_remove_empty_or_none(self):
        self.assertEqual(self.q.remove([]), 0)
        self.assertEqual(self.q.remove(None), 0)
        self.assertEqual(len(self.q.list()), 3)

    def test_take_ids_returns_and_removes(self):
        taken = self.q.take(['db:2'])
        self.assertEqual([i['id'] for i in taken], ['db:2'])
        self.assertEqual([i['id'] for i in self.q.list()], ['db:1', 'db:3'])

    def test_take_all(self):
        for arg in (None, []):
            with self.subTest(arg=arg):
                self.q.add([{'kind': 'db', 'sn': n} for n in (1, 2, 3)])
                taken = self.q.take(arg)
                self.assertEqual(len(taken), 3)
                self.assertEqual(self.q.list(), [])
                for item in taken:              # let them finish, or their ids
                    self.q.finish(item['id'])   # would still be running next round

    def test_take_keeps_the_started_item_on_disk(self):
        # a started item must survive a crash, so it stays in the file, flagged
        self.q.take(['db:1'])
        self.assertEqual([(i['id'], bool(i.get('started'))) for i in self.read_file()],
                         [('db:2', False), ('db:3', False), ('db:1', True)])

    def test_clear_returns_count(self):
        self.assertEqual(self.q.clear(), 3)
        self.assertEqual(self.q.list(), [])
        self.assertEqual(self.read_file(), [])
        self.assertEqual(self.q.clear(), 0)


class Persistence(QueueTestCase):
    def test_survives_restart(self):
        q1 = QueueStore()
        q1.add([{'kind': 'db', 'sn': 10, 'title': '甲'}, {'kind': 'manual', 'sn': 20, 'options': {'a': 1}}])
        q2 = QueueStore()  # a new process reading the same file
        self.assertEqual(q2.list(), q1.list())

    def test_file_is_a_json_list_written_utf8(self):
        QueueStore().add([{'kind': 'db', 'sn': 10, 'title': '甲'}])
        data = self.read_file()
        self.assertIsInstance(data, list)
        self.assertEqual(data[0]['title'], '甲')

    def test_no_temp_file_left_behind(self):
        QueueStore().add([{'kind': 'db', 'sn': 10}])
        self.assertEqual(os.listdir(self.data_dir), ['download_queue.json'])

    def test_reads_never_touch_disk_after_first_load(self):
        q = QueueStore()
        q.add([{'kind': 'db', 'sn': 10}])
        self.write_file([{'id': 'db:99', 'kind': 'db', 'sn': 99}])
        self.assertEqual([i['id'] for i in q.list()], ['db:10'])

    def test_corrupt_file_gives_empty_queue_without_raising(self):
        self.write_file('{this is not json', raw=True)
        q = QueueStore()
        self.assertEqual(q.list(), [])
        self.assertEqual(len(LOG.with_status(1)), 1)

    def test_non_list_json_gives_empty_queue(self):
        self.write_file({'id': 'db:1', 'kind': 'db', 'sn': 1})
        self.assertEqual(QueueStore().list(), [])

    def test_invalid_rows_in_file_are_dropped(self):
        self.write_file([
            {'id': 'db:1', 'kind': 'db', 'sn': 1},
            {'id': 'x:2', 'kind': 'x', 'sn': 2},         # bad kind
            {'kind': 'db', 'sn': 3},                      # no id
            {'id': 'db:4', 'kind': 'db', 'sn': 'four'},   # bad sn
            'garbage',
        ])
        self.assertEqual([i['id'] for i in QueueStore().list()], ['db:1'])

    def test_unwritable_location_never_raises(self):
        # data_dir's parent is a FILE -> makedirs fails inside _save_locked
        blocker = os.path.join(make_tmpdir(self), 'blocker')
        with open(blocker, 'w') as f:
            f.write('x')
        with mock.patch.object(config, 'data_dir', os.path.join(blocker, 'data')):
            q = QueueStore()
            self.assertEqual(q.add([{'kind': 'db', 'sn': 1}]), (1, 0))
            self.assertEqual([i['id'] for i in q.list()], ['db:1'])  # still held in memory
        self.assertEqual(len(LOG.with_status(1)), 1)


class StartedItems(QueueTestCase):
    """take() marks items started instead of deleting them, so a shutdown or crash
    mid-run does not lose the ones that never got to run."""

    def setUp(self):
        super().setUp()
        self.q = QueueStore()
        self.q.add([{'kind': 'db', 'sn': n, 'title': 'old'} for n in (1, 2, 3)])

    def ids(self, store=None):
        return [i['id'] for i in (store or self.q).list()]

    def test_started_items_are_hidden_from_list_remove_and_clear(self):
        self.q.take(['db:1'])
        self.assertEqual(self.ids(), ['db:2', 'db:3'])
        self.assertEqual(self.q.running_ids(), ['db:1'])
        self.assertEqual(self.q.remove(['db:1']), 0)
        self.assertEqual(self.q.clear(), 2)          # only the two staged ones
        self.assertEqual(self.q.running_ids(), ['db:1'])

    def test_finish_removes_the_started_item_for_good(self):
        self.q.take(['db:1'])
        self.q.finish('db:1')
        self.assertEqual(self.q.running_ids(), [])
        self.assertEqual([i['id'] for i in self.read_file()], ['db:2', 'db:3'])
        self.assertEqual(self.ids(QueueStore()), ['db:2', 'db:3'])

    def test_restart_puts_unfinished_items_back_as_staged(self):
        self.q.take(['db:1', 'db:2'])
        self.q.finish('db:1')                        # db:2 never finished
        LOG.clear()
        reborn = QueueStore()
        items = reborn.list()
        self.assertEqual([(i['id'], bool(i.get('interrupted'))) for i in items],
                         [('db:2', True), ('db:3', False)])
        self.assertEqual(reborn.running_ids(), [])   # nothing restarts by itself
        self.assertEqual(len(LOG.calls), 1)          # one line saying what happened

    def test_loading_does_not_rewrite_the_file(self):
        self.q.take(['db:1'])
        before = self.read_file()
        QueueStore().list()
        self.assertEqual(self.read_file(), before)

    def test_at_most_one_started_entry_per_id(self):
        self.q.take(['db:1'])
        self.assertEqual(self.q.add([{'kind': 'db', 'sn': 1, 'title': 'again'}]), (1, 0))
        self.assertEqual(self.q.take(['db:1']), [])  # its twin is still running
        self.assertEqual(self.ids(), ['db:2', 'db:3', 'db:1'])
        self.q.finish('db:1')
        self.assertEqual([i['title'] for i in self.q.take(['db:1'])], ['again'])

    def test_unstart_returns_items_to_the_front_of_the_queue(self):
        taken = self.q.take()
        self.q.add([{'kind': 'db', 'sn': 9}])
        self.q.unstart(taken[1:])                    # db:2, db:3 never ran
        self.assertEqual(self.ids(), ['db:2', 'db:3', 'db:9'])
        self.assertEqual(self.q.running_ids(), ['db:1'])
        self.assertEqual(self.ids(QueueStore()), ['db:1', 'db:2', 'db:3', 'db:9'])

    def test_unstart_never_overwrites_an_entry_readded_meanwhile(self):
        taken = self.q.take(['db:1'])
        self.q.add([{'kind': 'db', 'sn': 1, 'title': 'new'}])
        self.q.unstart(taken)
        self.assertEqual([(i['id'], i['title']) for i in self.q.list() if i['sn'] == 1],
                         [('db:1', 'new')])
        self.assertEqual(self.q.running_ids(), [])

    def test_restart_drops_a_started_item_that_has_a_staged_twin(self):
        self.q.take(['db:1'])
        self.q.add([{'kind': 'db', 'sn': 1, 'title': 'new'}])
        reborn = QueueStore()
        self.assertEqual([(i['id'], i['title']) for i in reborn.list() if i['sn'] == 1],
                         [('db:1', 'new')])

    def test_finish_and_unstart_of_unknown_ids_are_harmless(self):
        self.q.finish('db:999')
        self.q.unstart([{'id': 'db:999'}, {}])
        self.assertEqual(self.ids(), ['db:1', 'db:2', 'db:3'])


class Concurrency(QueueTestCase):
    def test_parallel_adds_lose_nothing(self):
        q = QueueStore()
        threads, per = 8, 25

        def worker(t):
            for n in range(per):
                q.add([{'kind': 'db', 'sn': t * 1000 + n + 1}])

        ts = [threading.Thread(target=worker, args=(t,)) for t in range(threads)]
        for t in ts:
            t.start()
        for t in ts:
            t.join()
        self.assertEqual(len(q.list()), threads * per)
        self.assertEqual(len(self.read_file()), threads * per)


class RunItems(unittest.TestCase):
    """queue_store.run_items -- the dispatch loop behind 開始."""

    def setUp(self):
        LOG.clear()
        self.items = [{'id': 'manual:1', 'kind': 'manual', 'sn': 1},
                      {'id': 'db:2', 'kind': 'db', 'sn': 2},
                      {'id': 'db:3', 'kind': 'db', 'sn': 3},
                      {'id': 'db:4', 'kind': 'db', 'sn': 4}]
        self.pending = {i['sn']: {'name': ''} for i in self.items}
        self.ran = []
        self.requeued = []

    def run_with(self, behaviour, limit=0):
        """behaviour: {sn: outcome | BaseException instance}; default OUTCOME_OK."""
        def run_one(item):
            self.ran.append(item['sn'])
            result = behaviour.get(item['sn'], queue_store.OUTCOME_OK)
            if isinstance(result, BaseException):
                raise result
            return result
        return queue_store.run_items(self.items, run_one, self.pending, failure_limit=limit,
                                     requeue=self.requeued.extend)

    def test_system_exit_ends_one_item_not_the_batch(self):
        # __cui always leaves through sys.exit(0); the items after it must still run
        summary = self.run_with({1: SystemExit(0)})
        self.assertEqual(self.ran, [1, 2, 3, 4])
        self.assertEqual(self.pending, {})
        self.assertEqual(summary, {'ran': 4, 'failed': 0, 'requeued': 0})

    def test_exception_is_logged_and_the_batch_continues(self):
        summary = self.run_with({2: RuntimeError('boom')})
        self.assertEqual(self.ran, [1, 2, 3, 4])
        self.assertEqual(self.pending, {})
        self.assertEqual(summary['failed'], 1)
        self.assertEqual(len(LOG.with_status(1)), 1)

    def test_consecutive_failures_stop_the_run_and_requeue_the_rest(self):
        F = queue_store.OUTCOME_FAILED
        summary = self.run_with({1: SystemExit(1), 2: F, 3: F, 4: F}, limit=2)
        self.assertEqual(self.ran, [1, 2])                       # 3 and 4 never issued a request
        self.assertEqual([i['sn'] for i in self.requeued], [3, 4])
        self.assertEqual(self.pending, {})                       # no ghost rows for 3 and 4
        self.assertEqual(summary, {'ran': 2, 'failed': 2, 'requeued': 2})

    def test_a_success_resets_the_streak(self):
        F = queue_store.OUTCOME_FAILED
        self.run_with({1: F, 3: F}, limit=2)                     # fail, ok, fail, ok
        self.assertEqual(self.ran, [1, 2, 3, 4])
        self.assertEqual(self.requeued, [])

    def test_neutral_outcomes_neither_count_nor_reset(self):
        F, N = queue_store.OUTCOME_FAILED, queue_store.OUTCOME_NEUTRAL
        # exit code 0 (item 1) and an explicit neutral (item 3) are both invisible
        self.run_with({1: SystemExit(0), 2: F, 3: N, 4: F}, limit=2)
        self.assertEqual(self.ran, [1, 2, 3, 4])                 # the 2nd failure is the last item
        self.assertEqual(self.requeued, [])
        self.ran.clear()
        self.pending = {i['sn']: {} for i in self.items}
        self.run_with({1: F, 2: N, 3: F}, limit=2)               # neutral did not reset the streak
        self.assertEqual(self.ran, [1, 2, 3])
        self.assertEqual([i['sn'] for i in self.requeued], [4])

    def test_on_done_fires_for_every_item_that_ran_whatever_happened(self):
        done = []
        behaviour = {1: SystemExit(0), 2: RuntimeError('boom'), 3: queue_store.OUTCOME_FAILED}

        def run_one(item):
            result = behaviour.get(item['sn'], queue_store.OUTCOME_OK)
            if isinstance(result, BaseException):
                raise result
            return result
        queue_store.run_items(self.items, run_one, self.pending, on_done=lambda i: done.append(i['sn']))
        self.assertEqual(done, [1, 2, 3, 4])

    def test_items_the_guard_requeues_are_not_reported_done(self):
        done = []
        F = queue_store.OUTCOME_FAILED
        queue_store.run_items(self.items, lambda item: F, self.pending, failure_limit=2,
                              requeue=self.requeued.extend, on_done=lambda i: done.append(i['sn']))
        self.assertEqual(done, [1, 2])
        self.assertEqual([i['sn'] for i in self.requeued], [3, 4])

    def test_a_crash_of_the_loop_itself_hands_back_the_unrun_items(self):
        # KeyboardInterrupt stands in for anything the per-item handlers do not catch
        def run_one(item):
            if item['sn'] == 2:
                raise KeyboardInterrupt()
            return queue_store.OUTCOME_OK
        with self.assertRaises(KeyboardInterrupt):
            queue_store.run_items(self.items, run_one, self.pending, requeue=self.requeued.extend)
        self.assertEqual([i['sn'] for i in self.requeued], [3, 4])
        self.assertEqual(self.pending, {})

    def test_an_item_with_a_bad_sn_does_not_stop_the_batch(self):
        self.items[1] = {'id': 'db:x', 'kind': 'db', 'sn': None}
        ran = []
        queue_store.run_items(self.items, lambda item: ran.append(item['sn']) or queue_store.OUTCOME_OK,
                              self.pending)
        self.assertEqual(ran, [1, None, 3, 4])

    def test_limit_zero_disables_the_guard(self):
        F = queue_store.OUTCOME_FAILED
        self.run_with({1: F, 2: F, 3: F, 4: F}, limit=0)
        self.assertEqual(self.ran, [1, 2, 3, 4])
        self.assertEqual(self.requeued, [])


class ModuleSurface(unittest.TestCase):
    def test_kinds(self):
        self.assertEqual(set(queue_store.KINDS), {'db', 'manual'})


if __name__ == '__main__':
    unittest.main()
