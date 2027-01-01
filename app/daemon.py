#!/usr/bin/env python3
# -*- coding: utf-8 -*-
# @Author  : Miyouzi (original aniGamerPlus.py); refactored into app by local fork
"""The download daemon + CLI body, built on :mod:`core` + :class:`app.state.AppState`.

Moved from ``src/aniGamerPlus.py`` (build_anime / read/insert/update db wrappers /
redownload / worker / check_tasks / __download_only / __get_info_only /
__get_danmu_only / __cui / download_cd_counter /
acquire_single_instance / run_daemon / version-check / signal handlers).

Inverted seams vs the original module:

* The six runtime globals (``tasks_progress_rate`` / ``pending_tasks`` /
  ``batch_download_paused`` / ``daemon_running`` / ``shutting_down`` /
  ``force_check_now``) and the queue/limiter globals now live on ONE shared
  :class:`AppState` instance (``state``). The daemon and the web layer read/write
  the SAME ``state`` object.
* Engine instances are built via :func:`build_anime` -> ``core.AnimeDownloader``
  with DI (settings / paths / ffmpeg / cookies / on_progress / logger). The
  ``on_progress`` callback is ``state.on_progress`` (writes
  ``state.tasks_progress_rate``), replacing the engine's old direct writes.
* DB CRUD delegates to :mod:`core.db` (db_path injected).
* Cookie read/test delegates to a shared :class:`core.cookies.CookieStore`.

``gevent.monkey.patch_all()`` is NOT done here — it stays at the shell/entry
layer (``shells/desktop.py``, ``cli.py``) BEFORE this module is imported, so
the engine's threading/socket calls run patched under the daemon and unpatched
under the CLI.
"""

import os
import sys
import time
import re
import traceback
import argparse
import signal
import threading
import subprocess
import platform
import shutil
import socket

import pip_system_certs.wrapt_requests  # noqa: F401
import requests

from core import config as Config
from core.engine import AnimeDownloader, TryTooManyTimeError
from core.cookies import CookieStore
from core.danmu import Danmu
from core.types import DownloadCancelled, Paths
from core.logging import err_print, get_last_diag, get_last_diag_http, reset_last_diag
from core import db as _db
from core.queue_store import OUTCOME_OK, OUTCOME_FAILED, OUTCOME_NEUTRAL, OUTCOME_BLOCKED
from app import catalog, notify
from app.state import AppState

# ---------------------------------------------------------------------------
# Shared module state. ONE AppState is shared between this daemon and the web
# app (app.web.server imports `state` from here). Built from the live settings.
# ---------------------------------------------------------------------------
settings = Config.read_settings()
working_dir = settings['working_dir']
db_path = os.path.join(working_dir, 'data', 'aniGamer.db')
cookie_path = Config.cookie_path
cookies = CookieStore(cookie_path, logger=err_print)

state = AppState(multi_thread=settings['multi-thread'], multi_upload=settings['multi_upload'])

sn_dict = Config.read_sn_list()
danmu = settings['danmu']

SINGLE_INSTANCE_PORT = 47763   # fixed loopback port used by the single-instance lock
_single_instance_socket = None  # held after binding until process exit (avoids GC)
thread_tasks = []
_ffmpeg_path = None     # resolved ffmpeg executable path (lazy, injected into the engine)


def port_is_available(port):
    # Check whether a port is available (not in use); returns True if available
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    result = sock.connect_ex(('127.0.0.1', port))
    sock.close()
    return result != 0


def locate_ffmpeg():
    # ffmpeg location (originally in Anime.download, moved to the app/shell layer after the refactor).
    # PATH takes priority, otherwise look for a sibling exe next to working_dir. If neither exists, raise FileNotFoundError.
    # The result is cached at module level in _ffmpeg_path and injected into each AnimeDownloader instance.
    global _ffmpeg_path
    if _ffmpeg_path:
        return _ffmpeg_path
    check_ffmpeg = subprocess.Popen('ffmpeg -h', shell=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                    creationflags=(0x08000000 if os.name == 'nt' else 0))
    if check_ffmpeg.stdout.readlines():  # check whether ffmpeg is on the system path
        _ffmpeg_path = 'ffmpeg'
    else:
        local = os.path.join(working_dir, 'ffmpeg.exe' if 'Windows' in platform.system() else 'ffmpeg')
        if not os.path.exists(local):
            err_print(0, '本項目依賴於ffmpeg, 但ffmpeg未找到', status=1, no_sn=True)
            raise FileNotFoundError  # nothing is cached, so the next task looks again
        _ffmpeg_path = local
    return _ffmpeg_path


def _build_paths():
    return Paths(
        working_dir=settings['working_dir'],
        bangumi_dir=settings['bangumi_dir'],
        temp_dir=settings['temp_dir'],
        danmu_template=Config.get_danmu_template(),
    )


def _persist_ads_time(engine_settings):
    # The engine's settings_writer. It hands over its whole settings dict after
    # measuring the ad wait; persist ONLY the key it measured. Writing the dict
    # back whole reverted whatever the operator had saved in the UI since this
    # process read its settings (always, while the batch is paused) and stored a
    # missing download dir as ''. A failed write must not abort the download.
    key = 'mobile_ads_time' if engine_settings.get('use_mobile_api') else 'ads_time'
    try:
        Config.update_settings_keys({key: engine_settings[key]})
    except Exception as e:
        err_print(0, '設定', '廣告時間寫入設定檔失敗, 略過: ' + str(e), no_sn=True, status=1)


def apply_settings(new_settings):
    # The one place that swaps in freshly read settings, so a change to the
    # concurrency cap reaches the live limiter instead of waiting for a restart.
    global settings, danmu
    settings = new_settings
    danmu = settings['danmu']
    if hasattr(state.thread_limiter, 'resize'):  # the one-shot CLI installs a plain Semaphore
        state.thread_limiter.resize(settings['multi-thread'])


# ---------------------------------------------------------------------------
# Task outcomes: history + notifications + cancel. Recording is a no-op under
# the one-shot CLI (state.history is None there).
# ---------------------------------------------------------------------------
def _title_of(sn, fallback=''):
    if fallback:
        return fallback
    try:
        return read_db(int(sn))['title']
    except Exception:
        return 'sn ' + str(sn)


def record_outcome(sn, outcome, title='', reason='', retry=None):
    """History entry + toast for one ended task. Never raises."""
    if state.history is None:
        return
    try:
        title = _title_of(sn, title)
        state.history.add(sn, title, outcome, reason, retry)
        if outcome == 'ok':
            notify.send(settings['desktop_notify'], 'done', '下載完成', title)
        elif outcome == 'failed':
            notify.send(settings['desktop_notify'], 'problem', '下載失敗', title + '\n' + reason)
    except Exception as e:
        err_print(sn, '最近結果', '記錄失敗: ' + str(e), status=1)


def _hold_back_cancelled_row(sn):
    # A cancelled episode must not come back with the next scan: a row that is
    # still pending becomes 已跳過 (重置 undoes it). A finished row is left alone.
    try:
        if read_db(int(sn))['status'] == _db.STATUS_PENDING:
            mark_db_skipped(sn)
    except IndexError:
        pass


def cancel_task(sn):
    """取消 on the dashboard. Returns 'stopping', 'removed', or None when it is not running."""
    sn = int(sn)
    if sn in state.tasks_progress_rate:
        state.request_cancel(sn)
        return 'stopping'
    entry = state.pending_tasks.pop(sn, None)
    if entry is None:
        return None
    # set the flag first: whoever holds the task looks at it before starting
    state.request_cancel(sn, recorded=True)
    _hold_back_cancelled_row(sn)
    title = entry.get('name') or ''
    if title and entry.get('episode'):
        title += ' [' + str(entry['episode']) + ']'
    record_outcome(sn, 'cancelled', title)
    err_print(sn, '已取消', '尚未開始的任務已取消', status=1)
    return 'removed'


def finish_cancelled(sn, title='', retry=None):
    """The task flagged by cancel_task has stopped: settle its row, history and flag."""
    state.tasks_progress_rate.pop(int(sn), None)
    if not state.cancel_recorded(sn):
        _hold_back_cancelled_row(sn)
        record_outcome(sn, 'cancelled', title, retry=retry)
        err_print(sn, '已取消', '下載已取消', status=1)
    state.clear_cancel(sn)


def disk_space_problem():
    """'' when a download may start, otherwise what is short. No network."""
    need = float(settings['min_free_space_gb'] or 0)
    if need <= 0:
        return ''
    for key, label in (('bangumi_dir', '下載'), ('temp_dir', '暫存')):
        path = settings[key]
        while not os.path.exists(path) and os.path.dirname(path) != path:
            path = os.path.dirname(path)  # not created yet: ask its drive
        try:
            free = shutil.disk_usage(path).free / 1024 ** 3
        except OSError:
            continue  # an unreadable share says nothing about space
        if free < need:
            return '%s磁碟只剩 %.1f GB（下限 %g GB）：%s' % (label, free, need, settings[key])
    return ''


def pause_for_disk(problem):
    if state.batch_download_paused:
        return
    state.pause('disk', problem)
    err_print(0, '自動暫停', problem, no_sn=True, status=1)
    if state.history is not None:
        notify.send(settings['desktop_notify'], 'problem', '磁碟空間不足，已暫停', problem)


def pause_for_account(problem):
    """The session only gets low quality: stop everything until the operator logs in.

    Overrides an existing pause reason, so the dashboard says what to fix. Call it
    BEFORE releasing the limiter: the next worker must already see the pause.
    """
    first = state.pause_reason != 'account'
    state.account_stops += 1
    state.pause('account', problem)
    if first:
        err_print(0, '自動暫停', problem + '. 請到「設定」重新登入, 再按「繼續」', no_sn=True, status=1)
        if state.history is not None:
            notify.send(settings['desktop_notify'], 'problem', '需要重新登入，已暫停', problem)


