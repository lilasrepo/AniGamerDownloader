#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Backup archive: the four irreplaceable state files as one zip.

``GET /backup`` has always produced this zip; this module is the other half --
checking an uploaded one before anything on disk is replaced. Pure (bytes in,
dict out, no paths, no Flask) so every rejection rule is unit-testable.
"""

import io
import json
import zipfile

# The only members a backup holds. Anything else in an uploaded zip is ignored:
# members are matched by EXACT name, so a path-traversal entry ("../x",
# "data/config.json", an absolute path) can never be written anywhere.
MEMBERS = ('config.json', 'cookie.txt', 'sn_list.txt', 'aniGamer.db')

MAX_ARCHIVE_BYTES = 256 * 1024 * 1024   # the upload itself
MAX_MEMBER_BYTES = 256 * 1024 * 1024    # one member, uncompressed (zip-bomb guard)

_SQLITE_MAGIC = b'SQLite format 3\x00'


class RestoreError(ValueError):
    """The upload is not a usable backup; the message is shown to the operator."""


def read_archive(data):
    """Validate an uploaded backup zip; return ``{member_name: bytes}``.

    Only the members actually present are returned (a backup taken before any
    cookie was set has no cookie.txt). Raises :class:`RestoreError` when the
    upload is not a zip, holds none of the known members, or a member is not
    what its name says -- in which case NOTHING should be restored.
    """
    if len(data) > MAX_ARCHIVE_BYTES:
        raise RestoreError('檔案太大, 不像是本程式的備份')
    if not zipfile.is_zipfile(io.BytesIO(data)):
        raise RestoreError('不是 zip 檔')
    files = {}
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as zf:
            for info in zf.infolist():
                if info.filename not in MEMBERS:
                    continue
                if info.file_size > MAX_MEMBER_BYTES:
                    raise RestoreError(info.filename + ' 解壓後過大')
                files[info.filename] = zf.read(info)
    except zipfile.BadZipFile as e:
        raise RestoreError('zip 檔損毀: ' + str(e))

    if not files:
        raise RestoreError('zip 裡沒有任何備份檔 (' + ' / '.join(MEMBERS) + ')')

    if 'config.json' in files:
        try:
            parsed = json.loads(files['config.json'].decode('utf-8-sig'))
        except (UnicodeDecodeError, ValueError):
            raise RestoreError('config.json 不是有效的 JSON')
        if not isinstance(parsed, dict) or 'config_version' not in parsed:
            raise RestoreError('config.json 不是本程式的設定檔')
    if 'aniGamer.db' in files and not files['aniGamer.db'].startswith(_SQLITE_MAGIC):
        raise RestoreError('aniGamer.db 不是 SQLite 資料庫')
    return files
