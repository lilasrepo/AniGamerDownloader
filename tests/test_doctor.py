#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""網站健檢: does the verdict change when the site does?

The real engine parses canned site responses; only ``__request`` is replaced.
Each test changes one thing on the "site" and states what the operator must see.
"""

import json
import sys
import unittest
from unittest import mock

import tests  # noqa: F401  (installs the no-network guard)
from core import engine
from core import logging as core_logging
from core.engine import TryTooManyTimeError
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


def master(*sizes):
    return '#EXTM3U\n' + ''.join('#EXT-X-STREAM-INF:BANDWIDTH=1,RESOLUTION=%s\n%s/chunklist_b1.m3u8\n'
                                 % (s, s) for s in sizes)


class Response:
    headers = {}

    def __init__(self, body, status=200):
        self.text, self.content, self.status_code = body, body.encode('utf-8'), status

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
                     'playlist_advance': master('640x360', '1280x720', '1920x1080')}
        self.urls = []

        def request(_self, url, *a, **k):
            self.urls.append(url)
            for key, answer in self.site.items():
                if key in url:
                    if isinstance(answer, Exception):
                        raise answer
                    return answer if isinstance(answer, Response) else Response(answer)
            return Response('')
        logs = tests.make_tmpdir(self)
        for p in (mock.patch.object(engine.AnimeDownloader, '_AnimeDownloader__request', request),
                  mock.patch.object(core_logging, '_default_logs_dir', lambda: logs)):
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
        self.check('ok')
        self.assertEqual(len(self.urls), 11)   # the number the button tells the operator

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