def _exception_reason(e):
    # the engine reports parse failures through sys.exit(1)
    if isinstance(e, SystemExit):
        return '解析失敗，可用「網站健檢」找出原因'
    return str(e) or type(e).__name__


def build_anime(sn, parent=None):
    # `parent`: the one-off "all episodes" task this episode belongs to, so that
    # cancelling it also stops the episode in progress.
    anime = {'anime': None, 'failed': True, 'error': ''}
    try:
        ffmpeg = locate_ffmpeg()
        a = AnimeDownloader(sn, settings=settings, paths=_build_paths(), ffmpeg=ffmpeg,
                            cookies=cookies, on_progress=state.on_progress, logger=err_print,
                            settings_writer=_persist_ads_time,
                            should_cancel=lambda: (state.is_cancelled(sn)
                                                   or (parent is not None and state.cancel_recorded(parent))))
        anime['anime'] = a
        anime['failed'] = False

        if danmu:
            anime['anime'].enable_danmu()

    except TryTooManyTimeError:
        anime['error'] = '連線失敗次數過多'
        err_print(sn, '抓取失敗', '影片資訊抓取失敗!', status=1)
    except BaseException as e:
        anime['error'] = _exception_reason(e)
        err_print(sn, '抓取失敗', '抓取影片資訊時發生未知錯誤: '+str(e), status=1)
        err_print(sn, '抓取異常', '異常詳情:\n'+traceback.format_exc(), status=1, display=False)

    # sn parse cooldown
    if settings['parse_sn_cd'] > 0:
        err_print("更新資訊", "SN 解析冷卻 " + str(settings['parse_sn_cd']) + " 秒", no_sn=True)
        time.sleep(settings['parse_sn_cd'])

    return anime


# doctor() verdicts. 'unknown' = the check could not measure; never read it as healthy.
DOCTOR_OK, DOCTOR_SITE, DOCTOR_ACCOUNT, DOCTOR_UNKNOWN = 'ok', 'site', 'account', 'unknown'
DOCTOR_VERDICT_TEXT = {
    DOCTOR_OK: '正常，各步驟皆通過。',
    DOCTOR_SITE: '網站可能改版，程式需要修正。',
    DOCTOR_ACCOUNT: '帳號或權限問題，不是網站改版。請先跑「帳號健檢」或重新登入。',
    DOCTOR_UNKNOWN: '無法判斷，這次沒有測出結果（不代表正常）。請看上面的說明，稍後再試一次。',
}


def _doctor_default_sn(rows):
    """The downloaded episode that makes the strictest test: highest recorded
    resolution first, then the series with the most known episodes."""
    done = [r for r in rows if r['status'] == 1 and r['resolution']]
    if done:
        size = {}
        for r in rows:
            size[r['anime_name']] = size.get(r['anime_name'], 0) + 1
        return max(done, key=lambda r: (r['resolution'], size[r['anime_name']], -r['sn']))['sn']
    return next(iter(Config.read_sn_list()), None)


def _doctor_dump_verdict(step, http):
    """What a raw-response dump left by the engine says about the cause."""
    if step == 'token-error':
        return DOCTOR_ACCOUNT
    if isinstance(http, int) and (http in (403, 429) or http >= 500):
        return DOCTOR_UNKNOWN  # refused or temporarily down; says nothing about the format
    return DOCTOR_SITE


def doctor(sn=None):
    """On-demand site health check — the front line of self-repair.

    Runs ONE real parse chain against 動畫瘋 (11 requests for a VIP), fetches and
    decodes one video segment (3), then reads each 探索 page once, anonymously (4),
    and reports which step, if any, broke. 探索 is only read after the download
    chain passed: a site that refuses us gets no further requests. It deliberately reuses ``build_anime()`` + ``get_m3u8_dict()`` so the
    real header / CookieStore / one-shot cookie-refresh contract is exercised — a
    hand-rolled request could silently consume a BAHARUNE refresh without
    persisting it, which is the actual account-ban risk.

    What the site returns is also compared with what the db recorded when it
    worked (episodes, resolution): a page that parses into the wrong thing raises
    no error, so only an independent expectation can catch it.

    NOT scheduled or polled anywhere: extra automated traffic to the site is a ban
    risk. Trigger it manually via the CLI (``--doctor``) or the 儀表板 dashboard
    button only.

    Returns a dict::

        {'sn': int|None, 'ok': bool,   # ok == (verdict == 'ok')
         'verdict': 'ok'|'site'|'account'|'unknown', 'verdict_text': str,
         'steps': [{'name': str, 'ok': bool, 'detail': str}, ...],
         'first_broken': str|None,   # the diag step name, e.g. 'token'
         'diag': str|None,           # path to the raw-response dump
         'error': str}               # only present on setup errors

    Cross-reference ``first_broken`` in docs/SITE_API.md to find the endpoint to
    repair.
    """
    steps = []

    def result(verdict, broken=None, diag=None, **extra):
        return dict({'sn': sn, 'ok': verdict == DOCTOR_OK, 'verdict': verdict,
                     'verdict_text': DOCTOR_VERDICT_TEXT[verdict], 'steps': steps,
                     'first_broken': broken, 'diag': diag}, **extra)

    def step(name, ok, detail):
        steps.append({'name': name, 'ok': ok, 'detail': detail})

    def dumped(name, hint):
        # the engine stopped at a parse boundary and saved the raw response
        broken, diag = get_last_diag()
        http = get_last_diag_http()
        step(name, False, '解析中斷於「' + broken + '」' + ('（HTTP ' + str(http) + '）' if http else '')
             + hint + '，原始回應已存於：' + diag)
        return result(_doctor_dump_verdict(broken, http), broken, diag)

    rows = read_db_all()
    if sn is None:
        sn = _doctor_default_sn(rows)
        if sn is None:
            return result(DOCTOR_UNKNOWN, error='資料庫沒有下載紀錄，sn_list.txt 也是空的，請指定一個 sn 進行健檢')
    try:
        sn = int(sn)
    except (TypeError, ValueError):
        return result(DOCTOR_UNKNOWN, error='sn 必須是數字')
    row = next((r for r in rows if r['sn'] == sn), None)
    known = {r['sn'] for r in rows if row and r['anime_name'] == row['anime_name']} - {sn}

    err_print(sn, '網站健檢', '開始健檢（將對動畫瘋發出一次真實解析請求）', no_sn=False, status=0)

    # Step 1: parse the anime page (title / episode list) by building the engine.
    # build_anime already swallows the engine's sys.exit / exceptions into
    # anime['failed']; a broken selector leaves a 'title-parse' dump behind.
    name = '解析影片頁面 (標題/集數)'
    reset_last_diag()
    anime = build_anime(sn)
    if anime['failed'] or anime['anime'] is None:
        if get_last_diag():
            return dumped(name, '；若只有這個 sn 失敗，也可能是作品已下架')
        step(name, False, '影片資訊抓取失敗：' + (anime.get('error') or '原因不明'))
        return result(DOCTOR_UNKNOWN)
    a = anime['anime']
    episodes = a.get_episode_list()

    # Step 2: compare with the db. A renamed episode list does not fail, it just
    # turns every series into a single episode, and new episodes stop coming.
    found = '標題《' + a.get_title() + '》，共 ' + str(len(episodes)) + ' 集'
    unverified = False
    missing = known - set(episodes.values())
    problem = ''
    if missing:
        problem = '資料庫已知的其他 ' + str(len(known)) + ' 集中，有 ' + str(len(missing)) + ' 集不在網站的集數列表'
    elif row and a.get_episode() != row['episode']:
        problem = '集數解析為「' + a.get_episode() + '」，資料庫紀錄是「' + row['episode'] + '」'
    if problem:
        diag = a.dump_page('episode-list')
        step(name, False, found + '；' + problem + '。原始回應已存於：' + str(diag))
        return result(DOCTOR_SITE, 'episode-list', diag)
    if known:
        found += '，資料庫已知的其他 ' + str(len(known)) + ' 集都在列表中'
    elif len(episodes) <= 1:
        unverified = True
        found += '；只有單集，且資料庫沒有同作品的其他集可比對，無法確認集數列表是否正常'
    step(name, not unverified, found)

    # Step 3: obtain the master playlist (deviceid -> token -> m3u8 -> resolutions).
    # The engine reports parse failures via sys.exit(1) (SystemExit), so catch
    # BaseException; re-raise KeyboardInterrupt so Ctrl+C still works from the CLI.
    name = '取得播放清單 (deviceid/token/m3u8)'
    reset_last_diag()
    try:
        m3u8_dict = a.get_m3u8_dict()
    except KeyboardInterrupt:
        raise
    except BaseException as e:
        if get_last_diag():
            reason = '：' + a.fail_reason if a.fail_reason else ''
            if get_last_diag()[0] == 'token-noad':
                reason = '；也可能是地區限制（IP 不被認可）'
            return dumped(name, reason)
        if a.vip is False and settings['only_use_vip']:
            step(name, False, '伺服器回報這次連線不是 VIP，而設定為只用 VIP 下載')
            return result(DOCTOR_ACCOUNT)
        step(name, False, '播放清單取得失敗：' + ('程式中止，請看日誌' if isinstance(e, SystemExit)
                                          else type(e).__name__ + ' ' + str(e)))
        return result(DOCTOR_UNKNOWN)

    resolutions = sorted((int(r) for r in m3u8_dict), reverse=True)
    detail = '可用畫質：' + ', '.join(str(r) + 'P' for r in resolutions)
    recorded = row['resolution'] if row else 0
    expected = recorded or int(settings['min_resolution'])
    if resolutions[0] < expected:
        detail += '；低於' + ('當時下載的 ' if recorded else '可接受下限 ') + str(expected) + 'P'
        if not a.vip:
            step(name, False, detail + '，且伺服器回報這次連線不是 VIP')
            return result(DOCTOR_ACCOUNT)
        if recorded:
            step(name, False, detail + '，但帳號是 VIP')
            return result(DOCTOR_SITE, 'resolution')
        step(name, False, detail + '；沒有下載紀錄可比對，可能是舊作品本來就沒有高畫質')
        return result(DOCTOR_UNKNOWN)
    step(name, True, detail)

    # Step 4: one segment of the best quality, decrypted and decoded by ffmpeg.
    name = '下載並解密一個影片分段'
    reset_last_diag()
    try:
        count, size = a.probe_segment(str(resolutions[0]))
    except KeyboardInterrupt:
        raise
    except BaseException as e:
        if get_last_diag():
            return dumped(name, '')
        step(name, False, '分段檢查失敗：' + type(e).__name__ + ' ' + str(e))
        return result(DOCTOR_UNKNOWN)
    step(name, True, '全片 ' + str(count) + ' 段，已解開第 1 段，實際畫面 ' + size)

    # Step 5: the 探索 pages. Independent of downloading, so say that downloads work.
    reset_last_diag()
    verdict, broken, diag = DOCTOR_OK, None, None
    for name, problem, detail in catalog.probe(sn):
        step(name, not problem, problem or detail)
        if problem:
            last = get_last_diag()
            cause = _doctor_dump_verdict(last[0], get_last_diag_http()) if last else DOCTOR_UNKNOWN
            if cause == DOCTOR_UNKNOWN:
                if verdict == DOCTOR_OK:
                    verdict, (broken, diag) = cause, last or (None, None)
                break  # refused or offline: do not keep asking
            if verdict == DOCTOR_OK:
                verdict, (broken, diag) = cause, last
        reset_last_diag()
    if verdict == DOCTOR_SITE:
        return result(verdict, broken, diag, verdict_text='下載功能正常，但「探索」分頁的網頁可能改版，程式需要修正。')
    if verdict == DOCTOR_UNKNOWN:
        return result(verdict, broken, diag, verdict_text='下載功能正常，但「探索」分頁這次無法判斷，稍後再試一次。')
    return result(DOCTOR_UNKNOWN if unverified else DOCTOR_OK)


