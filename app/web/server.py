#!/usr/bin/env python3
# -*- coding: utf-8 -*-
# @Author  : Miyouzi (original Server.py); refactored into app.web by local fork
"""The Flask dashboard, refactored from ``src/Server.py``.

Changes vs the original:

* ``from aniGamerPlus import Config, __cui, read_db_all, reset_db_status,
  redownload`` -> imports from :mod:`core.config` and :mod:`app.daemon`.
* The six ``Config.*`` runtime globals (``tasks_progress_rate`` / ``pending_tasks``
  / ``batch_download_paused`` / ``daemon_running`` / ``shutting_down`` /
  ``force_check_now``) -> the ONE shared :class:`AppState` (``daemon.state``).
* NEW routes ``GET /data/cookie`` (current cookie, masked) + ``POST /cookie``
  (write via :meth:`core.cookies.CookieStore.write`), mirroring the
  ``/data/sn_list`` + ``/sn_list`` pair.

``gevent.monkey.patch_all()`` is NOT done here — the shell/entry does it before
importing this module (the original did it at the top of Server.py, but with the
app/shell split the patch belongs to the entry layer; ``shells/desktop.py``
patches first).
"""

import json
import sys
import os
import re
import io
import ipaddress
import socket
import zipfile
import sqlite3
import threading
import subprocess
import shutil
import signal
import time
from datetime import datetime

from gevent import spawn
from flask import Flask, request, jsonify, send_file
from flask import render_template
from flask_basicauth import BasicAuth
import logging
from logging.handlers import TimedRotatingFileHandler
import mimetypes
import ssl
from gevent.pywsgi import WSGIServer

from core import config as Config
from core import queue_store
from core.history import HistoryStore
from core import backup as backup_archive
from core.logging import err_print
from app import daemon
from app import catalog
from app.daemon import __cui as cui
from app.daemon import read_db_all, reset_db_status, redownload, cookies
from app.daemon import delete_db_rows, sns_still_tracked
from app.web import guard

# Shared runtime state (progress / pending / flags) — the SAME object the daemon
# mutates. Read it through `daemon.state` so both layers stay coherent.
state = daemon.state
if state.history is None:
    state.history = HistoryStore()

# UTF-8 console I/O regardless of launcher (avoids cp950 UnicodeEncodeError).
try:
    sys.stdout.reconfigure(encoding='utf-8')
    sys.stderr.reconfigure(encoding='utf-8')
except Exception:
    pass

mimetypes.add_type('text/css', '.css')
mimetypes.add_type('application/x-javascript', '.js')
template_path = os.path.join(Config.get_web_dir(), 'templates')
static_path = os.path.join(Config.get_web_dir(), 'static')
app = Flask(__name__, template_folder=template_path, static_folder=static_path)
app.debug = False

# Logging setup
logger = logging.getLogger('AniGamerDownloader.web')
logging.basicConfig(level=logging.INFO)  # log access
web_log_path = os.path.join(Config.get_working_dir(), 'data', 'logs', 'web.log')
handler = TimedRotatingFileHandler(filename=web_log_path, when='midnight', backupCount=7, encoding='utf-8')
handler.suffix = '%Y-%m-%d.log'
handler.extMatch = re.compile(r'^\d{4}-\d{2}-\d{2}.log')
logger.addHandler(handler)
logger.propagate = False  # do not output to the console


app.logger.addHandler(handler)

# Read the list of config names the web needs
id_list_path = os.path.join(Config.get_web_dir(), 'static', 'js', 'settings_id_list.js')
with open(id_list_path, 'r', encoding='utf-8') as f:
    id_list = re.sub(r'(var id_list\s*=\s*|\s*\n?)', '', f.read()).replace('\'', '"')
    id_list = json.loads(id_list)


# ---------------------------------------------------------------------------
# Request guard + response headers (rules and rationale: app/web/guard.py).
# Registered at import time, so it runs BEFORE BasicAuth's own before_request.
# ---------------------------------------------------------------------------
_MACHINE_NAME = socket.gethostname()


@app.before_request
def _guard_request():
    if not guard.host_allowed(request.host, _MACHINE_NAME):
        return jsonify({'status': 403, 'error': 'host not allowed'}), 403
    if not guard.origin_allowed(request.method, request.headers.get('Origin'),
                                request.headers.get('Sec-Fetch-Site'), request.host):
        return jsonify({'status': 403, 'error': 'cross-site request refused'}), 403
    if request.method in guard.SAFE_METHODS and not guard.cross_site_read_allowed(
            request.headers.get('Sec-Fetch-Site'), request.headers.get('Sec-Fetch-Mode'),
            request.headers.get('Sec-Fetch-Dest')):
        return jsonify({'status': 403, 'error': 'cross-site read refused'}), 403
    return None


@app.after_request
def _security_headers(resp):
    resp.headers.setdefault('X-Content-Type-Options', 'nosniff')
    # The dashboard is never meant to be framed (clickjacking). A fuller CSP
    # (script-src etc.) is deliberately NOT set here: pywebview builds its JS
    # bridge with `new Function`, so it needs testing in the real desktop window.
    resp.headers.setdefault('X-Frame-Options', 'DENY')
    # The directives below touch neither script nor style nor images, so the
    # pywebview bridge and the data: SVGs are unaffected: no plugins, no
    # <base> hijack, forms only submit to this server (form method=dialog
    # does not navigate, so the dialogs are unaffected).
    resp.headers.setdefault('Content-Security-Policy',
                            "frame-ancestors 'none'; object-src 'none'; base-uri 'none'; form-action 'self'")
    resp.headers.setdefault('Referrer-Policy', 'strict-origin-when-cross-origin')
    # the dashboard never needs these device APIs
    resp.headers.setdefault('Permissions-Policy', 'camera=(), microphone=(), geolocation=()')
    # other sites may not load our responses as subresources
    resp.headers.setdefault('Cross-Origin-Resource-Policy', 'same-origin')
    return resp


