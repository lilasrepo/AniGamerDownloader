#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Recent download results: what finished, failed, was skipped or cancelled, and why.

A task leaves the dashboard the moment it ends, so without this a failure could
only be found in the log. Mirrored to ``data/download_history.json`` (atomic
write), newest first, capped at :data:`MAX_ENTRIES`. Purely informational:
nothing in the download path reads it, and no error here may reach a download.
"""

import json
import os
import threading
from datetime import datetime

from core import config as Config
from core.logging import err_print

MAX_ENTRIES = 200
OUTCOMES = ('ok', 'failed', 'skipped', 'cancelled')

_FILENAME = 'download_history.json'


class HistoryStore:
    def __init__(self, path=None):
        self._path = path
        self._lock = threading.Lock()
        self._items = []
        self._loaded = False
        self._seq = 0
        self.rev = 0    # bumped on every change; the dashboard refetches when it moves

    def _file(self):
        return self._path or os.path.join(Config.data_dir, _FILENAME)

    def _load_locked(self):
        if self._loaded:
            return
        self._loaded = True
        try:
            with open(self._file(), 'r', encoding='utf-8') as f:
                data = json.load(f)
            self._items = [i for i in data if isinstance(i, dict) and i.get('outcome') in OUTCOMES
                           and isinstance(i.get('id'), int)][:MAX_ENTRIES]
            self._seq = max([i['id'] for i in self._items], default=0)
        except FileNotFoundError:
            pass
        except Exception as e:
            err_print(0, '最近結果', '讀取失敗, 以空清單繼續: ' + str(e), no_sn=True, status=1)

    def _save_locked(self):
        self.rev += 1
        try:
            Config.atomic_write_text(self._file(), json.dumps(self._items, ensure_ascii=False, indent=1))
        except Exception as e:
            err_print(0, '最近結果', '寫入失敗: ' + str(e), no_sn=True, status=1)

    def add(self, sn, title, outcome, reason='', retry=None):
        """Record one ended task. ``retry`` = the queue entry that would run it again."""
        if outcome not in OUTCOMES:
            raise ValueError(outcome)
        with self._lock:
            self._load_locked()
            self._seq += 1
            title = str(title or ('sn ' + str(sn)))[:200]
            self._items.insert(0, {
                'id': self._seq, 'sn': int(sn), 'title': title, 'outcome': outcome,
                'reason': str(reason or '')[:300],
                'at': datetime.now().strftime('%Y-%m-%d %H:%M'),
                'retry': dict(retry or {'kind': 'db'}, sn=int(sn), title=title),
            })
            del self._items[MAX_ENTRIES:]
            self._save_locked()

    def list(self):
        with self._lock:
            self._load_locked()
            return [dict(i) for i in self._items]

    def clear(self):
        with self._lock:
            self._load_locked()
            n = len(self._items)
            self._items = []
            self._save_locked()
        return n