def _print_doctor_result(result):
    # Human-readable console rendering of doctor()'s dict, for the --doctor CLI path.
    print()
    print('=== 網站健檢 sn=' + str(result.get('sn')) + ' ===')
    if result.get('error'):
        print('  ! ' + result['error'])
    for step in result.get('steps', []):
        mark = '✓' if step['ok'] else '✗'
        print('  ' + mark + ' ' + step['name'] + ' — ' + step['detail'])
    print('結果：' + result['verdict_text'])
    if result.get('first_broken'):
        print('  中斷步驟代碼：' + result['first_broken'] + '（對照 docs/SITE_API.md 找對應端點）')
    if result.get('diag'):
        print('  原始回應：' + result['diag'])
    print()


def account_check(sn=None):
    """On-demand account health check — is this cookie still accepted, and is it VIP?

    ``vip`` lives nowhere but the ``ajax/token.php`` response, so this has to hit
    the network. It runs the SHORT chain (build the engine -> deviceid -> token)
    and stops, unlike :func:`doctor` which walks the whole parse chain. Like
    doctor it goes through ``build_anime()`` so the real header / CookieStore /
    one-shot cookie-refresh contract is exercised — a hand-rolled request could
    silently consume a BAHARUNE refresh without persisting it, which is the actual
    account-ban risk.

    NOT scheduled or polled anywhere: extra automated traffic to the site is a ban
    risk. Trigger it manually via the CLI (``--account-check``) or the 儀表板
    dashboard button only.

    Returns a dict::

        {'sn': int|None, 'ok': bool,
         'logged_in': bool,   # cookie.txt looks logged in AND the session did not
                              # fall back to guest during the request
         'cookie_looks_logged_in': bool,   # file-level only, no network
         'guest_session': bool,
         'vip': bool|None,    # None when it could not be determined
         'detail': str,
         'error': str|None}
    """
    if sn is None:
        sn_dict_now = Config.read_sn_list()
        if not sn_dict_now:
            return {'sn': None, 'ok': False, 'logged_in': False,
                    'cookie_looks_logged_in': cookies.looks_logged_in(),
                    'guest_session': True, 'vip': None, 'detail': '',
                    'error': 'sn_list.txt 是空的，請指定一個 sn 進行健檢'}
        sn = next(iter(sn_dict_now))  # first entry in the file (dict preserves order)
    try:
        sn = int(sn)
    except (TypeError, ValueError):
        return {'sn': sn, 'ok': False, 'logged_in': False,
                'cookie_looks_logged_in': cookies.looks_logged_in(),
                'guest_session': True, 'vip': None, 'detail': '', 'error': 'sn 必須是數字'}

    cookie_ok = cookies.looks_logged_in()
    err_print(sn, '帳號健檢', '開始檢查（將對動畫瘋發出一次真實請求）', no_sn=False, status=0)

    reset_last_diag()
    anime = build_anime(sn)
    if anime['failed'] or anime['anime'] is None:
        last = get_last_diag()
        broken, diag = last if last else (None, None)
        detail = ('影片資訊解析失敗，原始回應已存於：' + diag) if diag             else '影片資訊抓取失敗（可能是網路問題、Cookie 失效，或該 sn 不存在）'
        return {'sn': sn, 'ok': False, 'logged_in': False,
                'cookie_looks_logged_in': cookie_ok, 'guest_session': True,
                'vip': None, 'detail': detail, 'error': '連影片頁面都解析不了，無法判斷帳號狀態'}

    res = anime['anime'].check_account()
    logged_in = bool(cookie_ok and not res['guest_session'])
    if res['ok']:
        detail = ('帳號有效，' + ('VIP 帳號' if res['vip'] else '非 VIP 帳號')) if logged_in             else '伺服器以遊客身分回應（非 VIP，只能取得受限畫質）'
    else:
        detail = res['error'] or '無法判斷'
    return {'sn': sn, 'ok': bool(res['ok'] and logged_in), 'logged_in': logged_in,
            'cookie_looks_logged_in': cookie_ok, 'guest_session': res['guest_session'],
            'vip': res['vip'], 'detail': detail, 'error': res['error']}


def _print_account_result(result):
    # Human-readable console rendering of account_check()'s dict, for --account-check.
    print()
    print('=== 帳號健檢 sn=' + str(result.get('sn')) + ' ===')
    if result.get('error'):
        print('  ! ' + result['error'])
    print('  cookie 檔看起來已登入：' + ('是' if result.get('cookie_looks_logged_in') else '否'))
    print('  伺服器接受此帳號    ：' + ('是' if result.get('logged_in') else '否'))
    vip = result.get('vip')
    print('  VIP                 ：' + ('是' if vip else ('否' if vip is not None else '無法判斷')))
    if result.get('detail'):
        print('  ' + result['detail'])
    print('結果：' + ('正常。' if result.get('ok') else '異常。'))
    print()


# ---------------------------------------------------------------------------
# DB wrappers: thin adapters over core.db that bind the injected db_path so the
# call sites below (and Server.py) keep the original zero/one-arg signatures.
# ---------------------------------------------------------------------------
def read_db_all():
    return _db.read_db_all(db_path)


def read_db(sn):
    return _db.read_db(db_path, sn)


def insert_db(anime):
    return _db.insert_db(db_path, anime, logger=err_print)


def update_db(anime):
    return _db.update_db(db_path, anime)


def reset_db_status(sn):
    return _db.reset_db_status(db_path, sn)


def delete_db_rows(sns):
    return _db.delete_db_rows(db_path, sns)


def mark_db_skipped(sn, available=0):
    return _db.mark_db_skipped(db_path, sn, available)


def sns_still_tracked(sns):
    """Which of ``sns`` would be re-inserted by the next automatic scan?

    Deleting a db row is only permanent if sn_list has stopped tracking it —
    otherwise ``check_tasks()`` re-inserts and re-downloads the episode on the
    next cycle. Callers use this to warn before deleting; nothing here modifies
    sn_list.txt.

    sn_list stores SERIES sn, the db stores EPISODE sn, so they are different
    numbers. The mapping is resolved through the db itself: a series sn is
    normally also one of its own episode rows (episode 1), which gives us the
    ``anime_name`` covering the whole series.

    Returns ``(tracked_sns, unresolved_series_sns)``. ``unresolved`` lists
    sn_list entries we could not map to any anime_name (never downloaded, so
    absent from the db) — the caller should surface them rather than silently
    treating them as safe.
    """
    sns = {int(s) for s in sns}
    if not sns:
        return [], []
    series_sns = {int(s) for s in Config.read_sn_list().keys()}
    rows = {r['sn']: r for r in read_db_all()}

    tracked_names = set()
    unresolved = []
    for series_sn in series_sns:
        row = rows.get(series_sn)
        if row and row['anime_name']:
            tracked_names.add(row['anime_name'])
        else:
            unresolved.append(series_sn)

    tracked = set()
    for sn in sns:
        if sn in series_sns:
            tracked.add(sn)
            continue
        row = rows.get(sn)
        if row and row['anime_name'] in tracked_names:
            tracked.add(sn)
    return sorted(tracked), sorted(unresolved)


def init_db():
    _db.init_db(db_path)