def _theme():
    # rendered into <html data-theme>, so the first paint already has the right colours
    theme = daemon.settings.get('theme')
    return theme if theme in ('light', 'dark') else 'auto'


@app.route('/')
def home():
    return render_template('index.html', theme=_theme())


@app.route('/monitor')
def monitor():
    # single-page app; the SPA reads the path/hash and opens the monitor tab
    return render_template('index.html', theme=_theme())


@app.route('/data/config.json', methods=['GET'])
def config():
    settings = Config.read_settings()
    web_settings = {}
    for id in id_list:
        web_settings[id] = settings[id]  # only return the config the web needs

    # The two dir fields show what is STORED, not the effective value: while the
    # drive is offline read_settings substitutes data/bangumi, and a form loaded
    # with that would save it over the real path. `_dir_missing` lets the page
    # say so (the underscore keeps it out of id_list handling; it is not saved).
    raw_dirs = Config.read_raw_dirs()
    web_settings.update({k: v for k, v in raw_dirs.items() if k in web_settings})
    web_settings['_dir_missing'] = {k: bool(v) and not os.path.exists(v) for k, v in raw_dirs.items()}
    return jsonify(web_settings)


@app.route('/uploadConfig', methods=['POST'])
def recv_config():
    data = json.loads(request.get_data(as_text=True))
    Config.save_web_settings({id: data[id] for id in id_list})
    # Apply at once. The daemon only re-reads settings inside a non-paused batch
    # cycle, so while paused (the default at startup) queue downloads kept using
    # the settings from process start -- e.g. the old download dir.
    daemon.apply_settings(Config.read_settings())
    err_print(0, 'Dashboard', '通過 Web 控制臺更新了 config.json', no_sn=True, status=2)
    return '{"status":"200"}'


@app.route('/manualTask', methods=['POST'])
def manual_task():
    data = json.loads(request.get_data(as_text=True))
    settings = Config.read_settings()

    # download resolution
    if data['resolution'] not in ('360', '480', '540', '720', '1080'):
        resolution = settings['download_resolution']
    else:
        resolution = data['resolution']

    # download mode
    if data['mode'] not in ('single', 'latest', 'all', 'largest-sn'):
        mode = 'single'
    else:
        mode = data['mode']

    # download thread count
    if data['thread']:
        thread = int(data['thread'])
    else:
        thread = 1
    if thread > Config.get_max_multi_thread():
        thread_limit = Config.get_max_multi_thread()
    else:
        thread_limit = thread

    def run_cui():
        cui(data['sn'], resolution, mode, thread_limit, [], classify=data['classify'], realtime_show=False,
            cui_danmu=data['danmu'], standalone=False)

    server = threading.Thread(target=run_cui)
    err_print(0, 'Dashboard', '通過 Web 控制臺下達了手動任務', no_sn=True, status=2)
    server.start()  # start the manual-task thread
    return '{"status":"200"}'


@app.route('/data/sn_list', methods=['GET'])
def show_sn_list():
    return Config.get_sn_list_content()


@app.route('/data/cookie', methods=['GET'])
def show_cookie():
    # Return the current cookie.txt content for GUI editing, masking sensitive values
    # (only to confirm whether it is set / which keys exist).
    # Mirrors /data/sn_list. Returns an empty string if the file is not found.
    path = Config.cookie_path
    if not os.path.exists(path) or os.path.getsize(path) == 0:
        return jsonify({'masked': ''})
    with open(path, 'r', encoding='utf-8') as f:
        raw = f.read().strip()
    # Mask: for each key=value, only show the first and last 2 chars of value, replacing the middle with ***.
    masked_parts = []
    for part in raw.split('; '):
        if '=' in part:
            k, v = part.split('=', 1)
            if len(v) > 4:
                v = v[:2] + '***' + v[-2:]
            else:
                v = '***'
            masked_parts.append(k + '=' + v)
        else:
            masked_parts.append(part)
    # Only return the masked value; the raw cookie is never sent to the browser (avoids leaking sensitive credentials in DevTools/the network layer).
    return jsonify({'masked': '; '.join(masked_parts)})


@app.route('/cookie', methods=['POST'])
def set_cookie():
    # GUI writes the cookie: write the pasted Cookie: header string into cookie.txt (via CookieStore.write).
    # Mirrors /sn_list. After writing, CookieStore resets its in-memory cache and re-parses on the next read().
    # An empty body only clears it when asked to (?clear=1): the editor's text box
    # is blank whenever no new cookie was pasted.
    data = request.get_data(as_text=True)
    if not data.strip() and request.args.get('clear') != '1':
        return jsonify({'status': 400, 'error': '沒有收到 cookie 內容，原有 cookie 未更動。'}), 400
    cookies.write(data)
    err_print(0, 'Dashboard', '通過 Web 控制臺更新了 cookie', no_sn=True, status=2)
    return '{"status":"200"}'


@app.route('/data/tasks_progress_json', methods=['GET'])
def tasks_progress_json():
    # Polling endpoint: active = tasks currently downloading/parsing (have a progress bar);
    # pending = scheduled tasks still waiting for a concurrency slot;
    # queue = the manual queue, staged by the operator and not started yet.
    # The queue is served from memory, so adding it costs the poll nothing.
    # batch = the pause state, so an auto-pause shows up within one poll instead of
    # only when the operator next switches tabs.
    return jsonify({'active': state.tasks_progress_rate,
                    'pending': state.pending_tasks,
                    'queue': queue_store.store.list(),
                    'cancelling': state.cancelling(),
                    'history_rev': state.history.rev,
                    'batch': _batch_state()})


