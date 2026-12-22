#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""app.daemon + app.web.server against a throwaway data/ directory.

Both modules read the config at import time, so ``core.config`` is pointed at a
scratch directory first. The site is never contacted: ``build_anime`` is replaced.
"""

import logging
import os
import threading
import time
import unittest
from unittest import mock

import tests
from core import config
from core.types import DownloadCancelled, DownloadResult, ProgressEvent

daemon = server = None


def setUpModule():
    global daemon, server
    root = tests.make_tmpdir(_Cleanup)
    data = os.path.join(root, 'data')
    os.makedirs(os.path.join(data, 'logs'))
    paths = {'working_dir': root, 'data_dir': data, 'logs_dir': os.path.join(data, 'logs'),
             'config_path': os.path.join(data, 'config.json'),
             'sn_list_path': os.path.join(data, 'sn_list.txt'),
             'cookie_path': os.path.join(data, 'cookie.txt')}
    p = mock.patch.multiple(config, **paths)
    p.start()
    _Cleanup.stack.append(p.stop)
    from app import daemon as d
    from app.web import server as s
    if not d.db_path.startswith(root):
        raise AssertionError('app.daemon was imported against the real data dir: ' + d.db_path)
    daemon, server = d, s
    d.init_db()


class _Cleanup:
    stack = []

    @classmethod
    def addCleanup(cls, fn):
        cls.stack.append(fn)


def tearDownModule():
    for h in list(server.logger.handlers):
        server.logger.removeHandler(h)
        server.app.logger.removeHandler(h)
        h.close()
    while _Cleanup.stack:
        _Cleanup.stack.pop()()


class FakeAnime:
    """Stands in for AnimeDownloader: ``run`` decides what download() does."""

    def __init__(self, sn, run=None, episodes=None):
        self.sn, self.run, self.episodes = sn, run, episodes or {}
        self.video_size = 0
        self.video_resolution = 1080
        self.local_video_path = ''
        self.upload_succeed_flag = False

    def get_sn(self): return self.sn
    def get_title(self): return 'T%s' % self.sn
    def get_bangumi_name(self): return 'S'
    def get_episode(self): return str(self.sn)
    def get_episode_list(self): return self.episodes

    def download(self, *a, **k):
        return self.run(self) if self.run else self.ok()

    def ok(self):
        self.video_size, self.local_video_path = 100, 'x.mp4'
        return DownloadResult('x.mp4', 100, 1080, True)


class DaemonCase(unittest.TestCase):
    def setUp(self):
        daemon.settings.update({'auto_pause_after_failures': 5, 'download_cd': 0, 'min_free_space_gb': 0,
                                'desktop_notify': 'off', 'upload_to_server': False, 'multi-thread': 1})
        st = daemon.state
        st.clear_pause()
        st.queue.clear()
        st.processing_queue.clear()
        st.pending_tasks.clear()
        st.tasks_progress_rate.clear()
        st._cancel.clear()
        st.history.clear()
        daemon.delete_db_rows([r['sn'] for r in daemon.read_db_all()])
        self.requests = []

    def site(self, make):
        """Replace build_anime; every call is one parse against the site."""
        def build(sn, parent=None):
            self.requests.append(sn)
            anime = make(sn)
            return {'anime': anime, 'failed': anime is None, 'error': '' if anime else 'broken'}
        p = mock.patch.object(daemon, 'build_anime', build)
        p.start()
        self.addCleanup(p.stop)

    def run_workers(self, sns):
        threads = []
        for sn in sns:
            daemon.insert_db(FakeAnime(sn))
            daemon.state.queue[sn] = {'tag': '', 'rename': ''}
            daemon.state.processing_queue.append(sn)
            daemon.state.pending_tasks[sn] = {'name': 'S', 'episode': str(sn)}
            threads.append(threading.Thread(target=daemon.worker, args=(sn, daemon.state.queue[sn])))
        for t in threads:
            t.start()
        for t in threads:
            t.join(20)
            self.assertFalse(t.is_alive())

    def outcomes(self):
        return [(i['sn'], i['outcome']) for i in daemon.state.history.list()]

    def assert_idle(self):
        st = daemon.state
        self.assertEqual((st.queue, st.processing_queue, st.pending_tasks, st.thread_limiter._held),
                         ({}, [], {}, 0))


class PauseGuard(DaemonCase):
    def test_queued_workers_stop_once_the_guard_trips(self):
        self.site(lambda sn: None)
        self.run_workers(range(1, 21))
        self.assertEqual(len(self.requests), 5)
        self.assertEqual(daemon.state.pause_reason, 'failures')
        self.assert_idle()
        self.assertEqual({r['status'] for r in daemon.read_db_all()}, {0})   # nothing lost

    def test_failed_downloads_trip_it_too(self):
        def boom(a):
            raise RuntimeError('no segments')
        self.site(lambda sn: FakeAnime(sn, boom))
        self.run_workers(range(1, 11))
        self.assertEqual(len(self.requests), 5)
        self.assertEqual(daemon.state.history.list()[0]['reason'], 'no segments')

    def test_success_lets_everything_run(self):
        self.site(FakeAnime)
        self.run_workers(range(1, 9))
        self.assertEqual(len(self.requests), 8)
        self.assertEqual({r['status'] for r in daemon.read_db_all()}, {1})
        self.assert_idle()

    def test_new_episode_parse_failures_count_during_a_scan(self):
        self.site(lambda sn: FakeAnime(1, episodes={str(i): 900 + i for i in range(30)}) if sn == 1 else None)
        with mock.patch.object(daemon, 'sn_dict', {1: {'mode': 'all', 'tag': '', 'rename': ''}}):
            daemon.check_tasks()
        self.assertEqual(len(self.requests), 1 + 5)
        self.assertTrue(daemon.state.batch_download_paused)


class DiskSpace(DaemonCase):
    def setUp(self):
        super().setUp()
        daemon.settings['min_free_space_gb'] = 5
        p = mock.patch.object(daemon.shutil, 'disk_usage', return_value=mock.Mock(free=2 * 1024 ** 3))
        p.start()
        self.addCleanup(p.stop)

    def test_batch_pauses_without_a_request(self):
        self.site(FakeAnime)
        self.run_workers([1, 2, 3])
        self.assertEqual(self.requests, [])
        self.assertEqual(daemon.state.pause_reason, 'disk')
        self.assertIn('2.0 GB', daemon.state.pause_detail)

    def test_redownload_is_blocked_and_zero_disables(self):
        self.site(FakeAnime)
        self.assertEqual(daemon.redownload(1), 'blocked')
        daemon.settings['min_free_space_gb'] = 0
        self.assertEqual(daemon.redownload(1), 'ok')


class LoginExpired(DaemonCase):
    def setUp(self):
        super().setUp()
        self.site(lambda sn: FakeAnime(sn, lambda a: DownloadResult('', 0, 0, False, 'guest', account_problem=True)))

    def assert_paused_after(self, requests):
        self.assertEqual(self.requests, requests)
        self.assertEqual((daemon.state.pause_reason, daemon.state.pause_detail), ('account', 'guest'))
        self.assertEqual(self.outcomes(), [(sn, 'failed') for sn in requests])

    def test_batch_stops_and_every_row_stays_pending(self):
        self.run_workers([1])
        self.assert_paused_after([1])
        self.run_workers([2, 3])
        self.assert_paused_after([1])
        self.assertEqual({r['sn']: r['status'] for r in daemon.read_db_all()}, {1: 0, 2: 0, 3: 0})
        self.assertEqual(daemon.state.consecutive_failures, 0)
        self.assert_idle()

    def test_queue_goes_back_to_staged(self):
        daemon.state.pause('startup')
        daemon.insert_db(FakeAnime(1))
        store = server.queue_store.store
        store.clear()
        self.addCleanup(store.clear)
        for kind in ('db', 'manual'):
            self.requests.clear()
            daemon.state.history.clear()
            store.add([{'kind': kind, 'sn': sn, 'title': 'T', 'options': {'mode': 'single', 'resolution': '1080'}}
                       for sn in (1, 2)])
            server._dispatch_queue_items(store.take(None))
            deadline = time.time() + 10
            while len(store.list()) < 2 and time.time() < deadline:
                time.sleep(0.05)
            self.assertEqual([i['sn'] for i in store.list()], [1, 2])
            self.assert_paused_after([1])
            store.clear()
        self.assertEqual(daemon.read_db(1)['status'], 0)
        self.assert_idle()

    def test_one_off_all_stops_at_the_first_episode(self):
        episodes = {str(i): i for i in range(1, 5)}
        self.site(lambda sn: FakeAnime(sn, lambda a: DownloadResult('', 0, 0, False, 'guest', account_problem=True),
                                       episodes))
        with self.assertRaises(SystemExit):
            server.cui(1, '1080', 'all', 1, [], realtime_show=False, standalone=False)
        self.assertEqual(len(self.outcomes()), 1)
        self.assertEqual(daemon.state.pause_reason, 'account')


class Cancel(DaemonCase):
    def test_running_download(self):
        def run(a):
            daemon.state.on_progress(a.sn, ProgressEvent(rate=1, filename='f', status='s'))
            self.assertEqual(daemon.cancel_task(a.sn), 'stopping')
            raise DownloadCancelled()
        self.site(lambda sn: FakeAnime(sn, run if sn == 1 else None))
        self.run_workers([1, 2])
        self.assertEqual({r['sn']: r['status'] for r in daemon.read_db_all()}, {1: 2, 2: 1})
        self.assertEqual(sorted(self.outcomes()), [(1, 'cancelled'), (2, 'ok')])
        self.assertEqual(daemon.state.consecutive_failures, 0)
        self.assertEqual((daemon.state.tasks_progress_rate, daemon.state.cancelling()), ({}, []))
        self.assert_idle()

    def test_waiting_download_never_reaches_the_site(self):
        def run(a):
            self.assertEqual(daemon.cancel_task(2), 'removed')
            return a.ok()
        self.site(lambda sn: FakeAnime(sn, run if sn == 1 else None))
        daemon.state.thread_limiter.acquire()   # hold both, then let worker 1 go first
        first = threading.Timer(0.2, daemon.state.thread_limiter.release)
        first.start()
        self.run_workers([1, 2])
        self.assertEqual(self.requests, [1])
        self.assertEqual(sorted(self.outcomes()), [(1, 'ok'), (2, 'cancelled')])

    def test_finished_row_keeps_its_state(self):
        daemon.insert_db(FakeAnime(1))
        done = FakeAnime(1)
        done.ok()
        daemon.update_db(done)

        def run(a):
            daemon.state.on_progress(1, ProgressEvent(rate=1, filename='f', status='s'))
            daemon.cancel_task(1)
            raise DownloadCancelled()
        self.site(lambda sn: FakeAnime(sn, run))
        self.assertEqual(daemon.redownload(1), 'neutral')
        self.assertEqual(daemon.read_db(1)['status'], 1)

    def test_unknown_task(self):
        self.assertIsNone(daemon.cancel_task(99))


class OneOffAll(DaemonCase):
    def run_all(self, sn):
        with self.assertRaises(SystemExit):
            server.cui(sn, '1080', 'all', 1, [], realtime_show=False, standalone=False)

    def test_cancelling_the_whole_task_stops_every_episode(self):
        eps = {str(i): i for i in range(1, 11)}

        def run(a):
            daemon.cancel_task(1)   # the waiting row of the task, not this episode
            raise DownloadCancelled()
        self.site(lambda sn: FakeAnime(sn, run, eps))
        daemon.state.pending_tasks[1] = {'name': 'S', 'episode': ''}
        self.run_all(1)
        self.assertEqual(len(self.requests), 2)     # the series page + one episode
        self.assertEqual(self.outcomes(), [(1, 'cancelled')])
        self.assertEqual(daemon.state.thread_limiter._held, 0)

    def test_failures_stop_it_at_the_limit(self):
        eps = {str(i): i for i in range(1, 11)}
        first = []
        self.site(lambda sn: None if first else (first.append(1) or FakeAnime(sn, episodes=eps)))
        self.run_all(1)
        self.assertEqual(len(self.requests), 1 + 5)


class LocateFfmpeg(DaemonCase):
    def test_a_failed_lookup_is_not_remembered(self):
        missing = mock.Mock()
        missing.stdout.readlines.return_value = []
        local = os.path.join(daemon.working_dir, 'ffmpeg.exe' if os.name == 'nt' else 'ffmpeg')
        with mock.patch.object(daemon, '_ffmpeg_path', None), \
                mock.patch.object(daemon.subprocess, 'Popen', return_value=missing):
            for _ in range(2):
                with self.assertRaises(FileNotFoundError):
                    daemon.locate_ffmpeg()
            open(local, 'wb').close()
            self.addCleanup(os.remove, local)
            self.assertEqual(daemon.locate_ffmpeg(), local)


class ChildLog(unittest.TestCase):
    def test_only_an_oversized_log_is_rotated(self):
        from shells import desktop
        path = os.path.join(tests.make_tmpdir(self), 'desktop-child.log')
        desktop._rotate_child_log(path)     # missing file: no error
        for size, rotated in ((10, False), (desktop.CHILD_LOG_MAX + 1, True)):
            with open(path, 'wb') as f:
                f.write(b'x' * size)
            desktop._rotate_child_log(path)
            self.assertEqual(os.path.exists(path + '.1'), rotated)
            self.assertEqual(os.path.exists(path), not rotated)


class WebRoutes(DaemonCase):
    def setUp(self):
        super().setUp()
        self.http = server.app.test_client()
        self.h = {'Host': '127.0.0.1:5000'}

    def test_empty_cookie_is_refused_unless_clearing(self):
        self.http.post('/cookie', data='BAHAID=abcdef; BAHARUNE=ghijkl', headers=self.h)
        self.assertEqual(self.http.post('/cookie', data='  ', headers=self.h).status_code, 400)
        self.assertTrue(self.http.get('/data/cookie', headers=self.h).get_json()['masked'])
        self.assertEqual(self.http.post('/cookie?clear=1', data='', headers=self.h).status_code, 200)
        self.assertEqual(self.http.get('/data/cookie', headers=self.h).get_json()['masked'], '')

    def test_concurrency_change_reaches_the_live_limiter(self):
        form = self.http.get('/data/config.json', headers=self.h).get_json()
        form['multi-thread'] = 3
        self.assertEqual(self.http.post('/uploadConfig', json=form, headers=self.h).status_code, 200)
        for _ in range(3):
            daemon.state.thread_limiter.acquire()   # would block here on the old size
        for _ in range(3):
            daemon.state.thread_limiter.release()
        daemon.state.thread_limiter.resize(1)

    def test_start_is_refused_when_the_disk_is_full(self):
        with mock.patch.object(daemon, 'disk_space_problem', return_value='full'):
            r = self.http.post('/queue/start', json={}, headers=self.h)
        self.assertEqual((r.status_code, r.get_json()['error'][:4]), (409, 'full'))

    def test_history_and_cancel_routes(self):
        daemon.record_outcome(7, 'failed', 'T7', 'why')
        item = self.http.get('/data/history', headers=self.h).get_json()['items'][0]
        self.assertEqual((item['title'], item['reason'], item['retry']['kind']), ('T7', 'why', 'db'))
        self.assertEqual(self.http.post('/task/cancel', json={'sn': 7}, headers=self.h).status_code, 409)
        self.assertEqual(self.http.post('/task/cancel', json={}, headers=self.h).status_code, 409)

    def test_theme_is_rendered_into_the_page(self):
        daemon.settings['theme'] = 'dark'
        self.assertIn('data-theme="dark"', self.http.get('/', headers=self.h).get_data(as_text=True))


if __name__ == '__main__':
    logging.disable(logging.CRITICAL)
    unittest.main()