def redownload(sn):
    # Web dashboard "download now": immediately re-download a given sn, updating the database when done.
    # Returns a core.queue_store OUTCOME_* value so the queue's failure guard can
    # tell a site/parse failure (FAILED) from results that say nothing about the
    # site's health (NEUTRAL: duplicate request, permanent quality skip, db error).
    sn = int(sn)

    # in-flight dedup
    state.redownloading_locker.acquire()
    if sn in state.redownloading:
        state.redownloading_locker.release()
        err_print(sn, '重新下載', '該集正在下載中, 跳過重複請求', status=1)
        return OUTCOME_NEUTRAL
    state.redownloading.add(sn)
    state.redownloading_locker.release()

    state.thread_limiter.acquire()
    try:
        if state.is_cancelled(sn):
            state.thread_limiter.release()
            finish_cancelled(sn)
            return OUTCOME_NEUTRAL
        problem = disk_space_problem()
        if problem:
            state.thread_limiter.release()
            err_print(sn, '重新下載', problem, status=1)
            return OUTCOME_BLOCKED
        anime = build_anime(sn)
        if anime['failed']:
            state.thread_limiter.release()
            err_print(sn, '重新下載', '影片資訊抓取失敗, 取消', status=1)
            record_outcome(sn, 'failed', reason=anime['error'])
            return OUTCOME_FAILED
        anime = anime['anime']

        result = None
        reason = ''
        try:
            result = anime.download(settings['download_resolution'], classify=settings['classify_bangumi'])
        except DownloadCancelled:
            state.thread_limiter.release()
            finish_cancelled(sn, anime.get_title())
            return OUTCOME_NEUTRAL
        except BaseException as e:
            reason = _exception_reason(e)
            err_print(sn, '重新下載異常', '發生未知錯誤: ' + str(e), status=1)
            err_print(sn, '重新下載異常', '異常詳情:\n' + traceback.format_exc(), status=1, display=False)
            anime.video_size = 0

        if anime.video_size < 5:
            if result is not None and getattr(result, 'account_problem', False):
                state.tasks_progress_rate.pop(sn, None)
                record_outcome(sn, 'failed', anime.get_title(), result.error)
                pause_for_account(result.error)
                state.thread_limiter.release()
                return OUTCOME_BLOCKED
            state.thread_limiter.release()
            if sn in state.tasks_progress_rate.keys():
                del state.tasks_progress_rate[sn]
            if result is not None and getattr(result, 'permanent', False):
                # Terminal, not a failure: record it so the daemon stops re-queueing it.
                mark_db_skipped(sn, getattr(result, 'available', 0))
                err_print(sn, '已跳過', (result.error or '不符合畫質設定')
                          + '. 已標記為跳過; 要重來請先調整畫質設定再按重置.', status=1)
                record_outcome(sn, 'skipped', anime.get_title(), result.error or '不符合畫質設定')
                return OUTCOME_NEUTRAL
            err_print(sn, '重新下載失敗', 'title=\"' + anime.get_title() + '\"', status=1)
            record_outcome(sn, 'failed', anime.get_title(),
                           reason or getattr(result, 'error', '') or '下載未產出檔案')
            return OUTCOME_FAILED

        try:
            try:
                read_db(sn)
                update_db(anime)
            except IndexError:
                insert_db(anime)
                update_db(anime)
        except Exception as e:
            state.thread_limiter.release()
            err_print(sn, '重新下載', 'db 更新失敗: ' + str(e), status=1)
            err_print(sn, '重新下載', '異常詳情:\n' + traceback.format_exc(), status=1, display=False)
            return OUTCOME_NEUTRAL  # the download itself worked; not a site failure

        download_cd = threading.Thread(target=download_cd_counter)
        download_cd.start()
        err_print(sn, '重新下載完成', status=2)
        record_outcome(sn, 'ok', anime.get_title())
        return OUTCOME_OK
    finally:
        state.redownloading.discard(sn)
        state.clear_cancel(sn)


def worker(sn, sn_info, realtime_show_file_size=False):
    bangumi_tag = sn_info['tag']
    rename = sn_info['rename']

    def upload_quit():
        state.queue.pop(sn)
        state.processing_queue.remove(sn)
        state.upload_limiter.release()
        sys.exit(0)

    anime_in_db = read_db(sn)
    if settings['upload_to_server'] and anime_in_db['status'] == 1 and anime_in_db['remote_status'] == 0:
        state.upload_limiter.acquire()
        state.pending_tasks.pop(int(sn), None)
        anime = build_anime(sn)
        if anime['failed']:
            err_print(sn, '任務失敗', '從任務列隊中移除, 等待下次更新重試.', status=1)
            upload_quit()

        anime = anime['anime']
        if not os.path.exists(anime_in_db['local_file_path']):
            update_db(anime)
            err_msg_detail = 'title=\"' + anime.get_title() + '\" 本地檔案遺失, 從任務列隊中移除, 等待下次更新重試.'
            err_print(sn, '上傳失敗', err_msg_detail, status=1)
            upload_quit()

        anime.local_video_path = anime_in_db['local_file_path']
        anime.video_size = anime_in_db['file_size']
        anime.video_resolution = anime_in_db['resolution']

        try:
            if not anime.upload(bangumi_tag):
                err_msg_detail = 'title=\"' + anime.get_title() + '\" 從任務列隊中移除, 等待下次更新重試.'
                err_print(sn, '上傳失敗', err_msg_detail, 1)
            else:
                update_db(anime)
                err_print(sn, '任務完成', status=2)
        except BaseException as e:
            err_msg_detail = 'title=\"' + anime.get_title() + '\" 發生未知錯誤, 等待下次更新重試: ' + str(e)
            err_print(sn, '上傳失敗', '異常詳情:\n'+traceback.format_exc(), status=1, display=False)
            err_print(sn, '上傳失敗', err_msg_detail, 1)

        upload_quit()

    # =====download module =====
    state.thread_limiter.acquire()
    state.pending_tasks.pop(int(sn), None)

    def drop():
        state.queue.pop(sn)
        state.processing_queue.remove(sn)
        state.thread_limiter.release()
        sys.exit(0)

    # Every episode of a scan already has a worker waiting here, so the pause has
    # to be honoured at this point too: otherwise the auto-pause guard trips and
    # the whole backlog still goes out. The rows stay pending; the next scan after
    # 繼續 / 立即檢查 picks them up again.
    if state.is_cancelled(sn):
        finish_cancelled(sn)
        drop()
    if state.batch_download_paused:
        err_print(sn, '任務中止', '批次已暫停, 尚未開始的任務等恢復後再下載', status=1, display=False)
        drop()
    problem = disk_space_problem()
    if problem:
        pause_for_disk(problem)
        drop()

    anime = build_anime(sn)

    # note_task_failure comes BEFORE the release: the next worker must already see
    # the pause when it gets the slot.
    if anime['failed']:
        err_print(sn, '任務失敗', '從任務列隊中移除, 等待下次更新重試.', status=1)
        record_outcome(sn, 'failed', reason=anime['error'])
        note_task_failure('sn=' + str(sn) + ' 建立任務失敗 (解析或連線問題)')
        state.queue.pop(sn)
        state.processing_queue.remove(sn)
        state.thread_limiter.release()
        sys.exit(1)

    anime = anime['anime']

    result = None
    reason = ''
    try:
        result = anime.download(settings['download_resolution'], bangumi_tag=bangumi_tag, rename=rename,
                                realtime_show_file_size=realtime_show_file_size, classify=settings['classify_bangumi'])
    except DownloadCancelled:
        finish_cancelled(sn, anime.get_title())
        drop()
    except BaseException as e:
        reason = _exception_reason(e)
        err_print(sn, '下載異常', '發生未知錯誤: '+str(e), status=1)
        err_print(sn, '下載異常', '異常詳情:\n'+traceback.format_exc(), status=1, display=False)
        anime.video_size = 0

    if anime.video_size < 5:
        if result is not None and getattr(result, 'account_problem', False):
            # the row stays pending; the next scan after 繼續 picks it up again
            state.tasks_progress_rate.pop(int(sn), None)
            record_outcome(sn, 'failed', anime.get_title(), result.error)
            pause_for_account(result.error)
            drop()
        permanent = result is not None and getattr(result, 'permanent', False)
        if not permanent:
            note_task_failure('sn=' + str(sn) + ' 下載未產出檔案')
        state.queue.pop(sn)
        state.processing_queue.remove(sn)
        state.thread_limiter.release()
        if int(sn) in state.tasks_progress_rate.keys():
            del state.tasks_progress_rate[int(sn)]
        if permanent:
            # Not a failure -- this episode can never satisfy the current settings.
            # Give it a terminal db state so it stops being re-queued (and therefore
            # re-parsed) every cycle, and keep it OUT of the failure streak: a title
            # that was never mastered in HD says nothing about the site being healthy.
            mark_db_skipped(sn, getattr(result, 'available', 0))
            err_print(sn, '已跳過',
                      'title=' + anime.get_title() + ' ' + (result.error or '不符合畫質設定')
                      + '. 已標記為跳過, 不再重試; 要重來請到「資料庫」分頁按重置.', status=1)
            record_outcome(sn, 'skipped', anime.get_title(), result.error or '不符合畫質設定')
            sys.exit(0)
        err_msg_detail = 'title=\"' + anime.get_title() + '\" 從任務列隊中移除, 等待下次更新重試.'
        err_print(sn, '任務失敗', err_msg_detail, status=1)
        record_outcome(sn, 'failed', anime.get_title(),
                       reason or getattr(result, 'error', '') or '下載未產出檔案')
        sys.exit(1)

    state.record_success()  # a completed download clears the failure streak
    update_db(anime)
    state.clear_cancel(sn)  # a 取消 that arrived after the last segment has nothing left to stop
    record_outcome(sn, 'ok', anime.get_title())
    download_cd = threading.Thread(target=download_cd_counter)
    download_cd.start()
    # =====download module end =====

    # =====upload module=====
    if settings['upload_to_server']:
        state.upload_limiter.acquire()

        try:
            anime.upload(bangumi_tag)
        except BaseException as e:
            err_print(sn, '上傳異常', '發生未知錯誤, 從任務列隊中移除, 等待下次更新重試: ' + str(e), status=1)
            err_print(sn, '上傳異常', '異常詳情:\n'+traceback.format_exc(), status=1, display=False)
            upload_quit()

        update_db(anime)
        state.upload_limiter.release()
    # =====upload module end=====

    download_cd.join()
    state.queue.pop(sn)
    state.processing_queue.remove(sn)
    err_print(sn, '任務完成', status=2)