@app.route('/data/history', methods=['GET'])
def history_list():
    return jsonify({'rev': state.history.rev, 'items': state.history.list()})


@app.route('/history/clear', methods=['POST'])
def history_clear():
    return jsonify({'status': 200, 'removed': state.history.clear()})


@app.route('/task/cancel', methods=['POST'])
def task_cancel():
    # Stop one running download, or drop one that is still waiting.
    sn = _int_or_none((request.get_json(silent=True) or {}).get('sn'))
    result = daemon.cancel_task(sn) if sn is not None else None
    if result is None:
        return jsonify({'status': 409, 'error': '這個任務已經結束，或正在解析，請稍後再試。'}), 409
    return jsonify({'status': 200, 'result': result})


def _tail_lines(path, n):
    # Read the last n lines of a UTF-8 text file by seeking from the end in blocks,
    # so a whole day's log is never loaded into memory. Returns decoded lines
    # (newlines stripped), oldest-first. Missing file -> empty list.
    if not os.path.isfile(path):
        return []
    n = max(1, min(int(n), 2000))
    block = 8192
    data = b''
    with open(path, 'rb') as f:
        f.seek(0, os.SEEK_END)
        pos = f.tell()
        # read backwards until we have n+1 newlines (so the n-th line is complete) or reach the start
        while pos > 0 and data.count(b'\n') <= n:
            read_size = min(block, pos)
            pos -= read_size
            f.seek(pos)
            data = f.read(read_size) + data
    return data.decode('utf-8', errors='replace').splitlines()[-n:]


@app.route('/data/log_tail', methods=['GET'])
def log_tail():
    # Live-log polling for the monitor page: tail today's download log
    # (data/logs/YYYY-MM-DD.log — the file the daemon's err_print always writes).
    # `lines` = how many trailing lines to return (default 300, capped at 2000).
    try:
        n = int(request.args.get('lines', 300))
    except (TypeError, ValueError):
        n = 300
    name = datetime.now().strftime('%Y-%m-%d') + '.log'
    path = os.path.join(Config.logs_dir, name)
    return jsonify({'file': name, 'exists': os.path.isfile(path), 'lines': _tail_lines(path, n)})


@app.route('/sn_list', methods=['POST'])
def set_sn_list():
    data = request.get_data(as_text=True)
    Config.write_sn_list(data)
    err_print(0, 'Dashboard', '通過 Web 控制臺更新了 sn_list', no_sn=True, status=2)
    # Saved as typed either way; `warnings` lists the lines the parser will skip
    # or reinterpret (typo'd mode, a URL instead of an sn, a duplicate).
    return jsonify({'status': '200', 'warnings': Config.lint_sn_list(data)})


# ============================================================================
# 探索 (catalog): anonymous, throttled, cached reads of the site's public pages.
# Every POST below is one button press; GETs never touch the network.
# Rules: app/catalog.py docstring.
# ============================================================================

def _catalog_call(fn):
    try:
        return jsonify(fn())
    except catalog.CatalogError as e:
        return jsonify({'error': str(e)}), 502


def _int_or_none(value):
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


@app.route('/catalog/cache', methods=['GET'])
def catalog_cache():
    return jsonify(catalog.snapshot())


@app.route('/catalog/schedule', methods=['POST'])
def catalog_schedule():
    body = request.get_json(silent=True) or {}
    return _catalog_call(lambda: catalog.schedule(force=bool(body.get('force'))))


@app.route('/catalog/list', methods=['POST'])
def catalog_list():
    b = request.get_json(silent=True) or {}
    return _catalog_call(lambda: catalog.anime_list(
        tags=str(b.get('tags') or ''), category=str(b.get('category') or ''),
        target=str(b.get('target') or ''), sort=b.get('sort', 2), page=b.get('page', 1),
        force=bool(b.get('force'))))


@app.route('/catalog/meta', methods=['POST'])
def catalog_meta():
    b = request.get_json(silent=True) or {}
    sn, ref_sn = _int_or_none(b.get('sn')), _int_or_none(b.get('ref_sn'))
    if sn is None and ref_sn is None:
        return jsonify({'error': '沒有指定 sn'}), 400
    return _catalog_call(lambda: catalog.meta(sn=sn, ref_sn=ref_sn, force=bool(b.get('force'))))


@app.route('/catalog/follow', methods=['POST'])
def catalog_follow():
    b = request.get_json(silent=True) or {}
    sn, ref_sn = _int_or_none(b.get('sn')), _int_or_none(b.get('ref_sn'))
    if sn is None and ref_sn is None:
        return jsonify({'error': '沒有指定 sn'}), 400

    def run():
        video_sn = sn if sn is not None else catalog.resolve_ref(ref_sn)
        added = catalog.follow(video_sn, str(b.get('name') or ''))
        return {'sn': video_sn, 'added': added}
    return _catalog_call(run)


@app.route('/catalog/full/start', methods=['POST'])
def catalog_full_start():
    return jsonify({'started': catalog.start_full_catalog(), 'job': catalog.full_job_status()})


@app.route('/catalog/full/cancel', methods=['POST'])
def catalog_full_cancel():
    catalog.cancel_full_catalog()
    return jsonify({'job': catalog.full_job_status()})


@app.route('/catalog/full/status', methods=['GET'])
def catalog_full_status():
    return jsonify({'job': catalog.full_job_status()})


# ============================================================================
# DB inventory view / reset / download now (Feature 1) + batch-download pause (Feature 2)
# ============================================================================

