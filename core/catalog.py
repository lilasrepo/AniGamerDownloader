#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Parsers for the site's PUBLIC catalog pages (探索: 本季新番 / 熱門榜 / 目錄).

Pure: every function takes text and returns plain data -- no network, no files,
no Flask -- so the rules are unit-testable offline. The anonymous HTTP client,
throttling and cache live in :mod:`app.catalog`.

Page map (repair notes in docs/SITE_API.md, 探索 section):

* ``/`` (home) -- the weekly schedule of the current season:
  ``div.day-list`` > ``h3.day-title`` (週一..週日) + ``a.text-anime-info``
  (href ``animeVideo.php?sn=``, ``.text-anime-time``, ``.text-anime-name``,
  ``.text-anime-number``).
* ``animeList.php?tags=&category=&target=&sort=&page=`` -- the full catalog,
  28 cards a page: ``a.theme-list-main`` (href ``animeRef.php?sn=`` -- a SERIES
  ref, not a video sn), ``.theme-name``, ``.theme-time`` (年份：YYYY/MM),
  ``.theme-number`` (共N集), ``.show-view-number p`` (觀看數, e.g. 3.8萬).
* ``animeVideo.php?sn=`` -- schema.org JSON-LD ``VideoObject`` with
  ``aggregateRating`` (series ACG score), ``interactionStatistic`` (views),
  ``contentRating``, ``director``, ``productionCompany``, ``thumbnailUrl``.
