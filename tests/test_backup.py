#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""core.backup.read_archive -- what an uploaded backup zip must look like."""

import io
import json
import unittest
import unittest.mock
import zipfile

import tests  # noqa: F401  (installs the no-network guard)
from core import backup
from core.backup import RestoreError

GOOD_CONFIG = json.dumps({'config_version': 17.5, 'bangumi_dir': 'F:\\capture'}).encode('utf-8')
GOOD_DB = b'SQLite format 3\x00' + b'\x00' * 100


def make_zip(members):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, 'w', zipfile.ZIP_DEFLATED) as zf:
        for name, content in members.items():
            zf.writestr(name, content)
    return buf.getvalue()


class ReadArchive(unittest.TestCase):
    def test_full_backup_round_trips(self):
        members = {'config.json': GOOD_CONFIG, 'cookie.txt': b'BAHAID=x; BAHARUNE=y',
                   'sn_list.txt': '11111 all\n'.encode('utf-8'), 'aniGamer.db': GOOD_DB}
        self.assertEqual(backup.read_archive(make_zip(members)), members)

    def test_partial_backup_returns_only_what_is_there(self):
        files = backup.read_archive(make_zip({'sn_list.txt': b'11111\n'}))
        self.assertEqual(list(files), ['sn_list.txt'])

    def test_unknown_and_path_traversal_members_are_ignored(self):
        files = backup.read_archive(make_zip({
            'sn_list.txt': b'11111\n',
            '../evil.txt': b'x', 'data/config.json': b'{}', 'C:/Windows/x': b'x',
            'sub/aniGamer.db': b'x', 'readme.md': b'x'}))
        self.assertEqual(list(files), ['sn_list.txt'])

    def test_not_a_zip(self):
        with self.assertRaises(RestoreError):
            backup.read_archive(b'this is not a zip')

    def test_zip_without_any_backup_member(self):
        with self.assertRaises(RestoreError):
            backup.read_archive(make_zip({'readme.md': b'x'}))

    def test_config_that_is_not_json_rejects_the_whole_archive(self):
        with self.assertRaises(RestoreError):
            backup.read_archive(make_zip({'config.json': b'{not json', 'sn_list.txt': b'1\n'}))

    def test_config_that_is_not_ours(self):
        with self.assertRaises(RestoreError):
            backup.read_archive(make_zip({'config.json': b'{"name": "something else"}'}))
        with self.assertRaises(RestoreError):
            backup.read_archive(make_zip({'config.json': b'[1, 2]'}))

    def test_config_with_utf8_bom_is_accepted(self):
        files = backup.read_archive(make_zip({'config.json': b'\xef\xbb\xbf' + GOOD_CONFIG}))
        self.assertIn('config.json', files)

    def test_db_that_is_not_sqlite(self):
        with self.assertRaises(RestoreError):
            backup.read_archive(make_zip({'aniGamer.db': b'<html>not a database</html>'}))

    def test_oversized_upload(self):
        with unittest.mock.patch.object(backup, 'MAX_ARCHIVE_BYTES', 10):
            with self.assertRaises(RestoreError):
                backup.read_archive(make_zip({'sn_list.txt': b'11111\n'}))

    def test_member_that_inflates_past_the_limit(self):
        with unittest.mock.patch.object(backup, 'MAX_MEMBER_BYTES', 1000):
            with self.assertRaises(RestoreError):
                backup.read_archive(make_zip({'sn_list.txt': b'0' * 5000}))   # compresses to ~30 bytes


if __name__ == '__main__':
    unittest.main()