def download_cd_counter():
    seconds = settings['download_cd']
    while seconds > 0:
        err_print('', '下載冷卻:', '下載冷卻時間剩餘 ' + str(seconds) + ' 秒', status=0, no_sn=True)
        wait_time = min(30, seconds)
        time.sleep(wait_time)
        seconds -= wait_time
    state.thread_limiter.release()


# Dual-audio series (e.g. KERORO 軍曹) list their Chinese/Cantonese dub as EXTRA
# episodes under the same series sn. Verified against the live site: the web-mode
# episode-list keys carry the marker ('1'..'51' then '中文配音1'..'中文配音51'),
# and the mobile API tags type 3/4 the same way (core/engine.py __get_episode_list).
# Filtering on the KEY means the dub episodes are never even parsed -- no request,
# no db row, nothing to clean up later.
CHINESE_DUB_KEYWORDS = ('中文配音', '粵語')


def is_chinese_dub(*labels):
    # True if ANY given label (episode-list key / title / anime_name) looks like a
    # Chinese or Cantonese dub.
    return any(kw in (label or '') for label in labels for kw in CHINESE_DUB_KEYWORDS)


def filter_dub_episodes(sn, episode_list):
    """Drop the dub entries from an ``{episode_label: sn}`` map.

    Returns the list of episode sn to actually consider. Honours the
    ``skip_chinese_dub`` setting; logs once per series so a silently shrinking
    episode list is never a mystery.
    """
    items = list(episode_list.items())
    if not settings['skip_chinese_dub']:
        return [ep_sn for _, ep_sn in items]
    kept = [(label, ep_sn) for label, ep_sn in items if not is_chinese_dub(label)]
    dropped = len(items) - len(kept)
    if dropped:
        err_print(sn, '略過配音版',
                  '已略過 ' + str(dropped) + ' 集中文/粵語配音版本（設定「略過中文配音」為開啟）',
                  display=False)
    return [ep_sn for _, ep_sn in kept]


def check_tasks():
    for sn in sn_dict.keys():
        if state.batch_download_paused:
            # The auto-pause guard may trip mid-scan; stop issuing requests at once
            # instead of walking the rest of sn_list.
            err_print(0, '更新中止', '批次已暫停, 停止本次掃描', no_sn=True, status=1)
            return
        anime = build_anime(sn)
        if anime['failed']:
            err_print(sn, '更新狀態', '檢查更新失敗, 跳過等待下次檢查', status=1)
            note_task_failure('sn=' + str(sn) + ' 檢查更新失敗 (解析或連線問題)')
            continue
        anime = anime['anime']
        err_print(sn, '更新資訊', '正在檢查《' + anime.get_bangumi_name() + '》')
        # .items(), not .values(): the episode-list KEY is what marks a dub track.
        episode_list = filter_dub_episodes(sn, anime.get_episode_list())
        if not episode_list:
            err_print(sn, '更新資訊', '過濾後沒有可下載的集數, 跳過', status=1)
            continue

        if sn_dict[sn]['mode'] == 'all':
            for ep in episode_list:
                if state.batch_download_paused:
                    break  # the check at the top of the outer loop logs it and stops
                try:
                    db = read_db(ep)
                    # Backstop for rows recorded before the filter existed (or under
                    # a different mode): free, the title is already in hand.
                    if settings['skip_chinese_dub'] and is_chinese_dub(db['anime_name'], db['title']):
                        continue
                    if db['status'] != _db.STATUS_SKIPPED and (db['status'] == 0 or (db['remote_status'] == 0 and settings['upload_to_server'])) and ep not in state.queue.keys():
                        state.queue[ep] = sn_dict[sn]
                except IndexError:
                    if anime.get_sn() == ep:
                        new_anime = anime
                    else:
                        new_anime = build_anime(ep)
                        if new_anime['failed']:
                            err_print(ep, '更新狀態', '更新數據失敗, 跳過等待下次檢查', status=1)
                            note_task_failure('sn=' + str(ep) + ' 新集數解析失敗')
                            continue
                        new_anime = new_anime['anime']
                    insert_db(new_anime)
                    state.queue[ep] = sn_dict[sn]
        else:
            if sn_dict[sn]['mode'] == 'largest-sn':
                episode_list.sort()
                latest_sn = episode_list[-1]
            elif sn_dict[sn]['mode'] == 'single':
                latest_sn = sn
            else:
                latest_sn = episode_list[-1]
            try:
                db = read_db(latest_sn)
                if db['status'] != _db.STATUS_SKIPPED and (db['status'] == 0 or (db['remote_status'] == 0 and settings['upload_to_server'])) and latest_sn not in state.queue.keys():
                    state.queue[latest_sn] = sn_dict[sn]
            except IndexError:
                if anime.get_sn() == latest_sn:
                    new_anime = anime
                else:
                    new_anime = build_anime(latest_sn)
                    if new_anime['failed']:
                        err_print(latest_sn, '更新狀態', '更新數據失敗, 跳過等待下次檢查', status=1)
                        note_task_failure('sn=' + str(latest_sn) + ' 新集數解析失敗')
                        continue
                    new_anime = new_anime['anime']
                insert_db(new_anime)
                state.queue[latest_sn] = sn_dict[sn]


class _EpisodeBatch:
    """The episodes of one one-off "all" task: they stop together when it is
    cancelled or when too many of them fail in a row (same limit as the batch)."""

    def __init__(self, sn, limit):
        self.sn = sn
        self.limit = limit
        self.streak = 0
        self.halted = False     # account problem: no further episode can work

    def stopped(self):
        return self.halted or self.cancelled() or bool(self.limit and self.streak >= self.limit)

    def cancelled(self):
        # `recorded` = the still-waiting row of the whole task was cancelled. The
        # task shares its sn with one of its episodes; cancelling that episode's
        # own progress row is not recorded up front and must not stop the rest.
        return state.cancel_recorded(self.sn)

    def note(self, ok):
        self.streak = 0 if ok else self.streak + 1


def __download_only(sn, dl_resolution='', dl_save_dir='', realtime_show_file_size=False, classify=True, batch=None):
    # download only, do not touch the database
    # Returns True when the file was downloaded, False when it gave up after the
    # retries, None for a permanent quality skip (not a failure). A parse failure
    # leaves through sys.exit(1) as before.
    state.thread_limiter.acquire()
    err_counter = 0
    retry = {'kind': 'manual', 'options': {'mode': 'single', 'resolution': str(dl_resolution or ''),
                                           'classify': bool(classify)}}
    parent = batch.sn if batch else None

    def cancelled(title=''):
        # the whole-task flag stays up for the remaining episodes; whoever
        # started the task clears it at the end
        if batch and batch.cancelled():
            state.tasks_progress_rate.pop(int(sn), None)
        else:
            finish_cancelled(sn, title, retry)
        state.thread_limiter.release()

    if batch and batch.stopped():
        state.thread_limiter.release()
        return None
    if state.is_cancelled(sn):
        cancelled()
        return None
    problem = disk_space_problem()
    if problem:
        err_print(sn, '下載中止', problem, status=1)
        record_outcome(sn, 'failed', reason=problem, retry=retry)
        if batch:
            batch.note(False)
        state.thread_limiter.release()
        return False

    anime = build_anime(sn, parent)
    if anime['failed']:
        record_outcome(sn, 'failed', reason=anime['error'], retry=retry)
        if batch:
            batch.note(False)
        # Release before leaving: under the daemon the limiter is the SHARED one,
        # and a leaked permit would stall every later download until restart.
        state.thread_limiter.release()
        sys.exit(1)
    anime = anime['anime']

    dl_result = None
    reason = ''
    try:
        if dl_resolution:
            dl_result = anime.download(dl_resolution, dl_save_dir, realtime_show_file_size=realtime_show_file_size, classify=classify)
        else:
            dl_result = anime.download(settings['download_resolution'], dl_save_dir, realtime_show_file_size=realtime_show_file_size, classify=classify)
    except DownloadCancelled:
        cancelled(anime.get_title())
        return None
    except BaseException as e:
        reason = _exception_reason(e)
        err_print(sn, '下載異常', '發生未知異常: ' + str(e), status=1)
        err_print(sn, '下載異常', '異常詳情:\n'+traceback.format_exc(), status=1, display=False)
        anime.video_size = 0
        dl_result = None

    if dl_result is not None and getattr(dl_result, 'account_problem', False):
        state.tasks_progress_rate.pop(int(sn), None)
        record_outcome(sn, 'failed', anime.get_title(), dl_result.error, retry)
        pause_for_account(dl_result.error)
        if batch:
            batch.halted = True
        state.thread_limiter.release()
        return False

    if dl_result is not None and getattr(dl_result, 'permanent', False):
        # Retrying cannot change the available resolutions -- bail out immediately
        # instead of sleeping through three pointless attempts.
        err_print(sn, '已跳過', (dl_result.error or '不符合畫質設定'), status=1)
        record_outcome(sn, 'skipped', anime.get_title(), dl_result.error or '不符合畫質設定', retry)
        state.thread_limiter.release()
        if int(sn) in state.tasks_progress_rate.keys():
            del state.tasks_progress_rate[int(sn)]
        return None

    while anime.video_size < 5:
        if state.is_cancelled(sn) or (batch and batch.cancelled()):
            cancelled(anime.get_title())
            return None
        if err_counter >= 3:
            record_outcome(sn, 'failed', anime.get_title(),
                           reason or getattr(dl_result, 'error', '') or '下載未產出檔案', retry)
            if batch:
                batch.note(False)
            err_print(sn, '終止任務', 'title=' + anime.get_title()+' 任務失敗達三次! 終止任務!', status=1)
            state.thread_limiter.release()
            if int(sn) in state.tasks_progress_rate.keys():
                del state.tasks_progress_rate[int(sn)]
            return False
        else:
            err_print(sn, '任務失敗', 'title=' + anime.get_title() + ' 10s後自動重啟,最多重試三次', status=1)
            err_counter = err_counter + 1
            if int(sn) in state.tasks_progress_rate.keys():
                state.tasks_progress_rate[int(sn)]['status'] = '失敗! 重啟中'
            time.sleep(10)

            try:
                # inside the try: renew() re-parses the page and can leave through
                # sys.exit, which used to skip the limiter release above
                anime.renew()
                if dl_resolution:
                    dl_result = anime.download(dl_resolution, dl_save_dir, realtime_show_file_size=realtime_show_file_size, classify=classify)
                else:
                    dl_result = anime.download(settings['download_resolution'], dl_save_dir, realtime_show_file_size=realtime_show_file_size, classify=classify)
            except DownloadCancelled:
                cancelled(anime.get_title())
                return None
            except BaseException as e:
                reason = _exception_reason(e)
                err_print(sn, '下載異常', '發生未知異常: ' + str(e), status=1)
                err_print(sn, '下載異常', '異常詳情:\n'+traceback.format_exc(), status=1, display=False)
                anime.video_size = 0

    state.clear_cancel(sn)
    record_outcome(sn, 'ok', anime.get_title(), retry=retry)
    if batch:
        batch.note(True)
    download_cd = threading.Thread(target=download_cd_counter)
    download_cd.start()
    return True


