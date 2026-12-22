#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Persistent manual download queue.

The batch downloader has always had two ways to start a download and neither
let you *stage* work: the Web "download now" path (:func:`app.daemon.redownload`)
and the manual-task path (``__cui``) both fire immediately. This module adds a
holding area between "I picked something" and "start downloading it": items are
appended here, shown on the dashboard, and only dispatched when the operator
presses 開始.

Design notes:

* The list lives in memory and is mirrored to ``data/download_queue.json`` on
  every mutation, so a queue survives restarting the program. Reads never touch
  the disk.
* Pressing 開始 does not delete an item, it marks it STARTED: hidden from the
  staged list, still in the file (``"started": true``) until it finishes. A
  shutdown, crash or power loss mid-run therefore loses nothing -- on the next
  start every unfinished item is back in the queue, staged, waiting for a click.
  Nothing ever restarts by itself.
* Writes are atomic (temp file + ``os.replace``) and never raise: a queue is a
  convenience, and losing it must never take the downloader down with it.
* Identity is ``kind:sn`` -- queueing the same episode twice REPLACES the entry
  rather than duplicating it, so double-clicking "加入佇列" is harmless and
  re-queueing a manual task with different options does the obvious thing.
* The daemon and the Flask app run in ONE process (``run_daemon`` starts the web
  server), so a single module-level store is shared by both, like
  :class:`app.state.AppState`.
