#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""探索: anonymous, throttled, cached reads of the site's public catalog pages.

Rules (the ban-avoidance policy in CLAUDE.md applies here too):

* **Anonymous and isolated.** Plain ``requests`` calls with NO cookie jar and
  no account session -- nothing here touches ``core.engine`` or ``cookie.txt``.
  If this traffic is ever throttled, the download account is not involved.
* **Only on request.** Nothing is scheduled and nothing runs at startup; every
  network call is the direct result of a button in the 探索 panel.
* **Slow.** One request at a time, at least :data:`MIN_INTERVAL` seconds apart,
  no retries. A failure stops (the full-catalog job stops at the first one) and
  the raw response is dumped to ``data/logs/diag/``.
* **Cached.** ``data/catalog_cache.json``; a fresh cache entry is served without
  any request unless the caller passes ``force=True`` (the 重新讀取 buttons).

Parsing is in :mod:`core.catalog` (pure, unit-tested).
"""

import json
import os
import threading
import time

import requests
from urllib.parse import urlencode

from core import catalog as parse
from core import config as Config
from core.logging import dump_diag, err_print

MIN_INTERVAL = 3.0          # seconds between two requests to the site
TIMEOUT = 15                # seconds per request
TTL_SCHEDULE = 12 * 3600
TTL_LIST = 12 * 3600
TTL_META = 7 * 24 * 3600
TTL_FULL = 30 * 24 * 3600   # informational: the full catalog is only rebuilt by hand

CACHE_PATH = os.path.join(Config.data_dir, 'catalog_cache.json')


class CatalogError(Exception):
    """A request or parse failed; the message is shown to the operator as-is."""


# ---------------------------------------------------------------------------
# cache
# ---------------------------------------------------------------------------

_cache_lock = threading.RLock()
_cache = None


def _empty_cache():
    return {'schedule': None, 'lists': {}, 'filters': None, 'meta': {}, 'ref_to_sn': {}, 'full': None}


def _load():
    global _cache
    with _cache_lock:
        if _cache is None:
            try:
                with open(CACHE_PATH, 'r', encoding='utf-8') as f:
                    data = json.load(f)
                _cache = _empty_cache()
                _cache.update({k: v for k, v in data.items() if k in _cache})
            except (OSError, ValueError):
                _cache = _empty_cache()   # missing or unreadable: start empty
        return _cache


def _save():
    with _cache_lock:
        Config.atomic_write_text(CACHE_PATH, json.dumps(_load(), ensure_ascii=False))


def _fresh(entry, ttl):
    return bool(entry) and (time.time() - entry.get('fetched', 0)) < ttl


def snapshot():
    """Everything cached, for the UI's first paint. Never makes a request."""
    with _cache_lock:
        data = json.loads(json.dumps(_load()))   # deep copy
    data['full_job'] = full_job_status()
    data['now'] = time.time()
    return data


# ---------------------------------------------------------------------------
# throttled anonymous GET
# ---------------------------------------------------------------------------

_net_lock = threading.Lock()
_last_request = 0.0


def _headers():
    try:
        ua = Config.read_settings().get('ua') or ''
    except Exception:
        ua = ''
    return {
        'User-Agent': ua or 'Mozilla/5.0',
        'Accept': 'text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8',
        'Accept-Language': 'zh-TW,zh;q=0.9',
    }


def _get(url, step, allow_redirects=True):
    """One throttled GET with no cookies. Returns the ``requests.Response``."""
    global _last_request
    with _net_lock:
        wait = MIN_INTERVAL - (time.time() - _last_request)
        if wait > 0:
            time.sleep(wait)
        try:
            resp = requests.get(url, headers=_headers(), timeout=TIMEOUT,
                                allow_redirects=allow_redirects)
        except requests.RequestException as e:
            raise CatalogError('連線失敗（' + step + '）：' + type(e).__name__) from e
        finally:
            _last_request = time.time()
    if resp.status_code >= 400:
        dump_diag('catalog-' + step, resp.content, http_status=resp.status_code)
        raise CatalogError('網站回應 HTTP ' + str(resp.status_code) + '（' + step + '）')
    return resp


def _parse(step, func, resp):
    try:
        return func(resp.text)
    except parse.CatalogParseError as e:
        path = dump_diag('catalog-' + step, resp.content)
        raise CatalogError(str(e) + ('；原始回應：' + path if path else '')) from e


# ---------------------------------------------------------------------------
# the four reads
# ---------------------------------------------------------------------------

def schedule(force=False):
    """本季新番 weekly schedule (home page). 1 request, or 0 when cached."""
    with _cache_lock:
        cached = _load()['schedule']
    if not force and _fresh(cached, TTL_SCHEDULE):
        return cached
    resp = _get(parse.SITE, 'schedule')
    entry = {'fetched': time.time(), 'items': _parse('schedule', parse.parse_week_schedule, resp)}
    with _cache_lock:
        _load()['schedule'] = entry
        _save()
    err_print(0, '探索', '讀取本季新番時刻表：' + str(len(entry['items'])) + ' 部', no_sn=True, status=2)
    return entry


