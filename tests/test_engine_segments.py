#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""The segment download path of core.engine: a failed merge, and 取消.

The HTTP layer and ffmpeg are replaced; files go to a scratch directory.
"""

import os
import time
import unittest
from unittest import mock

import tests
from core import config, engine
from core.types import DownloadCancelled, Paths

M3U8 = '#EXTM3U\n#EXT-X-KEY:METHOD=AES-128,URI="https://x/key"\n' + ''.join('media_b1_%d.ts\n' % i for i in range(6))


class Segments(unittest.TestCase):
    def setUp(self):
        self.dir = tests.make_tmpdir(self)
        self.done = []
        self.fetched = []
        with mock.patch.multiple(config, data_dir=self.dir, config_path=os.path.join(self.dir, 'config.json'),
                                 logs_dir=self.dir):
            settings = config.read_settings()
        settings.update({'segment_download_mode': True, 'coolq_notify': False})
        self.cancel = False
        self.a = engine.AnimeDownloader(
            7, settings=settings, ffmpeg='ffmpeg', cookies=mock.Mock(), debug_mode=True,
            paths=Paths(self.dir, os.path.join(self.dir, 'out'), os.path.join(self.dir, 'tmp'), ''),
            on_progress=lambda sn, e: self.done.append(e), logger=lambda *a, **k: None,
            should_cancel=lambda: self.cancel)
        self.a._title, self.a._bangumi_name, self.a._episode = 'S [1]', 'S', '1'
        self.a._m3u8_dict = {'1080': 'https://x/list.m3u8'}

        def request(url, **k):
            self.fetched.append(url)
            if url.endswith('.ts') and self.cancel_at == len([u for u in self.fetched if u.endswith('.ts')]):
                self.cancel = True
            if url.endswith(self.slow):
                time.sleep(0.4)
            return mock.Mock(text=M3U8, content=b'x' * 16)
        self.slow = '(none)'
        self.cancel_at = None
        for name, new in (('__request', request), ('__get_m3u8_dict', lambda: None)):
            setattr(self.a, '_AnimeDownloader' + name, new)

    def ffmpeg(self, code):
        def popen(cmd, **k):
            with open(cmd[-2], 'wb') as f:      # ffmpeg leaves a file behind either way
                f.write(b'0' * 7 * 1024 * 1024)
            p = mock.Mock(returncode=code)
            p.communicate.return_value = (b'', b'Invalid data')
            return p
        return mock.patch.object(engine.subprocess, 'Popen', popen)

    def outputs(self):
        return [f for _, _, files in os.walk(os.path.join(self.dir, 'out')) for f in files]

    def test_good_merge(self):
        with self.ffmpeg(0):
            r = self.a.download('1080')
        self.assertTrue(r.ok)
        self.assertEqual((self.a.video_size, len(self.outputs())), (7, 1))

    def test_failed_merge_is_not_a_finished_download(self):
        with self.ffmpeg(1):
            r = self.a.download('1080')
        self.assertFalse(r.ok)
        self.assertIn('合併失敗', r.error)
        self.assertEqual((self.a.video_size, self.outputs()), (0, []))
        self.assertTrue(self.done[-1].done)

    def broken_site(self, text=M3U8, content=b'x' * 16):
        dumps = []
        request = lambda url, **k: self.fetched.append(url) or mock.Mock(text=text, content=content, status_code=200)
        setattr(self.a, '_AnimeDownloader__request', request)
        with mock.patch.object(engine, 'dump_diag', lambda step, *a, **k: dumps.append(step)), \
                self.assertRaises(SystemExit):
            self.a.download('1080')
        return dumps, len(self.fetched)

    def test_renamed_segments_are_named_as_the_cause(self):
        self.assertEqual(self.broken_site(text=M3U8.replace('media_b1', 'seg')), (['chunklist-segments'], 1))

    def test_an_error_page_instead_of_the_key_stops_before_any_segment(self):
        self.assertEqual(self.broken_site(content=b'File not found.'), (['segment-key'], 2))

    def test_cancel_stops_requesting_segments(self):
        self.cancel_at = 2
        with self.ffmpeg(0), self.assertRaises(DownloadCancelled):
            self.a.download('1080')
        self.assertLess(len([u for u in self.fetched if u.endswith('.ts')]), 6)
        self.assertEqual(self.outputs(), [])

    def test_a_segment_in_flight_leaves_nothing_behind(self):
        # The daemon clears its flag as soon as the download has stopped; a segment
        # finishing after that used to bring the task row back for good.
        self.a._settings['multi_downloading_segment'] = 2
        self.slow, self.cancel_at = '_0.ts', 2
        with self.ffmpeg(0), self.assertRaises(DownloadCancelled):
            self.a.download('1080')
        self.cancel = False
        reported = len(self.done)
        time.sleep(0.6)
        self.assertEqual(len(self.done), reported)
        self.assertEqual([f for _, _, files in os.walk(os.path.join(self.dir, 'tmp')) for f in files], [])

    def low_quality(self, vip, cookies):
        self.a._m3u8_dict = {'360': 'https://x/list.m3u8'}
        self.a._settings.update({'lock_resolution': True, 'min_resolution': 720})
        self.a._vip, self.a._cookies = vip, cookies
        r = self.a.download('1080')
        self.assertEqual((r.ok, r.available, self.fetched), (False, 360, []))
        return r

    def test_low_quality_is_final_only_for_a_vip_session(self):
        r = self.low_quality(True, {'BAHAID': 'x', 'BAHARUNE': 'x'})
        self.assertEqual((r.permanent, r.account_problem), (True, False))
        r = self.low_quality(False, {'nologinuser': 'x'})
        self.assertEqual((r.permanent, r.account_problem), (False, True))
        self.assertIn('登入已失效', r.error)
        r = self.low_quality(False, {'BAHAID': 'x', 'BAHARUNE': 'x'})
        self.assertEqual((r.permanent, r.account_problem), (False, True))
        self.assertIn('不是 VIP', r.error)


if __name__ == '__main__':
    unittest.main()