"""

import json
import os
import threading
from datetime import datetime

from core import config as Config
from core.logging import err_print

# 'db'     -- re-download a sn already in the database (app.daemon.redownload)
# 'manual' -- a one-off task with its own options (app.daemon.__cui)
KINDS = ('db', 'manual')

_QUEUE_FILENAME = 'download_queue.json'


def _queue_path():
    # resolved late: Config.data_dir is settled by the entry layer before first use
    return os.path.join(Config.data_dir, _QUEUE_FILENAME)


def _item_id(kind, sn):
    return '%s:%d' % (kind, int(sn))


class QueueStore:
    """Staged downloads (and the ones currently running), mirrored to a JSON file."""

    def __init__(self):
        self._lock = threading.Lock()
        self._items = []      # staged: shown on the dashboard, waiting for 開始
        self._running = []    # started by take(), not finished yet; at most one per id
        self._loaded = False

    # ---- persistence --------------------------------------------------------

    def _load_locked(self):
        """Read the backing file once, on first use. Never raises.

        Items still flagged ``started`` belong to a run that never finished (the
        process was stopped or died). They come back as STAGED -- marked
        ``interrupted`` so the dashboard can say so -- ahead of the rest, since
        they were started first. A started item whose id was staged again
        meanwhile is dropped: the operator's newer entry wins. Loading does not
        rewrite the file; the next mutation does.
        """
        if self._loaded:
            return
        self._loaded = True
        path = _queue_path()
        if not os.path.exists(path):
            return
        try:
            with open(path, 'r', encoding='utf-8') as f:
                data = json.load(f)
            if not isinstance(data, list):
                return
            valid = [i for i in data if _valid(i)]
            staged = [i for i in valid if not i.get('started')]
            staged_ids = {i['id'] for i in staged}
            interrupted = []
            for item in valid:
                if item.get('started') and item['id'] not in staged_ids:
                    item = dict(item, interrupted=True)
                    item.pop('started', None)
                    interrupted.append(item)
                    staged_ids.add(item['id'])
            self._items = interrupted + staged
            if interrupted:
                err_print(0, '下載佇列',
                          '上次有 %d 項已開始但沒有完成, 已放回佇列 (需再按開始)' % len(interrupted),
                          no_sn=True, status=1)
        except Exception as e:
            # a corrupt queue file must not stop the program from starting
            err_print(0, '下載佇列', '讀取佇列檔失敗, 以空佇列繼續: ' + str(e),
                      no_sn=True, status=1)
            self._items = []

    def _save_locked(self):
        """Mirror both lists to disk atomically. Never raises."""
        path = _queue_path()
        tmp = path + '.tmp'
        try:
            os.makedirs(os.path.dirname(path), exist_ok=True)
            payload = self._items + [dict(i, started=True) for i in self._running]
            with open(tmp, 'w', encoding='utf-8') as f:
                json.dump(payload, f, ensure_ascii=False, indent=1)
            os.replace(tmp, path)
        except Exception as e:
            err_print(0, '下載佇列', '寫入佇列檔失敗: ' + str(e), no_sn=True, status=1)
            try:
                if os.path.exists(tmp):
                    os.remove(tmp)
            except Exception:
                pass

    # ---- public API ---------------------------------------------------------

    def list(self):
        """Every STAGED item, oldest first. Started items are not listed."""
        with self._lock:
            self._load_locked()
            return [dict(i) for i in self._items]

    def running_ids(self):
        """Ids of the items take() handed out that have not finished yet."""
        with self._lock:
            self._load_locked()
            return [i['id'] for i in self._running]

    def add(self, entries):
        """Stage ``entries``; returns (added, replaced).

        An entry is ``{kind, sn, title, options}``. Re-adding an existing
        ``kind:sn`` overwrites it instead of creating a duplicate. Only staged
        items are matched: re-adding something that is currently RUNNING stages a
        separate entry, which take() will not start until the running one ends.
        """
        added = replaced = 0
        stamp = datetime.now().strftime('%Y-%m-%d %H:%M')
        with self._lock:
            self._load_locked()
            for raw in entries or []:
                item = _normalise(raw, stamp)
                if item is None:
                    continue
                index = next((n for n, i in enumerate(self._items) if i['id'] == item['id']), None)
                if index is None:
                    self._items.append(item)
                    added += 1
                else:
                    self._items[index] = item   # replace outright: drops a stale 'interrupted'
                    replaced += 1
            if added or replaced:
                self._save_locked()
        return added, replaced

    def remove(self, ids):
        """Drop the given STAGED ids; returns how many were removed."""
        wanted = set(ids or [])
        if not wanted:
            return 0
        with self._lock:
            self._load_locked()
            before = len(self._items)
            self._items = [i for i in self._items if i['id'] not in wanted]
            removed = before - len(self._items)
            if removed:
                self._save_locked()
        return removed

    def take(self, ids=None):
        """Mark staged items as STARTED and return them, for dispatching.

        ``ids`` of None (or empty) takes the whole queue. A taken item leaves the
        staged list at once -- something that is running should not still look
        staged -- but stays in the file until :meth:`finish`, so it survives a
        shutdown or crash. An item whose id is already running is NOT taken (it
        stays staged): at most one started entry per id, which is also what
        stops two overlapping 開始 clicks from running one manual task twice.
        """
        with self._lock:
            self._load_locked()
            wanted = set(ids) if ids else None
            busy = {i['id'] for i in self._running}
            taken, kept = [], []
            for item in self._items:
                if (wanted is None or item['id'] in wanted) and item['id'] not in busy:
                    item = dict(item)
                    item.pop('interrupted', None)
                    taken.append(item)
                    busy.add(item['id'])
                else:
                    kept.append(item)
            if taken:
                self._items = kept
                self._running.extend(taken)
                self._save_locked()
            return [dict(i) for i in taken]

    def finish(self, item_id):
        """A started item has ended (whatever its outcome): forget it for good.

        A failed download is not re-queued -- it shows up in the log instead.
        """
        with self._lock:
            self._load_locked()
            before = len(self._running)
            self._running = [i for i in self._running if i['id'] != item_id]
            if len(self._running) != before:
                self._save_locked()

    def unstart(self, items):
        """Started items that will NOT run after all go back to being staged.

        Used when a run is cut short (the failure guard, or the dispatch thread
        dying). They return to the FRONT of the queue in their original order.
        If the operator staged the same id again meanwhile, that newer entry
        wins and the started one is simply dropped -- decided here, under the
        lock, so an add() cannot slip in between the check and the write.
        """
        ids = [i.get('id') for i in items or [] if isinstance(i, dict)]
        with self._lock:
            self._load_locked()
            staged_ids = {i['id'] for i in self._items}
            back = []
            changed = False
            for item_id in ids:
                entry = next((i for i in self._running if i['id'] == item_id), None)
                if entry is None:
                    continue
                self._running.remove(entry)
                changed = True
                if item_id not in staged_ids:
                    back.append(entry)
                    staged_ids.add(item_id)
            if changed:
                self._items = back + self._items
                self._save_locked()

    def clear(self):
        """Drop every STAGED item; returns how many were removed. Running ones stay."""
        with self._lock:
            self._load_locked()
            removed = len(self._items)
            if removed:
                self._items = []
                self._save_locked()
        return removed


def _valid(item):
    return (isinstance(item, dict)
            and item.get('kind') in KINDS
            and isinstance(item.get('id'), str)
            and str(item.get('sn', '')).lstrip('-').isdigit())


def _normalise(raw, stamp):
    """Coerce one caller-supplied entry into a stored item, or None if unusable."""
    if not isinstance(raw, dict):
        return None
    kind = raw.get('kind')
    if kind not in KINDS:
        return None
    try:
        sn = int(raw.get('sn'))
    except (TypeError, ValueError):
        return None
    if sn <= 0:
        return None
    title = str(raw.get('title') or ('sn ' + str(sn)))[:200]
    options = raw.get('options')
    return {
        'id': _item_id(kind, sn),
        'kind': kind,
        'sn': sn,
        'title': title,
        'added': stamp,
        # Where this item will land. ``path_exact`` False means only the
        # destination FOLDER is known -- the filename is decided at parse time,
        # so the UI must not present it as a real file path.
        'path': str(raw.get('path') or '')[:500],
        'path_exact': bool(raw.get('path_exact')),
        'options': options if isinstance(options, dict) else {},
    }


# ---------------------------------------------------------------------------
# Dispatch loop
#
# Pure on purpose (no Flask, no daemon import): the web layer injects how one
# item is run, so the loop itself can be unit-tested offline.
# ---------------------------------------------------------------------------
OUTCOME_OK = 'ok'            # the item downloaded: clears the failure streak
OUTCOME_FAILED = 'failed'    # parse / download failure: counts toward the streak
OUTCOME_NEUTRAL = 'neutral'  # says nothing about the site (duplicate request,
                             # permanent quality skip, or an outcome we cannot see)
OUTCOME_BLOCKED = 'blocked'  # cannot go on (disk full, login expired): this item and the rest go back


def run_items(items, run_one, pending, failure_limit=0, requeue=None, logger=None, on_done=None):
    """Run staged ``items`` one after another; returns ``{'ran', 'failed', 'requeued'}``.

    ``run_one(item)`` returns one of the ``OUTCOME_*`` values. It may also leave
    by ``SystemExit`` -- ``app.daemon.__cui`` ALWAYS ends in ``sys.exit`` -- which
    must end that ONE item, not the loop: it used to escape an ``except
    Exception`` and silently drop every later item of the batch. Exit code 0 is
    'finished, outcome unknown' (neutral); anything else is a failure.

    ``pending`` is the registry the dashboard reads (``state.pending_tasks``); an
    item is popped from it when it finishes, whatever happened.

    ``failure_limit`` consecutive failures abort the run: a broken site (removed
    endpoint, dead cookie) must not get one failing parse chain per queued item.
    The items that never ran are handed to ``requeue`` so the operator can start
    them again later -- they go back to being staged, nothing restarts by itself.
    ``failure_limit`` < 1 disables the guard. ``OUTCOME_BLOCKED`` stops the run at
    once and hands back the current item as well: it has not been downloaded.

    ``on_done(item)`` is called once for every item that was RUN, whatever its
    outcome (the store uses it to forget the started item). Items handed to
    ``requeue`` never ran and are not reported done. If the loop itself is torn
    down by something the per-item handlers do not catch, the items after the
    current one go to ``requeue`` as well, and the exception continues upward.
    """
    log = logger or err_print
    ran = failed = 0
    streak = 0
    items = list(items)
    def forget(entry):
        # a crash before the download registered progress must not leave a ghost
        # row on the dashboard; a malformed sn must not take the loop down
        try:
            pending.pop(int(entry.get('sn')), None)
        except (TypeError, ValueError):
            pass

    for index, item in enumerate(items):
        sn = item.get('sn')
        try:
            outcome = run_one(item)
        except SystemExit as e:
            outcome = OUTCOME_NEUTRAL if e.code in (0, None) else OUTCOME_FAILED
        except Exception as e:
            log(sn, '下載佇列', '任務異常, 跳過此項繼續: ' + str(e), status=1)
            outcome = OUTCOME_FAILED
        except BaseException:
            # not ours to swallow -- but the items that never ran must not be lost
            rest = items[index + 1:]
            forget(item)
            for r in rest:
                forget(r)
            if on_done is not None:
                on_done(item)
            if requeue is not None and rest:
                requeue(rest)
            raise
        if outcome == OUTCOME_BLOCKED:
            back = items[index:]
            for r in back:
                forget(r)
            if requeue is not None:
                requeue(back)
            return {'ran': ran, 'failed': failed, 'requeued': len(back)}
        forget(item)
        if on_done is not None:
            on_done(item)
        ran += 1
        if outcome == OUTCOME_FAILED:
            failed += 1
            streak += 1
        elif outcome == OUTCOME_OK:
            streak = 0

        rest = items[index + 1:]
        if failure_limit and failure_limit >= 1 and streak >= failure_limit and rest:
            for r in rest:
                forget(r)
            if requeue is not None:
                requeue(rest)
            log(0, '下載佇列',
                '連續 %d 項失敗, 已停止本次佇列; 剩餘 %d 項放回佇列. '
                '請先用「網站健檢」/「帳號健檢」找出原因再按開始.' % (streak, len(rest)),
                no_sn=True, status=1)
            return {'ran': ran, 'failed': failed, 'requeued': len(rest)}
    return {'ran': ran, 'failed': failed, 'requeued': 0}


# ONE store shared by the daemon and the Flask app (same process).
store = QueueStore()