def __get_info_only(sn):
    state.thread_limiter.acquire()

    anime = build_anime(sn)
    if anime['failed']:
        state.thread_limiter.release()
        sys.exit(1)
    anime = anime['anime']
    anime.set_resolution(resolution)
    anime.get_info()
    download_dir = settings['bangumi_dir']
    if classify:
        download_dir = os.path.join(download_dir, Config.legalize_filename(anime.get_bangumi_name()))

    if danmu:
        if os.path.exists(download_dir):
            full_filename = os.path.join(download_dir, anime.get_filename()).replace('.' + settings['video_filename_extension'], '.ass')
            d = Danmu(sn, full_filename, cookies.read(),
                      danmu_template=Config.get_danmu_template(), logger=err_print)
            d.download(settings['danmu_ban_words'])
        else:
            err_print(sn, '彈幕下載異常', '番劇資料夾不存在: ' + download_dir, status=1)

    state.thread_limiter.release()


def __get_danmu_only(sn, bangumi_name, video_path):
    state.thread_limiter.acquire()

    download_dir = settings['bangumi_dir']
    if classify:
        download_dir = os.path.join(download_dir, Config.legalize_filename(bangumi_name))

    if os.path.exists(download_dir):
        d = Danmu(sn, video_path.replace('.' + settings['video_filename_extension'], '.ass'), cookies.read(),
                  danmu_template=Config.get_danmu_template(), logger=err_print)
        d.download(settings['danmu_ban_words'])
    else:
        err_print(sn, '彈幕下載異常', '番劇資料夾不存在: ' + download_dir, status=1)

    state.thread_limiter.release()


def __cui(sn, cui_resolution, cui_download_mode, cui_thread_limit, ep_range,
          cui_save_dir='', classify=True, get_info=False, user_cmd=False, realtime_show=True, cui_danmu=False,
          standalone=True):
    # standalone=True is the CLI one-shot: this call owns the process, so it sets
    # its own concurrency cap and danmu flag. The web layer passes False -- there
    # the limiter and the flag belong to the running daemon (and to other queue
    # runs); replacing them made in-flight workers release onto a different
    # semaphore and silently flipped danmu for scheduled downloads.
    global danmu
    if standalone:
        state.thread_limiter = threading.Semaphore(cui_thread_limit)
        danmu = cui_danmu

    if realtime_show:
        if cui_thread_limit == 1 or cui_download_mode in ('single', 'latest', 'largest-sn'):
            realtime_show_file_size = True
        else:
            realtime_show_file_size = False
    else:
        realtime_show_file_size = False

    # Set by the single / latest modes, which download inline; the multi-episode
    # modes hand each episode to its own thread and cannot report one outcome.
    download_failed = False

    if cui_download_mode == 'single':
        if get_info:
            print('當前模式: 查詢本集資訊\n')
        else:
            print('當前下載模式: 僅下載本集\n')

        if get_info:
            __get_info_only(sn)
        else:
            download_failed = __download_only(sn, cui_resolution, cui_save_dir, realtime_show_file_size=realtime_show_file_size, classify=classify) is False

    elif cui_download_mode == 'latest' or cui_download_mode == 'largest-sn':
        if cui_download_mode == 'latest':
            if get_info:
                print('當前模式: 查詢本番劇最後一集資訊\n')
            else:
                print('當前下載模式: 下載本番劇最後一集\n')
        else:
            if get_info:
                print('當前模式: 查詢本番劇最近上傳一集資訊\n')
            else:
                print('當前下載模式: 下載本番劇最近上傳的一集\n')

        anime = build_anime(sn)
        if anime['failed']:
            if not get_info:
                record_outcome(sn, 'failed', reason=anime['error'],
                               retry={'kind': 'manual', 'options': {
                                   'mode': cui_download_mode, 'resolution': str(cui_resolution or ''),
                                   'classify': bool(classify)}})
            sys.exit(1)
        anime = anime['anime']

        bangumi_list = list(anime.get_episode_list().values())

        if cui_download_mode == 'largest-sn':
            bangumi_list.sort()

        if get_info:
            __get_info_only(bangumi_list[-1])
        else:
            download_failed = __download_only(bangumi_list[-1], cui_resolution, cui_save_dir, realtime_show_file_size=realtime_show_file_size, classify=classify) is False

    elif cui_download_mode == 'all':
        if get_info:
            print('當前模式: 查詢本番劇所有劇集資訊\n')
        else:
            print('當前下載模式: 下載本番劇所有劇集\n')

        anime = build_anime(sn)
        if anime['failed']:
            if not get_info:
                record_outcome(sn, 'failed', reason=anime['error'],
                               retry={'kind': 'manual', 'options': {
                                   'mode': cui_download_mode, 'resolution': str(cui_resolution or ''),
                                   'classify': bool(classify)}})
            sys.exit(1)
        anime = anime['anime']

        bangumi_list = list(anime.get_episode_list().values())
        bangumi_list.sort()
        tasks_counter = 0
        batch = _EpisodeBatch(sn, int(settings['auto_pause_after_failures'] or 0))
        for anime_sn in bangumi_list:
            if get_info:
                task = threading.Thread(target=__get_info_only, args=(anime_sn,))
            else:
                task = threading.Thread(target=__download_only, args=(anime_sn, cui_resolution, cui_save_dir, realtime_show_file_size, classify, batch))
            task.daemon = True
            thread_tasks.append(task)
            task.start()
            tasks_counter = tasks_counter + 1
            print('添加任務列隊: sn=' + str(anime_sn))
        if get_info:
            print('所有查詢任務已添加至列隊, 共 '+str(tasks_counter)+' 個任務\n')
        else:
            print('所有下載任務已添加至列隊, 共 '+str(tasks_counter)+' 個任務, '+'執行緒數: ' + str(cui_thread_limit) + '\n')

    elif cui_download_mode == 'range':
        if get_info:
            print('當前模式: 查詢本番劇指定劇集資訊\n')
        else:
            print('當前下載模式: 下載本番劇指定劇集\n')

        anime = build_anime(sn)
        if anime['failed']:
            sys.exit(1)
        anime = anime['anime']

        episode_dict = anime.get_episode_list()
        bangumi_ep_list = list(episode_dict.keys())
        tasks_counter = 0
        for ep in ep_range:
            if ep in bangumi_ep_list:
                if get_info:
                    a = threading.Thread(target=__get_info_only, args=(episode_dict[ep],))
                else:
                    a = threading.Thread(target=__download_only, args=(episode_dict[ep], cui_resolution, cui_save_dir, realtime_show_file_size))
                a.daemon = True
                thread_tasks.append(a)
                a.start()
                tasks_counter = tasks_counter + 1
                if get_info:
                    print('添加查詢列隊: sn=' + str(episode_dict[ep]) + ' 《' + anime.get_bangumi_name() + '》 第 ' + ep + ' 集')
                else:
                    print('添加任務列隊: sn='+str(episode_dict[ep])+' 《'+anime.get_bangumi_name()+'》 第 '+ep+' 集')
            else:
                err_print(0, '《'+anime.get_bangumi_name()+'》 第 '+ep+' 集不存在!', status=1, no_sn=True)
        print('所有任務已添加至列隊, 共 '+str(tasks_counter)+' 個任務, '+'執行緒數: ' + str(cui_thread_limit) + '\n')

    elif cui_download_mode == 'sn-range':
        if get_info:
            print('當前模式: 查詢本番劇指定sn範圍資訊\n')
        else:
            print('當前下載模式: 下載本番劇指定sn範圍劇集\n')

        anime = build_anime(sn)
        if anime['failed']:
            sys.exit(1)
        anime = anime['anime']

        episode_dict = {value: key for key, value in anime.get_episode_list().items()}
        ep_sn_list = list(episode_dict.keys())
        tasks_counter = 0
        ep_range = list(map(lambda x: int(x), ep_range))
        for sn in ep_sn_list:
            if sn in ep_range:
                if get_info:
                    a = threading.Thread(target=__get_info_only, args=(sn,))
                else:
                    a = threading.Thread(target=__download_only, args=(sn, cui_resolution, cui_save_dir, realtime_show_file_size))
                a.daemon = True
                thread_tasks.append(a)
                a.start()
                tasks_counter = tasks_counter + 1
                if get_info:
                    print('添加查詢列隊: sn=' + str(sn) + ' 《' + anime.get_bangumi_name() + '》 第 ' + episode_dict[sn] + ' 集')
                else:
                    print('添加任務列隊: sn='+str(sn)+' 《'+anime.get_bangumi_name()+'》 第 ' + episode_dict[sn] + ' 集')
        print('所有任務已添加至列隊, 共 ' + str(tasks_counter) + ' 個任務, ' + '執行緒數: ' + str(cui_thread_limit) + '\n')

    elif cui_download_mode == 'multi':
        if get_info:
            print('當前模式: 查詢指定sn資訊\n')
        else:
            print('當前下載模式: 下載指定sn劇集\n')

        tasks_counter = 0
        for sn in ep_range:
            if get_info:
                a = threading.Thread(target=__get_info_only, args=(sn,))
            else:
                a = threading.Thread(target=__download_only, args=(sn, cui_resolution, cui_save_dir, realtime_show_file_size))
            a.daemon = True
            thread_tasks.append(a)
            a.start()
            tasks_counter = tasks_counter + 1

        print('所有任務已添加至列隊, 共 ' + str(tasks_counter) + ' 個任務, ' + '執行緒數: ' + str(cui_thread_limit) + '\n')

    elif cui_download_mode in ('list', 'sn-list'):
        if get_info:
            print('當前模式: 查詢sn_list.txt中指定sn的資訊\n')
            ep_range = Config.read_sn_list().keys()
            for sn in ep_range:
                anime = build_anime(sn)
                if anime['failed']:
                    sys.exit(1)
                anime = anime['anime']
                anime.get_info()
        else:
            if cui_download_mode == 'sn-list':
                print('當前下載模式: 下載sn_list.txt中指定的sn劇集\n')
                for i in sn_dict:
                    sn_dict[i]['mode'] = 'single'
            else:
                print('當前下載模式: 單次下載sn_list.txt中的番劇\n')

            check_tasks()
            for sn in state.queue.keys():
                state.processing_queue.append(sn)
                task = threading.Thread(target=worker, args=(sn, state.queue[sn], realtime_show_file_size))
                task.daemon = True
                thread_tasks.append(task)
                task.start()
                err_print(sn, '加入任務列隊')
            msg = '共 ' + str(len(state.queue)) + ' 個任務'
            err_print(0, '任務資訊', msg, no_sn=True)
            print()

    elif cui_download_mode == 'danmu':
        tasks_counter = 0
        for anime_db in ep_range:
            if anime_db["status"] == 1:
                if anime_db["anime_name"] is not None \
                and anime_db["local_file_path"] is not None:
                    a = threading.Thread(target=__get_danmu_only, args=(anime_db["sn"], anime_db["anime_name"], anime_db["local_file_path"]))
                    a.daemon = True
                    thread_tasks.append(a)
                    a.start()
                    tasks_counter = tasks_counter + 1
                else:
                    err_print(anime_db["sn"], '彈幕更新失敗', "資料庫不存在番劇名稱或影片路徑", status=1)

        print('所有任務已添加至列隊, 共 ' + str(tasks_counter) + ' 個任務, ' + '執行緒數: ' + str(cui_thread_limit) + '\n')

    __kill_thread_when_ctrl_c()

    if user_cmd:
        print()
        os.popen(settings['user_command'])
        err_print(0, '任務完成', '已執行用戶命令', no_sn=True, status=2)

    # Non-zero when a single / latest download gave up: the web queue's failure
    # guard reads this (core.queue_store.run_items), and a CLI caller gets a real
    # exit status instead of an unconditional 0.
    sys.exit(1 if download_failed else 0)