def _ffprobe_ok(path, exe):
    # Deep-verify using the resolved ffprobe path: parses successfully and duration > 0 is treated as complete.
    try:
        p = subprocess.run(
            [exe, '-v', 'error', '-show_entries', 'format=duration',
             '-of', 'default=noprint_wrappers=1:nokey=1', path],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=60,
            creationflags=(0x08000000 if os.name == 'nt' else 0))
        if p.returncode != 0:
            return False
        duration = float(p.stdout.decode('utf-8', 'ignore').strip() or 0)
        return duration > 0
    except Exception:
        return False


def _episode_state(r):
    # Annotate one db record: whether the file exists / actual size / status.
    path = r['local_file_path']
    db_size = r['file_size'] or 0
    exists = bool(path) and os.path.exists(path)
    actual_mb = 0
    if exists:
        try:
            actual_mb = int(os.path.getsize(path) / float(1024 * 1024))
        except OSError:
            exists = False

    if r['status'] == 1:
        if not exists:
            state_ = 'missing'
        elif db_size > 0 and actual_mb < db_size * 0.98:
            state_ = 'suspect'  # size quick-filter suspicious, needs ffprobe re-verification
        else:
            state_ = 'ok'
    elif r['status'] == 2:
        # Terminal skip (see core.db.STATUS_SKIPPED): the site never offered a
        # resolution at or above min_resolution. Keep showing 'ok' if a file is
        # somehow there from an earlier settings regime.
        state_ = 'ok' if exists else 'skipped'
    else:
        state_ = 'ok' if exists else 'not_downloaded'

    return {
        'sn': r['sn'], 'episode': r['episode'], 'title': r['title'],
        'resolution': r['resolution'], 'db_size': db_size, 'actual_size': actual_mb,
        'exists': exists, 'status': r['status'], 'state': state_,
        # recorded destination (empty for rows that never finished a download);
        # the queue shows it so you can see where an item will land
        'path': path or '',
    }


def _episode_sort_key(ep):
    # Episode sort: pure numbers sort by value, non-numeric (movies/specials) go last
    s = str(ep.get('episode', ''))
    m = re.match(r'^\d+', s)
    return (0, int(m.group())) if m else (1, s)


@app.route('/data/db_inventory', methods=['GET'])
def db_inventory():
    # Group all db records by anime, with a file-exists/size quick-filter status (no ffprobe, so fast).
    series = {}
    for r in read_db_all():
        name = r['anime_name'] or '(未分類)'
        series.setdefault(name, []).append(_episode_state(r))
    result = []
    for name in sorted(series.keys()):
        eps = sorted(series[name], key=_episode_sort_key)
        counts = {'ok': 0, 'missing': 0, 'suspect': 0, 'not_downloaded': 0, 'skipped': 0}
        for e in eps:
            counts[e['state']] = counts.get(e['state'], 0) + 1
        result.append({'anime_name': name, 'episodes': eps, 'counts': counts})
    return jsonify(result)


@app.route('/db_verify', methods=['POST'])
def db_verify():
    # Run ffprobe deep verification on the given sn list, return {sn: 'ok'|'corrupt'|'missing'}
    data = json.loads(request.get_data(as_text=True))
    sns = {int(s) for s in data.get('sns', [])}
    exe = shutil.which('ffprobe')  # resolve once; if not on PATH report no_ffprobe (must not be misjudged as corrupt)
    rows = {r['sn']: r for r in read_db_all()}
    results = {}
    for sn in sns:
        r = rows.get(sn)
        path = r['local_file_path'] if r else None
        if not path or not os.path.exists(path):
            results[sn] = 'missing'
        elif not exe:
            results[sn] = 'no_ffprobe'
        else:
            results[sn] = 'ok' if _ffprobe_ok(path, exe) else 'corrupt'
    return jsonify(results)


@app.route('/db_reset', methods=['POST'])
def db_reset():
    # Reset (status->0) one episode or a whole series (multiple sn), without deleting files
    data = json.loads(request.get_data(as_text=True))
    sns = [int(s) for s in data.get('sns', [])]
    for sn in sns:
        reset_db_status(sn)
    err_print(0, 'Dashboard', '透過 Web 重置了 ' + str(len(sns)) + ' 集的下載狀態', no_sn=True, status=2)
    return jsonify({'status': 200, 'count': len(sns)})


@app.route('/db_redownload', methods=['POST'])
def db_redownload():
    # Immediately re-download one episode or a whole series (multiple sn), writing the db when done. Runs in the background; progress is visible on the monitor page.
    data = json.loads(request.get_data(as_text=True))
    sns = [int(s) for s in data.get('sns', [])]

    def run_redownload():
        for sn in sns:
            try:
                redownload(sn)
            except Exception as e:
                err_print(sn, '重新下載', '任務異常, 跳過此集繼續: ' + str(e), status=1)

    threading.Thread(target=run_redownload, daemon=True).start()
    err_print(0, 'Dashboard', '透過 Web 立即下載 ' + str(len(sns)) + ' 集', no_sn=True, status=2)
    return jsonify({'status': 200, 'count': len(sns)})


# ---------------------------------------------------------------------------
# Manual download queue
#
# Staging area between "I picked something" and "start downloading it". The
# dashboard lists what is staged; nothing here touches the network until
# /queue/start dispatches it down the SAME two paths the immediate buttons used
# (redownload for db rows, __cui for one-off tasks).
# ---------------------------------------------------------------------------

def _clean_manual_options(data):
    """Validate one-off task options, falling back to config. Same rules as /manualTask."""
    settings = Config.read_settings()

    resolution = data.get('resolution')
    if resolution not in ('360', '480', '540', '720', '1080'):
        resolution = settings['download_resolution']

    mode = data.get('mode')
    if mode not in ('single', 'latest', 'all', 'largest-sn'):
        mode = 'single'

    try:
        thread = int(data.get('thread') or 1)
    except (TypeError, ValueError):
        thread = 1
    thread = min(max(thread, 1), Config.get_max_multi_thread())

    return {
        'resolution': resolution,
        'mode': mode,
        'thread': thread,
        'classify': bool(data.get('classify', True)),
        'danmu': bool(data.get('danmu', False)),
    }