def _list_key(tags, category, target, sort, page):
    return '|'.join([tags, category, target, str(sort), str(page)])


def _list_url(tags, category, target, sort, page):
    params = {'tags': tags, 'category': category, 'target': target, 'sort': sort}
    if page > 1:
        params['page'] = page
    return parse.SITE + 'animeList.php?' + urlencode(params)


def _norm_list_args(tags, category, target, sort, page):
    sort = int(sort) if str(sort).isdigit() and int(sort) in parse.LIST_SORTS else parse.LIST_SORT_POPULAR
    page = max(1, int(page)) if str(page).isdigit() else 1
    return (tags or parse.ALL), (category or parse.ALL), (target or parse.ALL), sort, page


def anime_list(tags='', category='', target='', sort=parse.LIST_SORT_POPULAR, page=1, force=False):
    """One page of 熱門榜 / 目錄 (``animeList.php``). 1 request, or 0 when cached."""
    tags, category, target, sort, page = _norm_list_args(tags, category, target, sort, page)
    key = _list_key(tags, category, target, sort, page)
    with _cache_lock:
        cached = _load()['lists'].get(key)
    if not force and _fresh(cached, TTL_LIST):
        return dict(cached, key=key)
    resp = _get(_list_url(tags, category, target, sort, page), 'list')
    result = _parse('list', parse.parse_anime_list, resp)
    entry = {'fetched': time.time(), 'items': result['items'], 'last_page': result['last_page']}
    with _cache_lock:
        c = _load()
        c['lists'][key] = entry
        if any(result['filters'].values()):
            c['filters'] = result['filters']
        _save()
    return dict(entry, key=key)


def meta(sn=None, ref_sn=None, force=False):
    """Rating + details of one series. Pass a video ``sn`` or a series ``ref_sn``.

    A ``ref_sn`` request follows the redirect to the video page, so the same
    single request also resolves the video sn (remembered in ``ref_to_sn``).
    """
    with _cache_lock:
        c = _load()
        if sn is None and ref_sn is not None:
            sn = c['ref_to_sn'].get(str(ref_sn))
        cached = c['meta'].get(str(sn)) if sn is not None else None
    if not force and _fresh(cached, TTL_META):
        return cached

    if sn is not None:
        resp = _get(parse.SITE + 'animeVideo.php?sn=' + str(int(sn)), 'meta')
    elif ref_sn is not None:
        resp = _get(parse.SITE + 'animeRef.php?sn=' + str(int(ref_sn)), 'meta')
        sn = parse.video_sn_from_location(resp.url)
        if sn is None:
            dump_diag('catalog-ref', resp.content)
            raise CatalogError('作品頁沒有轉到任何影片（ref sn ' + str(ref_sn) + '）')
    else:
        raise CatalogError('沒有指定 sn')

    entry = _parse('meta', parse.parse_video_meta, resp)
    entry.update({'fetched': time.time(), 'sn': int(sn)})
    with _cache_lock:
        c = _load()
        c['meta'][str(sn)] = entry
        if ref_sn is not None:
            entry['ref_sn'] = int(ref_sn)
            c['ref_to_sn'][str(ref_sn)] = int(sn)
        _save()
    return entry


def resolve_ref(ref_sn):
    """Series ref sn -> a video sn. Cached forever; else ONE request that reads
    only the redirect's Location header (no page body is downloaded)."""
    with _cache_lock:
        known = _load()['ref_to_sn'].get(str(ref_sn))
    if known:
        return int(known)
    resp = _get(parse.SITE + 'animeRef.php?sn=' + str(int(ref_sn)), 'ref', allow_redirects=False)
    sn = parse.video_sn_from_location(resp.headers.get('Location', ''))
    if sn is None:
        raise CatalogError('作品頁沒有轉到任何影片（ref sn ' + str(ref_sn) + '）')
    with _cache_lock:
        _load()['ref_to_sn'][str(ref_sn)] = sn
        _save()
    return sn


# ---------------------------------------------------------------------------
# health check
# ---------------------------------------------------------------------------