def __kill_thread_when_ctrl_c():
    for t in thread_tasks:
        while True:
            if t.is_alive():
                time.sleep(1)
            else:
                break


def user_exit(signum, frame):
    err_print(0, '你終止了程序!', '\n', status=1, no_sn=True, prefix='\n\n')
    sys.exit(255)


def _version_tuple(v):
    # 'v0.1.1' -> (0, 1, 1); compares correctly across multi-dot semver,
    # unlike float() which chokes on a second '.'. Non-numeric parts are dropped.
    return tuple(int(p) for p in str(v).lstrip('vV').split('.') if p.isdigit())


def check_new_version():
    remote_version = Config.read_latest_version_on_github()
    if _version_tuple(settings['AniGamerDownloader_version']) < _version_tuple(remote_version['tag_name']):
        msg = '發現GitHub上有新版本: '+remote_version['tag_name']+'\n更新內容:\n'+remote_version['body']+'\n'
        err_print(0, msg, status=1, no_sn=True)


def do_request(url, headers, cookies, params=None):
    return requests.get(url, headers=headers, cookies=cookies, params=params, timeout=30)


def parse_anime(soup, animes, headers, cookies):
    if soup.text.find("目前沒有訂閱內容") != -1:
        return False
    for animeInfo in soup.select_one(".theme-list-block").select("a"):
        response = do_request(f"https://ani.gamer.com.tw/{animeInfo['href']}", headers, cookies)
        sn = response.url.split("=")[-1]
        name = animeInfo.select_one(".theme-name").text
        animes.append({"sn": sn, "name": name})
    return True


def export_my_anime():
    from bs4 import BeautifulSoup

    url = "https://ani.gamer.com.tw/mygather.php"
    header = {
        'accept':
        'application/json',
        'origin':
        'https://ani.gamer.com.tw',
        'authority':
        'ani.gamer.com.tw',
        # the UA must match the browser that produced the cookie (config `ua`)
        'user-agent': settings['ua'],
    }

    my_cookies = cookies.read()
    if not my_cookies:
        err_print(0, "請先設定cookie後再執行此指令", status=1, no_sn=True)
        return

    page = 1
    animes = []
    while True:
        params = {'page': page, 'sort': 0}
        bahamygatherPage = do_request(url, headers=header, cookies=my_cookies, params=params)
        if bahamygatherPage.status_code == requests.codes.ok:
            soup = BeautifulSoup(bahamygatherPage.text, 'html.parser')
            if not parse_anime(soup, animes, header, my_cookies):
                break
        else:
            # stop: without this the loop re-requested forever with the account cookie
            err_print(0, f"匯入我的動畫失敗，狀態碼{bahamygatherPage.status_code}", status=1, no_sn=True)
            break
        page += 1

    with open(os.path.join(working_dir, "my_anime.txt"), "w", encoding="utf-8") as f:
        for anime in animes:
            f.write(f"{anime['sn']} all <{anime['name']}>\n")


def run_dashboard():
    if not port_is_available(settings['dashboard']['port']):
        err_print(0, 'Web控制面板啟動失敗', 'Port已被佔用! 請到設定檔更換', status=1, no_sn=True)
        return

    from app.web.server import run as dashboard
    server = threading.Thread(target=dashboard)
    server.daemon = True
    server.start()
    if settings['dashboard']['SSL']:
        dashboard_address = 'https://'
    else:
        dashboard_address = 'http://'
    if settings['dashboard']['host'] == '0.0.0.0':
        host = Config.get_local_ip()
        dashboard_address = '【開放外部訪問】訪問地址: ' + dashboard_address
    else:
        host = settings['dashboard']['host']
        dashboard_address = '訪問地址: ' + dashboard_address

    dashboard_address = dashboard_address + host + ':' + str(settings['dashboard']['port'])
    err_print(0, 'Web控制面板已啟動', dashboard_address, no_sn=True, status=2)


def acquire_single_instance(port=SINGLE_INSTANCE_PORT):
    # Single-instance lock: bind a fixed loopback port and hold it until process exit. Cannot bind = an instance is already running.
    global _single_instance_socket
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        s.bind(('127.0.0.1', port))
        s.listen(1)
    except OSError:
        s.close()
        return False
    _single_instance_socket = s  # hold the reference; released automatically by the OS on process exit
    return True


def _pause_message():
    # One line explaining WHY the batch is idle, for the daemon log.
    if state.pause_reason == 'startup':
        return '待命中 (啟動時不自動連線), 按「繼續」或「立即檢查」開始'
    if state.pause_reason == 'disk':
        return '已自動暫停: ' + state.pause_detail + '. 清出空間後按「繼續」'
    if state.pause_reason == 'account':
        return '已自動暫停: ' + state.pause_detail + '. 請到「設定」重新登入, 再按「繼續」'
    if state.pause_reason == 'failures':
        detail = ' 最後一次失敗: ' + state.last_failure if state.last_failure else ''
        return ('已自動暫停: 連續 ' + str(state.consecutive_failures) + ' 個任務失敗, 停止繼續請求以免加重異常.'
                + detail + ' 請先用「網站健檢」/「帳號健檢」找出原因, 排除後按「繼續」')
    return '已暫停 (透過 Web 控制臺), 跳過本次檢查; 進行中的任務繼續'


def note_task_failure(detail=''):
    # Record one failed task and, if the streak hits the configured limit, pause
    # the batch. This is the guard against the 2026-08 incident shape: a site
    # change made every parse fail, and the daemon retried every episode at full
    # speed for hours because nothing tracked systematic failure.
    if state.record_failure(settings['auto_pause_after_failures'], detail):
        err_print(0, '自動暫停', _pause_message(), no_sn=True, status=1)
        if state.history is not None:
            notify.send(settings['desktop_notify'], 'problem', '批次已自動暫停',
                        '連續 ' + str(state.consecutive_failures) + ' 個任務失敗。' + detail)