def _dispatch_queue_items(items):
    """Run staged items one after another on a background thread.

    Register every item in ``state.pending_tasks`` (the same registry the
    daemon's scheduler uses) and keep it there for the WHOLE run, popping only
    when the item is finished. Between pressing 開始 and the first byte an item
    is invisible otherwise: ``redownload``/``__cui`` block on
    ``state.thread_limiter`` while another download holds the slot, and then
    spend the parse phase with no entry in ``tasks_progress_rate`` yet. Popping
    at dispatch time made both of those windows show nothing at all. The poll
    endpoint dual-writes, and the dashboard drops anything present in ``active``,
    so an item that reaches the progress bar is never listed twice.
    """
    for item in items:
        sn = int(item.get('sn'))
        state.clear_cancel(sn)  # a leftover from an earlier run must not stop this one
        # never clobber an entry the daemon's own scheduler already owns
        state.pending_tasks.setdefault(sn, {
            'name': item.get('title') or '',
            'episode': '',
            # the daemon's own pending items wait purely on the concurrency cap;
            # these may also still be parsing, so say something true for both
            'status': '準備中（解析或等待下載槽）',
        })

    def run_one(item):
        sn = item.get('sn')
        if item.get('kind') == 'manual':
            if state.is_cancelled(sn):
                daemon.finish_cancelled(sn, item.get('title'))
                return queue_store.OUTCOME_NEUTRAL
            if daemon.disk_space_problem():
                return queue_store.OUTCOME_BLOCKED
            o = item.get('options') or {}
            # standalone=False: share the daemon's limiter instead of replacing it.
            # __cui always leaves through sys.exit; run_items turns that into an
            # outcome, so the return below is never reached.
            stops = state.account_stops
            try:
                cui(sn, o.get('resolution'), o.get('mode'), o.get('thread'), [],
                    classify=o.get('classify', True), realtime_show=False,
                    cui_danmu=o.get('danmu', False), standalone=False)
            except SystemExit:
                if state.account_stops != stops:
                    return queue_store.OUTCOME_BLOCKED  # the items after it would fail the same way
                raise
            finally:
                state.clear_cancel(sn)
            return queue_store.OUTCOME_NEUTRAL
        return redownload(sn)

    try:
        limit = int(daemon.settings.get('auto_pause_after_failures') or 0)
    except (TypeError, ValueError):
        limit = 0

    def requeue(rest):
        # one the operator cancelled while it waited must not come back as staged
        for item in rest:
            if state.is_cancelled(item.get('sn')):
                state.clear_cancel(item.get('sn'))
                queue_store.store.finish(item.get('id'))
        queue_store.store.unstart(rest)

    def run():
        # The store still holds every one of these as STARTED (see QueueStore.take):
        # on_done forgets each as it ends, and whatever never ran goes back to
        # being staged -- so a shutdown or crash mid-run loses nothing.
        queue_store.run_items(items, run_one, state.pending_tasks,
                              failure_limit=limit, requeue=requeue,
                              on_done=lambda item: queue_store.store.finish(item.get('id')))

    threading.Thread(target=run, daemon=True).start()


@app.route('/data/queue', methods=['GET'])
def queue_list():
    return jsonify({'items': queue_store.store.list()})


@app.route('/queue/add', methods=['POST'])
def queue_add():
    # body: {items: [{kind: 'db'|'manual', sn, title, options}]}
    data = json.loads(request.get_data(as_text=True))
    settings = Config.read_settings()
    entries = []
    for raw in data.get('items', []):
        entry = dict(raw)
        if entry.get('kind') == 'manual':
            entry['options'] = _clean_manual_options(entry.get('options') or {})
        # A db row that already finished once carries the real file path. Anything
        # else (never downloaded, or a one-off task) only knows the destination
        # folder -- bangumi_dir, already resolved (and fallback-checked) by
        # read_settings. Flagged so the UI can say which it is.
        if entry.get('path'):
            entry['path_exact'] = True
        else:
            entry['path'] = settings['bangumi_dir']
            entry['path_exact'] = False
        entries.append(entry)

    added, replaced = queue_store.store.add(entries)
    err_print(0, 'Dashboard', '加入下載佇列 %d 項%s'
              % (added, ('（更新 %d 項）' % replaced) if replaced else ''),
              no_sn=True, status=2)
    return jsonify({'status': 200, 'added': added, 'replaced': replaced,
                    'items': queue_store.store.list()})


@app.route('/queue/remove', methods=['POST'])
def queue_remove():
    data = json.loads(request.get_data(as_text=True))
    removed = queue_store.store.remove(data.get('ids', []))
    return jsonify({'status': 200, 'removed': removed,
                    'items': queue_store.store.list()})