"""

import json
import re
from urllib.parse import urlsplit, parse_qs

from bs4 import BeautifulSoup

SITE = 'https://ani.gamer.com.tw/'
LIST_SORT_YEAR = 1        # 依年份排列
LIST_SORT_POPULAR = 2     # 依月人氣排序 (last month, NOT all-time)
LIST_SORTS = (LIST_SORT_YEAR, LIST_SORT_POPULAR)
ALL = '全部'              # the site's "no filter" value for tags / category / target


class CatalogParseError(ValueError):
    """The page no longer has the structure this parser expects (site redesign)."""


def _soup(html):
    return BeautifulSoup(html or '', 'lxml')


def _text(node):
    return node.get_text(' ', strip=True) if node is not None else ''


def _sn_from_href(href, page):
    """``animeVideo.php?sn=123`` / ``animeRef.php?sn=9`` -> 123 / 9; None otherwise."""
    if not href:
        return None
    parts = urlsplit(href)
    if not parts.path.endswith(page):
        return None
    try:
        return int(parse_qs(parts.query).get('sn', [''])[0])
    except ValueError:
        return None


def parse_count(text):
    """Site view counts: ``'3.8萬'`` -> 38000, ``'1.2億'`` -> 120000000,
    ``'9,876'`` -> 9876. Unreadable -> None."""
    m = re.search(r'([\d.,]+)\s*([萬億]?)', text or '')
    if not m:
        return None
    try:
        value = float(m.group(1).replace(',', ''))
    except ValueError:
        return None
    value *= {'萬': 10_000, '億': 100_000_000}.get(m.group(2), 1)
    return int(round(value))


def parse_week_schedule(html):
    """Home page -> ``[{weekday, time, sn, name, episode}]`` in page order.

    Raises :class:`CatalogParseError` when no ``day-list`` block exists at all
    (an empty day is fine; a missing schedule means the page changed).
    """
    soup = _soup(html)
    days = soup.select('div.day-list')
    if not days:
        raise CatalogParseError('首頁找不到每週新番時刻表 (div.day-list)')
    items = []
    for day in days:
        weekday = _text(day.select_one('.day-title'))
        for a in day.select('a.text-anime-info'):
            sn = _sn_from_href(a.get('href'), 'animeVideo.php')
            if sn is None:
                continue
            items.append({
                'weekday': weekday,
                'time': _text(a.select_one('.text-anime-time')),
                'sn': sn,
                'name': _text(a.select_one('.text-anime-name')),
                'episode': _text(a.select_one('.text-anime-number')),
            })
    return items


def parse_anime_list(html):
    """``animeList.php`` page -> ``{'items': [...], 'last_page': int, 'filters': {...}}``.

    Each item: ``{ref_sn, name, year, episodes, views_text, views, image}``.
    ``ref_sn`` is the SERIES ref (``animeRef.php?sn=``); turning it into a video
    sn takes one redirect lookup (:mod:`app.catalog`). ``filters`` lists the
    tag / category / target values the page offers, for the UI's selects.
    Raises :class:`CatalogParseError` when the card grid is missing.
    """
    soup = _soup(html)
    cards = soup.select('a.theme-list-main')
    if not cards and not soup.select('.theme-list-block, .filter-items'):
        raise CatalogParseError('目錄頁找不到作品卡片 (a.theme-list-main)')
    items = []
    for a in cards:
        ref_sn = _sn_from_href(a.get('href'), 'animeRef.php')
        if ref_sn is None:
            continue
        year = re.sub(r'^年份[:：]\s*', '', _text(a.select_one('.theme-time')))
        episodes_text = _text(a.select_one('.theme-number'))
        m = re.search(r'\d+', episodes_text)
        views_text = _text(a.select_one('.show-view-number p'))
        img = a.select_one('img.theme-img')
        items.append({
            'ref_sn': ref_sn,
            'name': _text(a.select_one('.theme-name')),
            'year': year,
            'episodes': int(m.group(0)) if m else None,
            'views_text': views_text,
            'views': parse_count(views_text),
            'image': (img.get('data-src') or img.get('src') or '') if img else '',
        })

    pages = [int(p) for p in re.findall(r'[?&]page=(\d+)', html or '')]
    last_page = max(pages) if pages else 1

    filters = {'tags': [], 'category': [], 'target': []}
    for href in (a.get('href', '') for a in soup.select('a[href*="animeList.php?"]')):
        query = parse_qs(urlsplit(href).query)
        for key in filters:
            for value in query.get(key, []):
                if value and value not in filters[key]:
                    filters[key].append(value)
    return {'items': items, 'last_page': last_page, 'filters': filters}


def _ld_objects(soup):
    for script in soup.select('script[type="application/ld+json"]'):
        try:
            data = json.loads(script.string or script.get_text() or '')
        except ValueError:
            continue
        for obj in (data if isinstance(data, list) else [data]):
            if isinstance(obj, dict):
                yield obj


def _names(value):
    """schema.org Person/Organization (or a list of them) -> 'a、b'."""
    if isinstance(value, dict):
        value = [value]
    if not isinstance(value, list):
        return ''
    return '、'.join(v.get('name', '') for v in value if isinstance(v, dict) and v.get('name'))


def parse_video_meta(html):
    """``animeVideo.php`` page -> series metadata from its JSON-LD ``VideoObject``.

    ``{name, series_name, rating, rating_count, views, content_rating, director,
    studio, thumbnail, description}``; ``rating`` is the series' ACG score (0-5)
    or None when nobody has rated it yet. ``views`` counts THIS episode only.
    Raises :class:`CatalogParseError` when
    the page carries no ``VideoObject``.
    """
    soup = _soup(html)
    video = next((o for o in _ld_objects(soup) if o.get('@type') == 'VideoObject'), None)
    if video is None:
        raise CatalogParseError('影片頁找不到 JSON-LD VideoObject')

    rating = rating_count = None
    agg = video.get('aggregateRating')
    if isinstance(agg, dict):
        try:
            rating = float(agg.get('ratingValue'))
        except (TypeError, ValueError):
            rating = None
        try:
            rating_count = int(agg.get('ratingCount'))
        except (TypeError, ValueError):
            rating_count = None

    views = None
    stats = video.get('interactionStatistic')
    for stat in (stats if isinstance(stats, list) else [stats]):
        if isinstance(stat, dict) and 'userInteractionCount' in stat:
            try:
                views = int(stat['userInteractionCount'])
            except (TypeError, ValueError):
                pass
            break

    thumb = video.get('thumbnailUrl')
    if isinstance(thumb, list):
        thumb = thumb[0] if thumb else ''
    name = video.get('name', '') or ''
    return {
        'name': name,
        # the VideoObject is ONE episode ("火影忍者 [1]"); the series name drops the [n]
        'series_name': re.sub(r'\s*\[[^\]]*\]\s*$', '', name),
        'rating': rating,
        'rating_count': rating_count,
        'views': views,
        'content_rating': video.get('contentRating', '') or '',
        'director': _names(video.get('director')),
        'studio': _names(video.get('productionCompany')),
        'thumbnail': thumb or '',
        'description': video.get('description', '') or '',
    }


def video_sn_from_location(location):
    """The ``Location`` of an ``animeRef.php`` redirect -> the video sn, or None."""
    return _sn_from_href(location or '', 'animeVideo.php')


def tracked_sns(sn_list_text):
    """Every sn an sn_list text already names (comment-only / category lines skipped)."""
    found = set()
    for raw in (sn_list_text or '').splitlines():
        if raw.startswith('@'):
            continue
        body = re.sub(r'#.*', '', raw).strip()
        m = re.match(r'^(\d+)\b', body)
        if m:
            found.add(int(m.group(1)))
    return found


def append_follow(sn_list_text, sn, name=''):
    """Append ``<sn> #<name>`` (default download mode) to an sn_list text.

    Returns the new text, or None when ``sn`` is already listed. The name goes
    into a comment so the list stays readable; '#' / newlines in it are
    neutralised so it can never become a second line or a mode.
    """
    sn = int(sn)
    if sn in tracked_sns(sn_list_text):
        return None
    text = sn_list_text or ''
    if text and not text.endswith('\n'):
        text += '\n'
    # An `@分類` line applies to every line below it: if the file ends inside a
    # category, close it with a bare `@` so the new series is not filed there.
    category = ''
    for raw in text.splitlines():
        if raw.startswith('@'):
            category = raw[1:].strip()
    if category:
        text += '@\n'
    clean = re.sub(r'\s+', ' ', re.sub(r'[\r\n#]+', ' ', name or '')).strip()
    return text + str(sn) + (' #' + clean if clean else '') + '\n'