def probe(sn):
    """One fresh read of each 探索 page, for the site health check (4 requests).

    Yields ``(name, problem, detail)``; ``problem`` is '' when fine. Ignores and
    never writes the cache. Beyond "did it parse" it checks that the fields the UI
    shows are filled: a renamed class inside a card parses into empty strings.
    """
    def blank(items, *keys):
        # a field is broken when NO item has it; single gaps are normal
        return [k for k in keys if not any(i[k] not in ('', None) for i in items)]

    def run(name, step, url, func, check, **kwargs):
        try:
            resp = _get(url, step, **kwargs)
            value = func(resp) if step == 'ref' else _parse(step, func, resp)
            problem, detail = check(value)
            if problem:
                dump_diag('catalog-' + step, resp.content)
            return value, (name, problem, detail)
        except CatalogError as e:
            return None, (name, str(e), '')

    def check_items(value, *keys):
        items = value['items'] if isinstance(value, dict) else value
        if not items:
            return '頁面讀得到，但一部作品都解析不出來', ''
        empty = blank(items, *keys)
        if isinstance(value, dict) and value['last_page'] <= 1:
            empty.append('last_page')
        return ('所有作品都缺少欄位：' + ', '.join(empty) if empty else ''), str(len(items)) + ' 部'

    yield run('探索：每週時刻表', 'schedule', parse.SITE, parse.parse_week_schedule,
              lambda v: check_items(v, 'weekday', 'time', 'name', 'episode'))[1]

    listing, outcome = run('探索：目錄', 'list', _list_url(parse.ALL, parse.ALL, parse.ALL, parse.LIST_SORT_POPULAR, 1),
                           parse.parse_anime_list,
                           lambda v: check_items(v, 'name', 'year', 'episodes', 'views', 'image'))
    yield outcome

    def check_meta(v):
        empty = [k for k in ('name', 'views') if v[k] in ('', None)]
        return ('缺少欄位：' + ', '.join(empty) if empty else ''), v['name']
    yield run('探索：作品評分資料', 'meta', parse.SITE + 'animeVideo.php?sn=' + str(int(sn)),
              parse.parse_video_meta, check_meta)[1]

    if listing and listing['items']:
        yield run('探索：作品轉址', 'ref', parse.SITE + 'animeRef.php?sn=' + str(listing['items'][0]['ref_sn']),
                  lambda resp: parse.video_sn_from_location(resp.headers.get('Location', '')),
                  lambda v: ('' if v else '作品頁沒有轉到任何影片', '影片 sn ' + str(v)),
                  allow_redirects=False)[1]


# ---------------------------------------------------------------------------
# full catalog (background job, started and cancelled by hand)
# ---------------------------------------------------------------------------

_job_lock = threading.Lock()
_job = {'running': False, 'page': 0, 'pages': 0, 'error': '', 'cancelled': False}
_cancel = threading.Event()


def full_job_status():
    with _job_lock:
        return dict(_job)


def start_full_catalog():
    """Start the 完整目錄 job (every page, sort by year, no filter). Returns
    False if one is already running."""
    with _job_lock:
        if _job['running']:
            return False
        _job.update(running=True, page=0, pages=0, error='', cancelled=False)
    _cancel.clear()
    threading.Thread(target=_run_full_catalog, daemon=True).start()
    return True


def cancel_full_catalog():
    _cancel.set()


def _run_full_catalog():
    items, pages, page = [], 1, 1
    seen = set()
    try:
        while page <= pages:
            if _cancel.is_set():
                with _job_lock:
                    _job['cancelled'] = True
                break
            resp = _get(_list_url(parse.ALL, parse.ALL, parse.ALL, parse.LIST_SORT_YEAR, page), 'full')
            result = _parse('full', parse.parse_anime_list, resp)
            if page == 1:
                pages = result['last_page']
                with _cache_lock:
                    if any(result['filters'].values()):
                        _load()['filters'] = result['filters']
            for item in result['items']:
                if item['ref_sn'] not in seen:   # a card can shift pages mid-crawl
                    seen.add(item['ref_sn'])
                    items.append(item)
            with _job_lock:
                _job.update(page=page, pages=pages)
            page += 1
        complete = page > pages
        if items:
            with _cache_lock:
                _load()['full'] = {'fetched': time.time(), 'items': items,
                                   'pages': pages, 'complete': complete}
                _save()
        err_print(0, '探索', '完整目錄：讀取 ' + str(page - 1) + '/' + str(pages) + ' 頁，'
                  + str(len(items)) + ' 部' + ('' if complete else '（未完成）'), no_sn=True, status=2)
    except CatalogError as e:
        with _job_lock:
            _job['error'] = str(e)
        err_print(0, '探索', '完整目錄中止：' + str(e), no_sn=True, status=1)
    finally:
        with _job_lock:
            _job['running'] = False


# ---------------------------------------------------------------------------
# follow (append to sn_list)
# ---------------------------------------------------------------------------

_follow_lock = threading.Lock()


def follow(sn, name=''):
    """Append ``sn`` to sn_list.txt with the default mode. Returns True when
    added, False when it was already listed. No network."""
    with _follow_lock:
        new_text = parse.append_follow(Config.get_sn_list_content(), sn, name)
        if new_text is None:
            return False
        Config.write_sn_list(new_text)
    err_print(0, '探索', '加入追番 sn=' + str(sn) + ' ' + (name or ''), no_sn=True, status=2)
    return True