@app.route('/queue/start', methods=['POST'])
def queue_start():
    # body: {ids: [...]}; an empty/absent list starts the whole queue.
    data = json.loads(request.get_data(as_text=True))
    wanted = data.get('ids') or None
    problem = daemon.disk_space_problem()
    if problem:
        return jsonify({'status': 409, 'error': problem + '。清出空間，或到「設定」調低下限。'}), 409
    items = queue_store.store.take(wanted)
    # `skipped` = asked for but left staged because the same item is still running
    # from an earlier 開始 (the store allows one started entry per id).
    running = set(queue_store.store.running_ids())
    left = queue_store.store.list()
    skipped = len([i for i in left if i['id'] in running and (wanted is None or i['id'] in wanted)])
    if not items:
        return jsonify({'status': 200, 'started': 0, 'skipped': skipped, 'items': left})

    try:
        _dispatch_queue_items(items)
    except Exception:
        # nothing got dispatched: do not leave these hidden as "started"
        for item in items:
            try:
                state.pending_tasks.pop(int(item.get('sn')), None)
            except (TypeError, ValueError):
                pass
        queue_store.store.unstart(items)
        raise
    err_print(0, 'Dashboard', '開始下載佇列中的 ' + str(len(items)) + ' 項',
              no_sn=True, status=2)
    return jsonify({'status': 200, 'started': len(items), 'skipped': skipped,
                    'items': queue_store.store.list()})


@app.route('/queue/clear', methods=['POST'])
def queue_clear():
    removed = queue_store.store.clear()
    return jsonify({'status': 200, 'removed': removed, 'items': []})


def _batch_state():
    # The batch-download pause state (and WHY it is paused), plus whether the
    # daemon is running (pause has no effect in app-only mode).
    return {'paused': state.batch_download_paused,
            'daemon': state.daemon_running,
            'reason': state.pause_reason,
            'failures': state.consecutive_failures,
            'detail': state.pause_detail,
            'last_failure': state.last_failure}


@app.route('/batch/status', methods=['GET'])
def batch_status():
    return jsonify(_batch_state())


@app.route('/batch/pause', methods=['POST'])
def batch_pause():
    state.pause('user')
    err_print(0, 'Dashboard', '透過 Web 暫停了批次下載', no_sn=True, status=2)
    return jsonify({'status': 200, 'paused': True})


@app.route('/batch/resume', methods=['POST'])
def batch_resume():
    # Also clears the failure streak: resuming is the operator saying "I looked
    # at it", so the auto-pause guard gets a full budget again.
    state.clear_pause()
    err_print(0, 'Dashboard', '透過 Web 恢復了批次下載', no_sn=True, status=2)
    return jsonify({'status': 200, 'paused': False})


@app.route('/daemon/check_now', methods=['POST'])
def daemon_check_now():
    # Check now: make the daemon skip the remaining cooldown and scan sn_list once
    # immediately. This is an explicit "go online now", so it also lifts a pause --
    # otherwise the daemon would wake up, see the flag and skip, doing nothing.
    resumed = state.batch_download_paused
    if resumed:
        state.clear_pause()
    state.force_check_now = True
    err_print(0, 'Dashboard',
              '透過 Web 觸發立即檢查' + ('（同時解除暫停）' if resumed else ''), no_sn=True, status=2)
    return jsonify({'status': 200, 'resumed': resumed})


@app.route('/doctor', methods=['POST'])
def doctor_route():
    # On-demand site health check. Fires ONE real parse request to 動畫瘋 (same
    # traffic as a manual lookup) — never scheduled. Works in app-only mode too
    # (no daemon gate). The blocking network I/O yields under gevent, so the rest
    # of the dashboard stays responsive while it runs.
    body = request.get_json(silent=True) or {}
    sn = body.get('sn')
    if sn in ('', None):
        sn = None
    err_print(0, 'Dashboard', '透過 Web 觸發網站健檢', no_sn=True, status=2)
    try:
        result = daemon.doctor(sn)
    except Exception as e:
        result = {'sn': sn, 'ok': False, 'steps': [], 'first_broken': None,
                  'diag': None, 'error': '健檢執行失敗：' + str(e)}
    return jsonify(result)


@app.route('/data/cookie_state', methods=['GET'])
def cookie_state():
    # Passive login indicator: does cookie.txt still LOOK like a logged-in cookie?
    # Zero network traffic. This cannot prove the server still accepts the account
    # and says nothing about VIP — POST /account_check does that.
    keys = cookies.key_names()
    path = cookies.cookie_path
    invalid_path = path.replace('cookie.txt', 'invalid_cookie.txt')
    mtime = None
    if os.path.exists(path):
        try:
            mtime = datetime.fromtimestamp(os.path.getmtime(path)).strftime('%Y-%m-%d %H:%M:%S')
        except OSError:
            mtime = None
    return jsonify({
        'logged_in': cookies.looks_logged_in(),
        'key_count': len(keys),
        'mtime': mtime,
        'has_invalid_backup': os.path.exists(invalid_path),
    })


@app.route('/data/db_missing_preview', methods=['GET'])
def db_missing_preview():
    # Read-only preview for the global "purge missing records" button: every row
    # recorded as downloaded (status==1) whose file is no longer where the db says
    # it is. Deletes nothing — the UI shows this first and asks for confirmation.
    groups = {}
    all_sns = []
    for r in read_db_all():
        ep = _episode_state(r)
        if ep['state'] != 'missing':
            continue
        name = r['anime_name'] or '(未分類)'
        groups.setdefault(name, []).append(ep['sn'])
        all_sns.append(ep['sn'])
    tracked, unresolved = sns_still_tracked(all_sns)
    series = [{'anime_name': n, 'count': len(s), 'sns': sorted(s)}
              for n, s in sorted(groups.items())]
    return jsonify({'total': len(all_sns), 'sns': sorted(all_sns), 'series': series,
                    'in_sn_list': tracked, 'unresolved_sn_list': unresolved})


