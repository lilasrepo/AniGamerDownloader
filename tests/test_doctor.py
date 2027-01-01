#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""網站健檢: does the verdict change when the site does?

The real engine parses canned site responses; only ``__request`` is replaced.
Each test changes one thing on the "site" and states what the operator must see.
"""

import json
import os
import shutil
import subprocess
import sys
import unittest
from unittest import mock

import tests  # noqa: F401  (installs the no-network guard)
from core import engine
from core import logging as core_logging
from core.engine import TryTooManyTimeError
from tests import test_catalog as pages
from tests import test_daemon as td


def _forget_daemon():
    # app.daemon binds its paths at import time; test_daemon may have imported it
    # against a scratch directory that is gone by now (and the other way round).
    import app
    import app.web
    for package, name in ((app, 'daemon'), (app.web, 'server')):
        sys.modules.pop(package.__name__ + '.' + name, None)
        if hasattr(package, name):
            delattr(package, name)


def setUpModule():
    _forget_daemon()
    td.setUpModule()


def tearDownModule():
    td.tearDownModule()
    _forget_daemon()


PAGE = ('<div class="anime_name"><h1>作品 [1]</h1></div><section class="season"><ul>'
        '<li class="playing"><a href="?sn=101">1</a></li><li><a href="?sn=102">2</a></li>'
        '<li><a href="?sn=103">3</a></li></ul></section>')
SINGLE = '<div class="anime_name"><h1>作品 [1]</h1></div>'
SRC = json.dumps({'data': {'srcUseCases': [
    {'deviceType': 1, 'src': {'playlist': 'https://cdn/x/playlist_advance.m3u8?h=1'}}]}})


CHUNKLIST = ('#EXTM3U\n#EXT-X-VERSION:3\n#EXT-X-KEY:METHOD=AES-128,URI="https://cdn/thekey"\n'
             '#EXTINF:1.0,\nmedia_b1_0.ts\n#EXTINF:1.0,\nmedia_b1_1.ts\n#EXT-X-ENDLIST\n')
# what ffmpeg 9.1 printed for one good encrypted segment / for a wrong key
FFMPEG_GOOD = (0, b'  Stream #0:0[0x0]: Video: h264 (High) ([27][0][0][0] / 0x001B), yuv420p, 1920x1080 [SAR 1:1]\n'
                  b'frame=    1 fps=0.0 q=-0.0 Lsize=N/A\n')
FFMPEG_BAD = (183, b'Error opening input: Invalid data found when processing input\n')


def master(*sizes):
    return '#EXTM3U\n' + ''.join('#EXT-X-STREAM-INF:BANDWIDTH=1,RESOLUTION=%s\n%s/chunklist_b1.m3u8\n'
                                 % (s, s) for s in sizes)


REAL_RUN = subprocess.run


class Response:
    def __init__(self, body, status=200, location=None, url=''):
        self.text = body if isinstance(body, str) else ''
        self.content = body.encode('utf-8') if isinstance(body, str) else body
        self.status_code, self.url = status, url
        self.headers = {'Location': location} if location else {}

    def json(self):
        return json.loads(self.text)


class Doctor(unittest.TestCase):
    def setUp(self):
        self.d = td.daemon
        self.d.delete_db_rows([r['sn'] for r in self.d.read_db_all()])
        self.d.settings.update({'ads_time': 0, 'parse_sn_cd': 0, 'min_resolution': 720, 'only_use_vip': False,
                                'use_mobile_api': False})
        self.site = {'animeVideo.php': PAGE, 'getdeviceid.php': '{"deviceid": "d"}',
                     'token.php': '{"vip": true, "time": 1}', 'video_src.php': SRC,
                     'playlist_advance': master('640x360', '1280x720', '1920x1080'),
                     'chunklist': CHUNKLIST, 'thekey': b'k' * 16, '.ts': b'encrypted'}
        # 探索 goes through app.catalog's own anonymous requests.get
        self.public = {'animeList.php': pages.LIST, 'animeVideo.php': pages.video_page(pages.VIDEO),
                       'animeRef.php': Response('', 302, 'https://ani.gamer.com.tw/animeVideo.php?sn=7'),
                       'gamer.com.tw/': pages.HOME}
        self.public_urls = []
        self.ffmpeg = FFMPEG_GOOD
        self.urls = []
        self.work = tests.make_tmpdir(self)
        self.d.settings['temp_dir'] = self.work

        def public_get(url, **k):
            self.assertNotIn('cookies', k)
            self.public_urls.append(url)
            answer = next(v for key, v in self.public.items() if key in url)
            if isinstance(answer, BaseException):
                raise answer
            return answer if isinstance(answer, Response) else Response(answer, url=url)

        def request(_self, url, *a, **k):
            self.urls.append(url)
            for key, answer in self.site.items():
                if key in url:
                    if isinstance(answer, BaseException):
                        raise answer
                    return answer if isinstance(answer, Response) else Response(answer)
            return Response('')
        logs = tests.make_tmpdir(self)
        for p in (mock.patch.object(engine.AnimeDownloader, '_AnimeDownloader__request', request),
                  mock.patch.object(core_logging, '_default_logs_dir', lambda: logs),
                  mock.patch.object(self.d, '_ffmpeg_path', 'ffmpeg'),   # CI has no ffmpeg to find
                  mock.patch.object(engine.subprocess, 'run', lambda *a, **k: mock.Mock(
                      returncode=self.ffmpeg[0], stderr=self.ffmpeg[1])),
                  mock.patch.object(self.d.catalog, 'MIN_INTERVAL', 0),
                  mock.patch.object(self.d.catalog.requests, 'get', public_get)):
            p.start()
            self.addCleanup(p.stop)

    def known(self, *sns, resolution=1080, name='作品'):
        """Rows the db already has; the first one was downloaded."""
        rows = [{'sn': sn, 'anime_name': name, 'episode': str(sn - 100), 'title': name,
                 'status': int(i == 0), 'resolution': resolution if i == 0 else 0}
                for i, sn in enumerate(sns)]
        p = mock.patch.object(self.d, 'read_db_all', lambda: rows)
        p.start()
        self.addCleanup(p.stop)
        return rows

    def check(self, verdict, broken=None, dump=None, sn=101):
        r = self.d.doctor(sn)
        self.assertEqual((r['verdict'], r['first_broken'], r['ok']), (verdict, broken, verdict == 'ok'), r)
        if dump is not None:
            with open(r['diag'], encoding='utf-8') as f:
                self.assertIn(dump, f.read())
        return r

    def test_healthy(self):
        self.known(101, 102, 103)
        r = self.check('ok')
        self.assertEqual((len(self.urls), len(self.public_urls)), (14, 4))  # the 18 the button announces
        self.assertEqual([s['ok'] for s in r['steps']], [True] * 7)
        self.assertEqual(os.listdir(self.work), [])
        self.assertFalse(os.path.exists(self.d.catalog.CACHE_PATH))

    def test_renamed_episode_list(self):
        self.known(101, 102, 103)
        self.site['animeVideo.php'] = PAGE.replace('class="season"', 'class="season-v2"')
        self.check('site', 'episode-list', dump='season-v2')
        self.assertEqual(len(self.urls), 1)    # no account traffic once it is known broken

    def test_episode_links_changed(self):
        self.known(101, 102, 103)
        self.site['animeVideo.php'] = PAGE.replace('?sn=', '/watch/')
        self.check('site', 'episode-list', dump='/watch/')

    def test_wrong_episode_number(self):
        self.known(101, 102, 103)
        self.site['animeVideo.php'] = PAGE.replace('>1</a>', '><b>Ep</b>1</a>')
        self.check('site', 'episode-list')

    def test_title_markup_changed(self):
        self.site['animeVideo.php'] = PAGE.replace('作品 [1]', '作品 <span>[1]</span>')
        self.check('site', 'title-parse', dump='<span>')

    def test_single_episode_without_a_baseline_is_not_called_healthy(self):
        self.site['animeVideo.php'] = SINGLE
        self.check('unknown')

    def test_degraded_session_is_an_account_problem(self):
        self.known(101, 102, 103)
        self.site.update({'token.php': '{"vip": false, "time": 1}', 'playlist_advance': master('640x360')})
        self.check('account')

    def test_vip_losing_the_recorded_quality_is_a_site_change(self):
        self.known(101, 102, 103)
        self.site['playlist_advance'] = master('1280x720')
        self.check('site', 'resolution')

    def test_old_title_at_its_recorded_quality_is_healthy(self):
        self.known(101, 102, 103, resolution=720)
        self.site['playlist_advance'] = master('1280x720')
        self.check('ok')

    def test_low_quality_without_a_record_cannot_be_judged(self):
        self.site['playlist_advance'] = master('640x360')
        self.check('unknown')

    def test_removed_endpoints_leave_the_raw_response(self):
        for url, code in (('getdeviceid.php', 'getdeviceid'), ('token.php?adID', 'token'),
                          ('token.php?sn', 'token-noad'), ('video_src.php', 'm3u8-json'),
                          ('playlist_advance', 'playlist')):
            with self.subTest(url):
                good = dict(self.site)
                self.site = {url: Response('File not found.', 404), **{k: v for k, v in good.items() if k != url}}
                r = self.check('site', code, dump='File not found.')
                self.assertIn('404', r['steps'][-1]['detail'])
                self.site = good

    def test_refusal_or_outage_is_not_a_site_change(self):
        for url, code in (('animeVideo.php', 'title-parse'), ('token.php', 'token')):
            for status in (403, 429, 503):
                with self.subTest(url=url, status=status):
                    good = dict(self.site)
                    self.site[url] = Response('<html>busy</html>', status)
                    self.check('unknown', code)
                    self.site = good

    def test_connection_failure_is_unknown(self):
        for url in ('animeVideo.php', 'video_src.php'):
            with self.subTest(url):
                good = dict(self.site)
                self.site[url] = TryTooManyTimeError('offline')
                self.check('unknown')
                self.site = good

    def test_segment_stage(self):
        for name, change, code, dump in (
                ('no key', {'chunklist': CHUNKLIST.replace('AES-128', 'SAMPLE-AES')}, 'chunklist-aeskey', 'SAMPLE-AES'),
                ('renamed', {'chunklist': CHUNKLIST.replace('media_b1', 'seg')}, 'chunklist-segments', 'seg_0.ts'),
                ('key page', {'thekey': Response('File not found.', 404)}, 'segment-key', 'File not found.'),
                ('segment gone', {'.ts': Response('File not found.', 404)}, 'segment', 'File not found.')):
            with self.subTest(name):
                good = dict(self.site)
                self.site.update(change)
                self.check('site', code, dump=dump)
                self.site = good
        self.assertEqual(self.public_urls, [])   # a broken download chain sends nothing more

    def test_segment_that_does_not_decode(self):
        self.ffmpeg = FFMPEG_BAD
        self.check('site', 'segment-decode', dump='Invalid data')
        self.assertEqual(os.listdir(self.work), [])

    def test_cdn_refusal_is_unknown(self):
        self.site['.ts'] = Response('denied', 403)
        self.check('unknown', 'segment')

    def test_explore_pages(self):
        for name, url, page, code in (
                ('schedule gone', 'gamer.com.tw/', '<html></html>', 'catalog-schedule'),
                ('schedule links', 'gamer.com.tw/', pages.HOME.replace('animeVideo.php', 'watch.php'), 'catalog-schedule'),
                ('schedule names', 'gamer.com.tw/', pages.HOME.replace('text-anime-name', 'n'), 'catalog-schedule'),
                ('cards gone', 'animeList.php', pages.LIST.replace('theme-list-main', 'card'), 'catalog-list'),
                ('views gone', 'animeList.php', pages.LIST.replace('show-view-number', 'v'), 'catalog-list'),
                ('paging gone', 'animeList.php', pages.LIST.replace('page=', 'p='), 'catalog-list'),
                ('json-ld gone', 'animeVideo.php', '<html></html>', 'catalog-meta'),
                ('no redirect', 'animeRef.php', Response('<html></html>'), 'catalog-ref')):
            with self.subTest(name):
                good = dict(self.public)
                self.public[url] = page
                r = self.check('site', code, dump='')
                self.assertIn('下載功能正常', r['verdict_text'])
                self.public = good

    def test_explore_stops_asking_when_refused(self):
        for answer, code in ((Response('busy', 503), 'catalog-schedule'),
                             (self.d.catalog.requests.ConnectionError('offline'), None)):
            with self.subTest(code):
                self.public['gamer.com.tw/'], self.public_urls[:] = answer, []
                self.check('unknown', code)
                self.assertEqual(len(self.public_urls), 1)

    @unittest.skipUnless(shutil.which('ffmpeg'), 'needs ffmpeg')
    def test_real_ffmpeg_tells_a_good_key_from_a_wrong_one(self):
        src = tests.make_tmpdir(self)
        key = bytes(range(16))
        with open(os.path.join(src, 'k'), 'wb') as f:
            f.write(key)
        with open(os.path.join(src, 'info'), 'w') as f:
            f.write('https://cdn/thekey\nk\n')
        made = subprocess.Popen(
            ['ffmpeg', '-v', 'error', '-f', 'lavfi', '-i', 'testsrc=s=320x180:r=10:d=2', '-pix_fmt', 'yuv420p',
             '-g', '10', '-hls_time', '1', '-hls_key_info_file', 'info', '-hls_segment_filename', 'media_b1_%d.ts',
             '-hls_list_size', '0', 'list.m3u8'], cwd=src)
        self.assertEqual(made.wait(30), 0)
        with open(os.path.join(src, 'list.m3u8'), encoding='utf-8') as f:
            self.site['chunklist'] = f.read()
        with open(os.path.join(src, 'media_b1_0.ts'), 'rb') as f:
            self.site['.ts'] = f.read()
        self.site['thekey'] = key
        with mock.patch.object(engine.subprocess, 'run', REAL_RUN):
            r = self.check('ok')
            self.assertIn('320x180', str(r['steps']))
            self.site['thekey'] = b'\0' * 16
            self.check('site', 'segment-decode')

    def test_token_error_shows_the_site_message(self):
        self.site['token.php'] = '{"error": {"code": 1011, "message": "年齡限制"}}'
        r = self.check('account', 'token-error', dump='年齡限制')
        self.assertIn('年齡限制', r['steps'][-1]['detail'])

    def test_only_use_vip(self):
        self.d.settings['only_use_vip'] = True
        self.addCleanup(self.d.settings.update, {'only_use_vip': False})
        self.site['token.php'] = '{"vip": false, "time": 1}'
        self.check('account')

    def test_default_sn_prefers_quality_then_known_episodes(self):
        rows = (self.known(201, 202, 203, resolution=720, name='舊作')
                + self.known(301, name='單集') + self.known(101, 102))
        with mock.patch.object(self.d, 'read_db_all', lambda: rows):
            self.assertEqual(self.check('ok', sn=None)['sn'], 101)

    def test_nothing_to_check(self):
        with mock.patch.object(self.d.Config, 'read_sn_list', lambda: {}):
            self.assertIn('error', self.check('unknown', sn=None))
        self.assertEqual(self.urls, [])


if __name__ == '__main__':
    unittest.main()