def run_daemon():
    # Auto-download daemon + (optional) web dashboard.
    global sn_dict
    if not acquire_single_instance():
        err_print(0, '啟動中止', '偵測到已有一個 AniGamerDownloader 正在執行, 請勿重複開啟', no_sn=True, status=1)
        return False
    init_db()
    version_msg = '當前AniGamerDownloader版本: ' + settings['AniGamerDownloader_version']
    err_print(0, '自動模式啟動AniGamerDownloader ' + version_msg, no_sn=True, display=False)
    err_print(0, '工作目錄: ' + working_dir, no_sn=True, display=False)

    if settings['use_dashboard']:
        run_dashboard()

    if settings['start_paused']:
        # Offline start: come up idle and make NO outbound request -- not to the
        # site, not to GitHub -- until the operator presses 繼續 or 立即檢查.
        state.pause('startup')
        err_print(0, '啟動完成', '已進入待命狀態, 尚未連線. 請在儀表板按「繼續」或「立即檢查」開始更新',
                  no_sn=True, status=2)

    state.daemon_running = True
    version_checked = False
    while True:
        if state.shutting_down:
            err_print(0, '程式結束', '收到停止指令, daemon 迴圈退出', no_sn=True, status=2)
            break
        print()
        if state.batch_download_paused:
            err_print(0, '批次下載', _pause_message(), no_sn=True, status=1)
        else:
            if not version_checked:
                # Deferred out of startup so the process opens no connection until
                # the operator actually asks for one.
                version_checked = True
                if settings['check_latest_version']:
                    try:
                        check_new_version()
                    except BaseException as e:
                        err_print(0, '版本檢查', '檢查新版本失敗, 略過: ' + str(e), no_sn=True, status=1)
            err_print(0, '開始更新', no_sn=True)
            cookies.test()  # test cookie
            if settings['read_sn_list_when_checking_update']:
                sn_dict = Config.read_sn_list()
            if settings['read_config_when_checking_update']:
                apply_settings(Config.read_settings())
            check_tasks()
            new_tasks_counter = 0
            if state.queue:
                # list(): workers remove their own entry while this is still looping
                for task_sn in list(state.queue.keys()):
                    if state.batch_download_paused:
                        # tripped mid-scan: nothing new starts, the rows stay pending
                        break
                    if task_sn not in state.processing_queue:
                        state.clear_cancel(task_sn)  # a leftover from an earlier run
                        try:
                            rec = read_db(task_sn)
                            state.pending_tasks[int(task_sn)] = {
                                'name': rec['anime_name'], 'episode': rec['episode']}
                        except Exception:
                            state.pending_tasks[int(task_sn)] = {'name': '', 'episode': str(task_sn)}
                        task = threading.Thread(target=worker, args=(task_sn, state.queue[task_sn]))
                        task.daemon = True
                        state.processing_queue.append(task_sn)  # before start: the worker removes it
                        task.start()
                        new_tasks_counter = new_tasks_counter + 1
                        err_print(task_sn, '加入任務列隊')
            info = '本次更新添加了 ' + str(new_tasks_counter) + ' 個新任務, 目前列隊中共有 ' + str(len(state.processing_queue)) + ' 個任務'
            err_print(0, '更新資訊', info, no_sn=True)
            err_print(0, '更新終了', no_sn=True)
        print()
        for i in range(settings['check_frequency'] * 60):
            if state.shutting_down or state.force_check_now:
                state.force_check_now = False
                break
            time.sleep(1)
    return True


# Module-level vars referenced by __cui/__get_info_only when set from CLI.
resolution = settings['download_resolution']
classify = True


def cli_main(argv=None):
    # The argparse one-shot CLI body (was aniGamerPlus.py __main__ 1035-1163).
    # Kept here so cli.py + the src shim both delegate to a single implementation.
    global resolution, classify, danmu
    version_msg = '當前AniGamerDownloader版本: ' + settings['AniGamerDownloader_version']
    print(version_msg)

    argv = sys.argv[1:] if argv is None else argv
    if len(argv) > 0:
        # Version check only on an explicit one-shot command -- the operator has
        # already asked to go online. With no argv we fall through to run_daemon(),
        # which defers it until the batch actually starts (offline startup).
        if settings['check_latest_version']:
            try:
                check_new_version()
            except BaseException as e:
                err_print(0, '版本檢查', '檢查新版本失敗, 略過: ' + str(e), no_sn=True, status=1)
        init_db()
        parser = argparse.ArgumentParser()
        parser.add_argument('--sn', '-s', type=int, help='影片sn碼(數字)')
        parser.add_argument('--resolution', '-r', type=int, help='指定下載畫質(數字)', choices=[360, 480, 540, 576, 720, 1080])
        parser.add_argument('--download_mode', '-m', type=str, help='下載模式', default='single',
                            choices=['single', 'latest', 'largest-sn', 'multi', 'all', 'range', 'list', 'sn-list', 'sn-range', 'db'])
        parser.add_argument('--thread_limit', '-t', type=int, help='最高並發下載數(數字)')
        parser.add_argument('--current_path', '-c', action='store_true', help='下載到當前工作目錄')
        parser.add_argument('--episodes', '-e', type=str, help='僅下載指定劇集')
        parser.add_argument('--no_classify', '-n', action='store_true', help='不建立番劇資料夾')
        parser.add_argument('--user_command', '-u', action='store_true', help='所有下載完成後執行用戶命令')
        parser.add_argument('--information_only', '-i', action='store_true', help='僅查詢資訊，可搭配 -d 更新彈幕')
        parser.add_argument('--danmu', '-d', action='store_true', help='以 .ass 下載彈幕')
        parser.add_argument('--my_anime', action='store_true', help='匯出「我的動畫」至my_anime.txt')
        parser.add_argument('--doctor', nargs='?', type=int, const=-1, default=None,
                            help='網站健檢：對動畫瘋發出一次真實解析請求，檢查各步驟是否正常（可選 sn，預設用 sn_list 第一筆）')
        parser.add_argument('--account-check', dest='account_check', nargs='?', type=int, const=-1, default=None,
                            help='帳號健檢：對動畫瘋發出一次真實請求，確認 cookie 是否仍被接受、是否為 VIP（可選 sn，預設用 sn_list 第一筆）')
        arg = parser.parse_args(argv)

        if arg.my_anime:
            export_my_anime()
            sys.exit(0)

        if arg.doctor is not None:
            # --doctor alone -> const -1 (use default sn); --doctor <sn> -> that sn
            result = doctor(None if arg.doctor == -1 else arg.doctor)
            _print_doctor_result(result)
            sys.exit(0 if result['ok'] else 1)

        if arg.account_check is not None:
            # --account-check alone -> const -1 (use default sn); with <sn> -> that sn
            result = account_check(None if arg.account_check == -1 else arg.account_check)
            _print_account_result(result)
            sys.exit(0 if result['ok'] else 1)

        if (arg.download_mode not in ('list', 'multi', 'sn-list', 'db')) and arg.sn is None:
            err_print(0, '參數錯誤', '非 list/multi 模式需要提供 sn ', no_sn=True, status=1)
            sys.exit(1)

        save_dir = ''
        download_mode = arg.download_mode
        if arg.current_path:
            save_dir = os.getcwd()
            info = '使用命令列模式, 指定下載到當前目錄: '
            print(info + '\n    ' + save_dir)
            err_print(0, info + save_dir, no_sn=True, display=False)
        else:
            info = '使用命令列模式, 檔案將儲存在設定檔中指定的目錄下: '
            print(info + '\n    ' + settings['bangumi_dir'])
            err_print(0, info + settings['bangumi_dir'], no_sn=True, display=False)

        classify = True
        if arg.no_classify:
            classify = False
            print('將不會建立番劇資料夾')

        if not arg.episodes and arg.download_mode == 'range':
            err_print(0, 'ERROR: 當前為指定範圍模式, 但範圍未指定!', status=1, no_sn=True)
            sys.exit(1)

        download_episodes = []
        if arg.episodes or arg.download_mode == 'sn-list':
            if arg.download_mode == 'multi':
                for i in arg.episodes.split(','):
                    if re.match(r'^\d+$', i):
                        download_episodes.append(int(i))
                if arg.sn:
                    download_episodes.append(arg.sn)

            elif arg.download_mode == 'sn-list':
                download_episodes = list(Config.read_sn_list().keys())

            else:
                for i in arg.episodes.split(','):
                    if re.match(r'^\d+-\d+$', i):
                        episodes_range_start = int(i.split('-')[0])
                        episodes_range_end = int(i.split('-')[1])
                        if episodes_range_start > episodes_range_end:
                            episodes_range_start, episodes_range_end = episodes_range_end, episodes_range_start
                        download_episodes.extend(list(range(episodes_range_start, episodes_range_end + 1)))
                    if re.match(r'^\d+$', i):
                        download_episodes.append(int(i))
                if arg.download_mode != 'sn-range':
                    download_mode = 'range'

            download_episodes = list(set(download_episodes))
            download_episodes.sort()
            download_episodes = list(map(lambda x: str(x), download_episodes))

        if not arg.resolution:
            resolution = settings['download_resolution']
            print('未設定下載解析度, 將使用設定檔指定的畫質: ' + resolution + 'P')
        else:
            if arg.download_mode in ('sn-list', 'list'):
                err_print(0, '無效參數:', 'list 及 sn-list 模式無法通過命令列指定畫質', 1, no_sn=True, display_time=False)
                resolution = settings['download_resolution']
                print('將使用設定檔指定的畫質: ' + resolution + 'P')
            else:
                resolution = str(arg.resolution)
                print('指定下載解析度: ' + resolution + 'P')

        if arg.download_mode == "db":
            download_mode = "danmu"
            download_episodes = read_db_all()

        if arg.information_only:
            thread_limit = 1
            state.thread_limiter = threading.Semaphore(thread_limit)
        else:
            if arg.thread_limit:
                if arg.thread_limit > Config.get_max_multi_thread():
                    thread_limit = Config.get_max_multi_thread()
                else:
                    thread_limit = arg.thread_limit
            else:
                thread_limit = settings['multi-thread']

        if arg.user_command:
            user_command = True
        else:
            user_command = False

        if arg.danmu:
            danmu = True

        cookies.test()
        __cui(arg.sn, resolution, download_mode, thread_limit, download_episodes, save_dir, classify,
              get_info=arg.information_only, user_cmd=user_command, cui_danmu=danmu)
    else:
        run_daemon()


# Install the SIGINT/SIGTERM handlers at import time, matching the original
# module (aniGamerPlus.py:916-917) so Ctrl+C / SIGTERM behaviour is preserved
# wherever the daemon/CLI runs.
signal.signal(signal.SIGINT, user_exit)
signal.signal(signal.SIGTERM, user_exit)