@app.route('/db_delete', methods=['POST'])
def db_delete():
    # Remove records from the db entirely. NEVER touches files on disk.
    # Guard: if any sn is still tracked by sn_list the next scan would re-insert
    # and re-download it, so refuse with 409 until the caller re-sends with
    # {"confirmed": true} after showing the user which ones those are.
    data = json.loads(request.get_data(as_text=True))
    sns = [int(s) for s in data.get('sns', [])]
    if not sns:
        return jsonify({'status': 200, 'count': 0})
    tracked, unresolved = sns_still_tracked(sns)
    if (tracked or unresolved) and not data.get('confirmed'):
        return jsonify({'status': 409, 'in_sn_list': tracked,
                        'unresolved_sn_list': unresolved, 'count': 0})
    deleted = delete_db_rows(sns)
    err_print(0, 'Dashboard', '透過 Web 移除了 ' + str(deleted) + ' 筆資料庫紀錄(未刪除任何檔案)',
              no_sn=True, status=2)
    return jsonify({'status': 200, 'count': deleted})


@app.route('/account_check', methods=['POST'])
def account_check_route():
    # On-demand account health check: is this cookie still accepted, and is it VIP?
    # Fires ONE real request pair (deviceid + token.php) to 動畫瘋 — never scheduled.
    # Works in app-only mode too (no daemon gate).
    body = request.get_json(silent=True) or {}
    sn = body.get('sn')
    if sn in ('', None):
        sn = None
    err_print(0, 'Dashboard', '透過 Web 觸發帳號健檢', no_sn=True, status=2)
    try:
        result = daemon.account_check(sn)
    except Exception as e:
        result = {'sn': sn, 'ok': False, 'logged_in': False,
                  'cookie_looks_logged_in': cookies.looks_logged_in(),
                  'guest_session': True, 'vip': None, 'detail': '',
                  'error': '健檢執行失敗：' + str(e)}
    return jsonify(result)


@app.route('/backup', methods=['GET'])
def backup():
    # One-click backup / new-PC migration: bundle the 4 irreplaceable state files
    # into an in-memory zip. INCLUDES cookie.txt (an account secret) — the 設定
    # tab warns about it. aniGamer.db is captured via sqlite serialize() so an
    # in-flight daemon write can't hand back a torn copy.
    buf = _backup_zip()
    ts = datetime.now().strftime('%Y%m%d-%H%M%S')
    err_print(0, 'Dashboard', '透過 Web 匯出備份 zip', no_sn=True, status=2)
    return send_file(buf, mimetype='application/zip', as_attachment=True,
                     download_name='AniGamerDownloader-backup-' + ts + '.zip')


def _backup_zip():
    # The four state files as an in-memory zip (shared by /backup and the
    # pre-restore safety copy).
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, 'w', zipfile.ZIP_DEFLATED) as zf:
        for path, arcname in ((Config.config_path, 'config.json'),
                              (Config.cookie_path, 'cookie.txt'),
                              (Config.sn_list_path, 'sn_list.txt')):
            if os.path.isfile(path):
                zf.write(path, arcname)
        if os.path.isfile(daemon.db_path):
            try:
                con = sqlite3.connect(daemon.db_path)
                try:
                    zf.writestr('aniGamer.db', con.serialize())  # consistent snapshot
                finally:
                    con.close()
            except Exception as e:
                err_print(0, '備份', 'aniGamer.db 快照失敗: ' + str(e), no_sn=True, status=1)
    buf.seek(0)
    return buf


@app.route('/restore', methods=['POST'])
def restore():
    # The other half of /backup: replace config / cookie / sn_list / db with the
    # ones in an uploaded backup zip (request body = the zip). Validation lives in
    # core/backup.py and rejects the whole upload if any member is not what its
    # name says. Refused while anything is downloading or the batch is running --
    # the db must not be swapped under a writer. The current files are saved to
    # data/pre-restore.bak-<ts>.zip first, so a wrong restore can be undone.
    if state.tasks_progress_rate or state.pending_tasks or queue_store.store.running_ids():
        return jsonify({'status': 409, 'error': '有下載正在進行或等待中，請等它們結束再還原。'}), 409
    if state.daemon_running and not state.batch_download_paused:
        return jsonify({'status': 409, 'error': '請先在儀表板暫停自動批次，再還原。'}), 409
    if (request.content_length or 0) > backup_archive.MAX_ARCHIVE_BYTES:
        return jsonify({'status': 413, 'error': '檔案太大，不像是本程式的備份。'}), 413
    try:
        files = backup_archive.read_archive(request.get_data())
    except backup_archive.RestoreError as e:
        return jsonify({'status': 400, 'error': str(e)}), 400

    pre_name = 'pre-restore.bak-' + datetime.now().strftime('%Y%m%d-%H%M%S') + '.zip'
    with open(os.path.join(Config.data_dir, pre_name), 'wb') as f:
        f.write(_backup_zip().getvalue())

    targets = {'aniGamer.db': daemon.db_path, 'config.json': Config.config_path,
               'sn_list.txt': Config.sn_list_path, 'cookie.txt': Config.cookie_path}
    restored = []
    try:
        for name in ('aniGamer.db', 'config.json', 'sn_list.txt', 'cookie.txt'):  # db first: likeliest to be locked
            if name in files:
                Config.atomic_write_bytes(targets[name], files[name])
                restored.append(name)
    except OSError as e:
        err_print(0, 'Dashboard', '還原備份中斷: ' + str(e), no_sn=True, status=1)
        return jsonify({'status': 500, 'restored': restored, 'pre_restore': pre_name,
                        'error': '寫入失敗：' + str(e) + '。已還原：' + ('、'.join(restored) or '無')
                                 + '；還原前的檔案在 data/' + pre_name}), 500

    # drop what this process still holds from the old files
    cookies.cookie = None
    daemon.apply_settings(Config.read_settings())
    daemon.sn_dict = Config.read_sn_list()
    err_print(0, 'Dashboard', '透過 Web 還原備份: ' + ', '.join(restored)
              + ' (還原前的檔案存為 ' + pre_name + ')', no_sn=True, status=2)
    return jsonify({'status': 200, 'restored': restored, 'pre_restore': pre_name})


def _delayed_shutdown():
    # Let the HTTP response be sent first, then terminate the whole process.
    time.sleep(0.4)
    os.kill(os.getpid(), signal.SIGTERM)


@app.route('/shutdown', methods=['POST'])
def shutdown():
    # Stop the whole program (daemon + web).
    state.shutting_down = True
    err_print(0, 'Dashboard', '透過 Web 控制臺請求停止程式', no_sn=True, status=2)
    spawn(_delayed_shutdown)
    return jsonify({'status': 200})


def _ensure_self_signed_cert(crt_path, key_path):
    """Make sure a self-signed localhost cert/key pair exists at the given paths.

    The cert is deliberately NOT shipped in the repo (a private key has no place
    in a public tree), so it is generated on demand the first time SSL is turned
    on. Returns True if a usable pair is present afterwards, False if generation
    failed — the caller then falls back to plain HTTP.
    """
    if os.path.isfile(crt_path) and os.path.isfile(key_path):
        return True
    try:
        from datetime import datetime, timedelta
        from cryptography import x509
        from cryptography.x509.oid import NameOID
        from cryptography.hazmat.primitives import hashes, serialization
        from cryptography.hazmat.primitives.asymmetric import rsa

        os.makedirs(os.path.dirname(crt_path), exist_ok=True)
        key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, u'localhost')])
        now = datetime.utcnow()
        cert = (
            x509.CertificateBuilder()
            .subject_name(name).issuer_name(name)
            .public_key(key.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(now - timedelta(days=1))
            .not_valid_after(now + timedelta(days=3650))
            .add_extension(x509.SubjectAlternativeName([x509.DNSName(u'localhost')]),
                           critical=False)
            .sign(key, hashes.SHA256())
        )
        with open(key_path, 'wb') as f:
            f.write(key.private_bytes(
                encoding=serialization.Encoding.PEM,
                format=serialization.PrivateFormat.TraditionalOpenSSL,
                encryption_algorithm=serialization.NoEncryption()))
        with open(crt_path, 'wb') as f:
            f.write(cert.public_bytes(serialization.Encoding.PEM))
        err_print(0, 'SSL 憑證', '已自動產生自簽憑證 -> %s' % os.path.dirname(crt_path),
                  no_sn=True, status=2)
        return True
    except Exception as e:
        err_print(0, 'SSL 憑證', '自動產生自簽憑證失敗, 改用 HTTP: %s' % e,
                  no_sn=True, status=1)
        return False


def _exposed_without_auth(dashboard):
    # True when the web UI listens beyond loopback with no real password: BasicAuth
    # off, or still the shipped 'admin' default. Anyone on the LAN could then read
    # the cookie (/backup) or change settings. Pure, so it can be checked offline.
    host = str(dashboard.get('host', '')).strip()
    if host.lower() == 'localhost':
        return False
    try:
        if ipaddress.ip_address(host).is_loopback:
            return False
    except ValueError:
        pass  # a hostname we can't classify: treat it as exposed
    return (not dashboard.get('BasicAuth') or not dashboard.get('password')
            or dashboard.get('password') == 'admin')


def run():
    settings = Config.read_settings()  # read config

    if _exposed_without_auth(settings['dashboard']):
        err_print(0, 'Dashboard', 'Web 控制臺監聽 ' + str(settings['dashboard']['host'])
                  + ' (非本機) 但未設定密碼 — 區網內任何人都能讀取 cookie、修改設定。'
                  + '請在 config.json 的 dashboard 開啟 BasicAuth 並改掉預設密碼 admin，或把 host 改回 127.0.0.1。',
                  no_sn=True, status=1)

    if settings['dashboard']['BasicAuth']:
        # BasicAuth config.
        app.config['BASIC_AUTH_USERNAME'] = settings['dashboard']['username']  # BasicAuth user
        app.config['BASIC_AUTH_PASSWORD'] = settings['dashboard']['password']  # BasicAuth password
        app.config['BASIC_AUTH_FORCE'] = True  # site-wide auth
        BasicAuth(app)

    port = settings['dashboard']['port']
    host = settings['dashboard']['host']

    ssl_ok = False
    if settings['dashboard']['SSL']:
        # SSL config. The cert lives under the WRITABLE data dir (beside config/db),
        # NOT in web/ — web/ is read-only when frozen, and the key must never be
        # committed. Generate a self-signed localhost pair on demand if missing.
        ssl_path = os.path.join(Config.get_working_dir(), 'data', 'sslkey')
        ssl_crt = os.path.join(ssl_path, 'server.crt')
        ssl_key = os.path.join(ssl_path, 'server.key')
        ssl_ok = _ensure_self_signed_cert(ssl_crt, ssl_key)

    if ssl_ok:
        server = WSGIServer((host, port), app, certfile=ssl_crt, keyfile=ssl_key)

        wrap_socket = server.wrap_socket
        wrap_socket_and_handle = server.wrap_socket_and_handle

        # Handle errors when some browsers (e.g. Chrome) try to access via SSL v3
        def my_wrap_socket(sock, **_kwargs):
            try:
                return wrap_socket(sock, **_kwargs)
            except ssl.SSLError:
                pass

        # This method depends on the return value above, so it also errors when accessing via SSL v3
        def my_wrap_socket_and_handle(client_socket, address):
            try:
                return wrap_socket_and_handle(client_socket, address)
            except AttributeError:
                pass

        server.wrap_socket = my_wrap_socket
        server.wrap_socket_and_handle = my_wrap_socket_and_handle

    else:
        server = WSGIServer((host, port), app)

    server.serve_forever()


if __name__ == '__main__':
    run()
