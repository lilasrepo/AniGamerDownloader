#!/usr/bin/env python3
# -*- coding: utf-8 -*-
# @Time    : 2019/1/5 20:23
# @Author  : Miyouzi
# @File    : Config.py (moved to core/config.py by the local fork refactor)
"""Static config layer: schema defaults + load/save/upgrade/normalize.

Moved verbatim from ``src/Config.py`` (the static half). Runtime mutable flags
(``tasks_progress_rate`` / ``pending_tasks`` / ``batch_download_paused`` /
``daemon_running`` / ``shutting_down`` / ``force_check_now``) deliberately do
NOT live here — they belong to ``app.state.AppState`` in a later phase, and the
``src/Config.py`` shim keeps them for current importers.

The ``__color_print`` indirection is replaced by the default logger from
``core.logging`` (no behaviour change). ``__update_database`` lives in
``core.db`` (DB concern) and is imported back here for ``read_settings``.
"""

import os, json, re, sys, requests, time, random, codecs, chardet
import socket
import threading
from urllib.parse import quote
from urllib.parse import urlencode

from core.logging import err_print as __color_print
from core.db import update_database as __update_database

# Guess whether I am a .exe or a .py file
if getattr(sys, 'frozen', False):
    working_dir = os.path.dirname(sys.executable)        # writable data (data/) sits next to the exe
    # Read-only assets (web/, DanmuTemplate.ass, webview2/) are stored in PyInstaller's _internal/
    # (= sys._MEIPASS), keeping the portable folder's top level to just exe + data/, not flooded with deps.
    bundle_dir = getattr(sys, '_MEIPASS', working_dir)
else:
    # core/ is one level below the project root; resolve data/web/etc. from the root
    working_dir = os.path.dirname(os.path.dirname(os.path.realpath(__file__)))
    bundle_dir = working_dir  # in source mode the two are the same, behaviour unchanged

data_dir = os.path.join(working_dir, 'data')
web_dir = os.path.join(bundle_dir, 'web')
config_path = os.path.join(data_dir, 'config.json')
sn_list_path = os.path.join(data_dir, 'sn_list.txt')
cookie_path = os.path.join(data_dir, 'cookie.txt')
logs_dir = os.path.join(data_dir, 'logs')
AniGamerDownloader_version = 'v0.2.0'
latest_config_version = 17.6
latest_database_version = 2.0
max_multi_thread = 5
max_multi_downloading_segment = 5


def get_max_multi_thread():
    return max_multi_thread


def atomic_write_text(path, text):
    """Replace ``path`` with ``text`` (UTF-8) via a temp file + ``os.replace``.

    A plain ``open(path, 'w')`` truncates first, so a crash or a full disk
    mid-write left a torn config.json -- which the next start could not parse and
    reset to defaults. With the swap, readers see the old file or the new one,
    never half of each. Unlike ``core.queue_store`` this RAISES on failure: the
    caller is saving something the operator asked to keep.
    """
    __atomic_write(path, 'w', text)


def atomic_write_bytes(path, data):
    """:func:`atomic_write_text` for raw bytes (restoring a backup's files as they were)."""
    __atomic_write(path, 'wb', data)


def __atomic_write(path, mode, content):
    tmp = path + '.tmp'
    try:
        with open(tmp, mode, **({} if 'b' in mode else {'encoding': 'utf-8'})) as f:
            f.write(content)
        for attempt in range(5):
            try:
                os.replace(tmp, path)
                return
            except PermissionError:
                # Windows: the destination is briefly open in another process
                # (an editor, an antivirus scan) -- os.replace refuses where a
                # plain overwrite would have succeeded. Ride it out, then give up.
                if attempt == 4:
                    raise
                time.sleep(0.2)
    except BaseException:
        try:
            if os.path.exists(tmp):
                os.remove(tmp)
        except OSError:
            pass
        raise


def legalize_filename(filename):
    # Make the filename legal
    legal_filename = re.sub(r'\|+', '｜', filename)  # handle | , convert to fullwidth ｜
    legal_filename = re.sub(r'\?+', '？', legal_filename)  # handle ? , convert to Chinese ？
    legal_filename = re.sub(r'\*+', '＊', legal_filename)  # handle * , convert to fullwidth ＊
    legal_filename = re.sub(r'<+', '＜', legal_filename)  # handle < , convert to fullwidth ＜
    legal_filename = re.sub(r'>+', '＞', legal_filename)  # handle < , convert to fullwidth ＞
    legal_filename = re.sub(r'\"+', '＂', legal_filename)  # handle " , convert to fullwidth ＂
    legal_filename = re.sub(r':+', '：', legal_filename)  # handle : , convert to Chinese ：
    legal_filename = re.sub(r'\\', '＼', legal_filename)  # handle \ , convert to fullwidth ＼
    legal_filename = re.sub(r'/', '／', legal_filename)  # handle / , convert to fullwidth ／
    return legal_filename


def get_working_dir():
    return working_dir


def get_bundle_dir():
    # Root of read-only assets (frozen = _internal/ ; source = project root, same as working_dir)
    return bundle_dir


def get_web_dir():
    return web_dir


def get_danmu_template():
    # The user can place a custom template in the data/ next to the exe to override; otherwise use the bundled default template.
    user = os.path.join(working_dir, 'data', 'DanmuTemplate.ass')
    if os.path.exists(user):
        return user
    return os.path.join(bundle_dir, 'data', 'DanmuTemplate.ass')


def get_config_path():
    return config_path


def get_sn_list_content():
    # Return all sn_list content, including comments, for the web dashboard
    if not os.path.exists(sn_list_path):
        return ""
    with open(sn_list_path, 'r', encoding='utf-8') as f:
        return f.read()


def __init_settings():
    if os.path.exists(config_path):
        # Only reached when the existing file could not be read. Keep it instead
        # of deleting it: a reset used to throw the operator's settings away.
        backup = config_path + '.bak-' + time.strftime('%Y%m%d-%H%M%S')
        try:
            os.replace(config_path, backup)
            __color_print(0, '無法讀取的設定檔已另存為 ' + backup, status=1, no_sn=True)
        except OSError:
            pass  # the write below replaces it either way
    settings = {'bangumi_dir': '',
                'temp_dir': '',
                'classify_bangumi': True,  # whether to create per-anime directories
                'classify_season': False,  # whether to create per-season subdirectories
                'check_frequency': 5,  # check cooldown time, in minutes
                'download_cd': 60,  # download cooldown time (seconds)
                'parse_sn_cd': 5,  # sn page (i.e. playback page) parse cooldown time
                'download_resolution': '1080',  # download resolution
                'lock_resolution': False,  # lock resolution; if the resolution does not exist, declare the download failed
                'only_use_vip': False,  # lock to VIP-account downloads
                'default_download_mode': 'latest',  # download only the latest episode; the other mode is 'all', download everything plus future updates
                'use_copyfile_method': False,  # whether to use the copy method when moving videos to the anime directory; set True for rclone mount compatibility
                'multi-thread': 1,  # max concurrent downloads
                'multi_upload': 3,  # max concurrent uploads
                'segment_download_mode': True,  # AniGamerDownloader downloads segments; False means ffmpeg downloads
                'multi_downloading_segment': 2,  # effective when the above is True, concurrent segment downloads per video
                'segment_max_retry': 8,  # effective in segment download mode, max retries per segment, -1 means infinite retries
                'add_bangumi_name_to_video_filename': True,
                'add_resolution_to_video_filename': True,  # whether to add the resolution to the filename
                'customized_video_filename_prefix': '【動畫瘋】',  # user-defined prefix
                'customized_bangumi_name_suffix': '',  # user-defined anime name suffix (before the episode name)
                'customized_video_filename_suffix': '',  # user-defined suffix
                'video_filename_extension': 'mp4',  # video extension / container format
                'zerofill': 2,  # min digits for episode-name zero padding, <=1 no padding; dynamically widens to the season's max episode-number digit count (auto 3 digits past 100)
                # cookie auto-refresh checks the UA
                'ua': "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/107.0.0.0 Safari/537.36",
                'upload_to_server': False,
                'ftp': {  # upload files to a remote server
                    'server': '',
                    'port': '',
                    'user': '',
                    'pwd': '',
                    'tls': True,
                    'cwd': '',  # file storage directory, the directory entered first after login
                    'show_error_detail': False,
                    'max_retry_num': 15
                },
                'user_command': 'shutdown -s -t 60',
                'coolq_notify': False,
                'coolq_settings': {
                    'msg_argument_name': 'message',
                    'message_suffix': '追加的資訊',
                    'query': [
                        'http://127.0.0.1:5700/send_group_msg?access_token=abc&group_id=12345678',
                        'http://127.0.0.1:5700/send_group_msg?access_token=abc&group_id=87654321'
                    ]
                },
                'telebot_notify': False,
                'telebot_token': "",
                'telebot_use_chat_id': False,
                'telebot_chat_id': "",
                'discord_notify': False,
                'discord_token': '',
                'plex_refresh': False,
                'plex_url': '',
                'plex_token': '',
                'plex_section': '',
                'plex_naming': False, # adapt to PLEX naming rules
                'faststart_movflags': False,
                'audio_language': False,
                # Dual-audio series list the Chinese/Cantonese dub as extra episodes
                # under the SAME series sn (episode-list keys prefixed 中文配音 / 粵語).
                # Default True: only the original-audio episodes are scheduled.
                'skip_chinese_dub': True,
                # Quality floor. download_resolution is what we WANT; min_resolution is
                # the lowest we will accept. Old titles that were never mastered above
                # 720P (e.g. 2004-era series) then download at their real ceiling
                # instead of failing forever, while a degraded/guest session -- which
                # only ever offers 360P -- is still refused. Only consulted when
                # lock_resolution is on; 0 means no floor.
                'min_resolution': 720,
                'use_mobile_api': False,
                # Startup is OFFLINE: the daemon comes up paused and makes no
                # request to the site (nor the GitHub version check) until the
                # operator presses 繼續 or 立即檢查 in the dashboard.
                'start_paused': True,
                # Stop hammering the site when something is systematically broken
                # (endpoint removed, cookie expired, rate limited). After this many
                # CONSECUTIVE task failures the batch auto-pauses and waits for a
                # human. 0 disables the guard.
                'auto_pause_after_failures': 5,
                # Do not start a download with less than this many GB free on the
                # download or temp drive; the batch pauses instead. 0 disables it.
                'min_free_space_gb': 5,
                'desktop_notify': 'all',  # Windows toasts: off / problems / all
                'explore_covers': False,  # 探索 cover images (the browser fetches them from the site's CDN)
                'theme': 'auto',  # dashboard colours: auto (follow the OS) / light / dark
                'danmu': False,
                'danmu_ban_words': [],
                'check_latest_version': True,  # whether to check for new versions
                'read_sn_list_when_checking_update': True,
                'read_config_when_checking_update': True,
                'ads_time': 25,
                'mobile_ads_time': 25,
                'use_dashboard': True,
                'dashboard': {
                    'host': '127.0.0.1',
                    'port': 5000,
                    'SSL': False,
                    'BasicAuth': False,
                    'username': 'admin',
                    'password': 'admin'
                },
                'save_logs': True,
                'quantity_of_logs': 7,
                'config_version': latest_config_version,
                'database_version': latest_database_version
                }
    os.makedirs(data_dir, exist_ok=True)  # a fresh portable copy may not have a data/ directory yet
    atomic_write_text(config_path, json.dumps(settings, ensure_ascii=False, indent=4))


def __update_settings(old_settings):  # upgrade the config file
    new_settings = old_settings.copy()
    if 'check_latest_version' not in new_settings.keys():  # v2.0 added the check-for-update switch
        new_settings['check_latest_version'] = True

    if 'tls' not in new_settings['ftp'].keys():  # v2.0 added the FTP over TLS switch
        new_settings['ftp']['tls'] = True

    if 'upload_to_server' not in new_settings.keys():  # v2.0 added the upload switch
        new_settings['upload_to_server'] = False

    if 'show_error_detail' not in new_settings['ftp'].keys():  # v2.0 added the show-FTP-transfer-error switch
        new_settings['ftp']['show_error_detail'] = False

    if 'max_retry_num' not in new_settings['ftp'].keys():  # v2.0 added the FTP retransmission attempt count
        new_settings['ftp']['max_retry_num'] = 10

    if 'read_sn_list_when_checking_update' not in new_settings.keys():  # v2.0 added switch: read sn_list on every update check
        new_settings['read_sn_list_when_checking_update'] = True

    if 'multi_upload' not in new_settings.keys():  # v2.0 added the max concurrent upload tasks
        new_settings['multi_upload'] = 3

    if 'read_config_when_checking_update' not in new_settings.keys():  # v2.0 added switch: read config.json on every update check
        new_settings['read_config_when_checking_update'] = True

    if 'add_bangumi_name_to_video_filename' not in new_settings.keys():  # v3.0 added switch, filename can use just the episode name
        new_settings['add_bangumi_name_to_video_filename'] = True

    if 'segment_download_mode' not in new_settings.keys():  # v3.1 added the segment download mode switch
        new_settings['segment_download_mode'] = True

    if 'multi_downloading_segment' not in new_settings.keys():  # v3.1 added concurrent segment downloads per video in segment download mode
        new_settings['multi_downloading_segment'] = 2

    new_settings['database_version'] = latest_database_version  # v3.2 added the database version number

    if 'save_logs' not in new_settings.keys():  # v4.0 added the log switch
        new_settings['save_logs'] = True

    if 'quantity_of_logs' not in new_settings.keys():  # v4.0 added the log quantity config (one log per day)
        new_settings['quantity_of_logs'] = 7

    if 'temp_dir' not in new_settings.keys():  # v4.0 added the temp directory option
        new_settings['temp_dir'] = ''

    if 'lock_resolution' not in new_settings.keys():
        new_settings['lock_resolution'] = False  # v4.1 added the resolution lock switch

    if 'ua' not in new_settings.keys():  # v4.2 added the UA config
        new_settings['ua'] = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/72.0.3626.96 Safari/537.36"

    if 'classify_bangumi' not in new_settings.keys():
        new_settings['classify_bangumi'] = True  # v5.0 added the create-anime-directory switch

    if 'classify_season' not in new_settings.keys():
        new_settings['classify_season'] = False  # added the create-anime-season-subdirectory switch

    if 'plex_naming' not in new_settings.keys():
        new_settings['plex_naming'] = False

    if 'use_copyfile_method' not in new_settings.keys():
        # v6.0 added the video transfer method switch, set True for rclone mount compatibility
        new_settings['use_copyfile_method'] = False

    if 'zerofill' not in new_settings.keys():
        # v6.0 added episode-name zero padding; this number is the min padding digit count, <=1 means no padding;
        # dynamically widens to the season's max episode-number digit count (auto 3 digits past 100), default changed to 2
        new_settings['zerofill'] = 2

    if 'customized_bangumi_name_suffix' not in new_settings.keys():
        # v7.0 added the custom anime name suffix
        new_settings['customized_bangumi_name_suffix'] = ''

    if 'user_command' not in new_settings.keys():
        # v8.0 added running a custom command after CLI mode finishes
        # default command is shut down after one minute
        new_settings['user_command'] = 'shutdown -s -t 60'

    if 'segment_max_retry' not in new_settings.keys():
        # v9.0 added the per-segment retry count in segment mode
        new_settings['segment_max_retry'] = 8

    if 'coolq_notify' not in new_settings.keys():
        # v9.0 added the push notification to CQ feature
        new_settings['coolq_notify'] = False
        new_settings['coolq_settings'] = {
            'host': '127.0.0.1',
            'port': '5700',
            'SSL': False,
            'api': 'send_group_msg',
            'query': {
                'group_id': '123456789',
            },
            "user_message": ""
        }

    if 'telebot_notify' not in new_settings.keys():
        # added the push notification to TG feature
        new_settings['telebot_notify'] = False
        new_settings['telebot_token'] = ""
        new_settings['telebot_use_chat_id'] = False
        new_settings['telebot_chat_id'] = ""

    if 'discord_notify' not in new_settings.keys():
        # added the push notification to TG feature
        new_settings['discord_notify'] = False
        new_settings['discord_token'] = ''

    if 'plex_refresh' not in new_settings.keys():
        # added plex auto-refresh
        new_settings['plex_refresh'] = False
        new_settings['plex_url'] = ''
        new_settings['plex_token'] = ''
        new_settings['plex_section'] = ''
        new_settings['plex_naming'] = False

    if 'faststart_movflags' not in new_settings.keys():
        # v9.0 added feature: move metadata to the head of the video file
        # this feature allows faster online playback of the video
        new_settings['faststart_movflags'] = False

    if 'video_filename_extension' not in new_settings.keys():
        # v17 added the user-defined video extension
        new_settings['video_filename_extension'] = 'mp4'

    if 'audio_language' not in new_settings.keys():
        # v19 added the Japanese audio track tag  #37
        new_settings['audio_language'] = False

    if 'audio_language_jpn' in new_settings.keys():
        del new_settings['audio_language_jpn']

    if 'skip_chinese_dub' not in new_settings.keys():
        # 0.1.x fork: skip the Chinese/Cantonese dub episodes of dual-audio series
        new_settings['skip_chinese_dub'] = True

    if 'min_resolution' not in new_settings.keys():
        # 0.1.x fork: quality floor, replaces lock_resolution's exact-match-or-cancel
        new_settings['min_resolution'] = 720

    if 'start_paused' not in new_settings.keys():
        # 0.1.x fork: no outbound request at startup until the operator asks for one
        new_settings['start_paused'] = True

    if 'auto_pause_after_failures' not in new_settings.keys():
        # 0.1.x fork: auto-pause the batch after N consecutive task failures
        new_settings['auto_pause_after_failures'] = 5

    # v17.6
    for _key, _default in (('min_free_space_gb', 5), ('desktop_notify', 'all'),
                           ('explore_covers', False), ('theme', 'auto')):
        new_settings.setdefault(_key, _default)

    if 'use_dashboard' not in new_settings.keys():
        # v20 launched the web dashboard
        new_settings['use_dashboard'] = True

    if 'dashboard' not in new_settings.keys():
        new_settings['dashboard'] = {
            'host': '127.0.0.1',
            'port': 5000,
            'SSL': False,
            'BasicAuth': False,
            'username': 'admin',
            'password': 'admin'
        }

    if 'ads_time' not in new_settings.keys():
        new_settings['ads_time'] = 25

    if 'danmu' not in new_settings.keys():
        # support downloading danmaku
        # https://github.com/miyouzi/aniGamerPlus/pull/66
        new_settings['danmu'] = False

    if 'danmu_ban_words' not in new_settings.keys():
        new_settings['danmu_ban_words'] = []

    if 'use_mobile_api' not in new_settings.keys():
        # v21.0 added the use APP API option #69
        new_settings['use_mobile_api'] = False

    if 'mobile_ads_time' not in new_settings.keys():
        new_settings['mobile_ads_time'] = 25  # with the APP API the non-member ad wait time can be as low as 3s

    if 'message_suffix' not in new_settings['coolq_settings'].keys():
        # v21.1 added
        new_settings['coolq_settings']['message_suffix'] = "追加的資訊"

    if 'user_message' in new_settings['coolq_settings'].keys():
        # the QQ bot push notification can append notification content via config
        new_settings['coolq_settings']['message_suffix'] = new_settings['coolq_settings']['user_message']
        del new_settings['coolq_settings']['user_message']

    if 'msg_argument_name' not in new_settings['coolq_settings'].keys():
        # v21.1 let the user build the QQ bot URL themselves
        new_settings['coolq_settings']['msg_argument_name'] = "message"

    if 'SSL' in new_settings['coolq_settings'].keys():
        # inherit the user's config
        if new_settings['coolq_settings']['SSL']:
            req = 'https://'
        else:
            req = 'http://'
        req = req + new_settings['coolq_settings']['host'] + ':' + new_settings['coolq_settings']['port'] + '/' \
              + new_settings['coolq_settings']['api'] + '?' + urlencode(new_settings['coolq_settings']['query'])

        new_settings['coolq_settings']['query'] = [req]
        del new_settings['coolq_settings']['host']
        del new_settings['coolq_settings']['port']
        del new_settings['coolq_settings']['api']
        del new_settings['coolq_settings']['SSL']

    if 'only_use_vip' not in new_settings.keys():
        new_settings['only_use_vip'] = False

    if 'download_cd' not in new_settings.keys():
        # v24.4 download cooldown time (seconds)
        new_settings['download_cd'] = 60

    if 'parse_sn_cd' not in new_settings.keys():
        # v24.4 sn parse cooldown time (seconds)
        new_settings['parse_sn_cd'] = 5

    # 0.1.x fork: outbound proxy + gost fallback feature removed entirely;
    # silently drop these obsolete keys so old config files don't carry them.
    for _obsolete_key in ('use_proxy', 'proxy', 'no_proxy_akamai', 'proxies', 'use_gost'):
        new_settings.pop(_obsolete_key, None)

    new_settings['config_version'] = latest_config_version
    atomic_write_text(config_path, json.dumps(new_settings, ensure_ascii=False, indent=4))
    msg = '設定檔從 v' + str(old_settings['config_version']) + ' 升級到 v' + str(latest_config_version) + ' 你的有效配置不會遺失!'
    __color_print(0, msg, status=2, no_sn=True)


# Path keys a human may hand-type into config.json, and the JSON escapes such a
# raw path can accidentally form (F:\temp -> TAB, D:\new -> newline).
_HAND_TYPED_PATH_KEYS = ('bangumi_dir', 'temp_dir')
_JSON_ESCAPE_TO_RAW = str.maketrans({'\t': '\\t', '\n': '\\n', '\r': '\\r', '\b': '\\b', '\f': '\\f'})


def __loads_config(text):
    """Parse config.json, tolerating hand-edited un-escaped Windows paths.

    ``write_settings`` uses ``json.dump``, which escapes backslashes properly, so
    a file this program wrote is already valid JSON. Unconditionally re-escaping
    it (the old behaviour) is NOT idempotent: every load/save round trip doubled
    the backslashes in ``bangumi_dir`` / ``temp_dir``. ``os.path.isdir`` tolerates
    repeated separators on Windows, so the corruption grew silently.

    So: parse as-is first, and only fall back to the escaping hack when that
    fails -- which is exactly the case it was written for (a human typed
    ``F:\\capture`` into the file by hand).

    A hand-typed path can also form a VALID escape (``F:\\temp`` is a TAB), so
    the parse succeeds and the fallback never runs. Control characters cannot
    occur in a Windows path, so in the path keys they are mapped back to the
    backslash + letter they came from.
    """
    try:
        settings = json.loads(text)
    except json.JSONDecodeError:
        # Double every backslash so a raw Windows path becomes valid JSON.
        # Written with chr(92) deliberately: an re.sub replacement template
        # re-interprets backslashes, which is how this line got halved once.
        settings = json.loads(text.replace(chr(92), chr(92) * 2))
    if isinstance(settings, dict):
        for key in _HAND_TYPED_PATH_KEYS:
            if isinstance(settings.get(key), str):
                settings[key] = settings[key].translate(_JSON_ESCAPE_TO_RAW)
    return settings


def __read_settings_file():
    try:
        with open(config_path, 'r', encoding='utf-8') as f:
            return __loads_config(f.read())
    except (json.JSONDecodeError, UnicodeDecodeError):
        # if it has a BOM header, strip it; a non-UTF-8 file (e.g. cp950 saved by a
        # zh-TW editor) fails to decode instead, and must reach the same transcoding
        # rather than the reset-to-defaults handler below
        try:
            # del_bom(config_path)
            check_encoding(config_path)
            # re-read
            with open(config_path, 'r', encoding='utf-8') as f:
                return __loads_config(f.read())
        except BaseException as e:
            __color_print(0, '讀取配置發生異常, 將重置配置! ' + str(e), status=1, no_sn=True)
            __init_settings()
            with open(config_path, 'r', encoding='utf-8') as f:
                return json.load(f)
    except BaseException as e:
        __color_print(0, '讀取配置發生異常, 將重置配置! ' + str(e), status=1, no_sn=True)
        __init_settings()
        with open(config_path, 'r', encoding='utf-8') as f:
            return json.load(f)


def del_bom(path, display=True):
    # handle UTF-8-BOM
    have_bom = False
    with open(path, 'rb') as f:
        content = f.read()
        if content.startswith(codecs.BOM_UTF8):
            content = content[len(codecs.BOM_UTF8):]
            have_bom = True
    if have_bom:
        filename = os.path.split(path)[1]
        if display:
            __color_print(0, '發現 ' + filename + ' 帶有BOM頭, 將移除後儲存', no_sn=True)
        try_counter = 0
        while True:
            try:
                with open(path, 'wb') as f:
                    f.write(content)
            except BaseException as e:
                if try_counter > 3:
                    if display:
                        __color_print(0, '無BOM ' + filename + ' 儲存失敗! 發生異常: ' + str(e), status=1, no_sn=True)
                    raise e
                random_wait_time = random.uniform(2, 5)
                time.sleep(random_wait_time)
                try_counter = try_counter + 1
            else:
                if display:
                    __color_print(0, '無BOM ' + filename + ' 儲存成功', status=2, no_sn=True)
                break


# Remember which configured dirs we've already warned about, so the fallback
# warning fires once per path per process. read_settings runs every scheduling
# cycle, so an un-deduped warning would flood the log.
_warned_dir_fallback = set()


def __warn_dir_fallback(name, configured, fallback):
    # A configured-but-missing download/temp dir is a silent-fallback trap,
    # especially right after moving to a new PC (the drive/folder isn't there yet).
    # Warn loudly ONCE. An empty configured value just means "not customized" — no
    # warning. `name` doubles as the dedup key.
    if not configured or name in _warned_dir_fallback:
        return
    _warned_dir_fallback.add(name)
    __color_print(0, 'config.json 指定的 ' + name + ' 不存在: ' + str(configured)
                  + ' — 已暫時改用 ' + str(fallback)
                  + '。若剛搬遷到新電腦，請建立原資料夾，或到「設定」分頁修改下載/暫存目錄。',
                  status=1, no_sn=True)


def read_settings(config=''):
    if config == '':
        if not os.path.exists(config_path):
            __init_settings()

        settings = __read_settings_file()
    else:
        # used to check whether the config returned from the web dashboard is valid
        settings = config

    if 'database_version' in settings.keys():
        if settings['database_version'] < latest_database_version:
            __update_database(settings['database_version'])
    else:
        # if this config version has no database_version field, the database version should be 1.0
        settings['database_version'] = 1.0
        __update_database(1.0)

    if settings['config_version'] < latest_config_version:
        __update_settings(settings)  # upgrade config
        settings = __read_settings_file()  # reload

    if settings['ftp']['port']:
        settings['ftp']['port'] = int(settings['ftp']['port'])

    # sanity guards
    settings['check_frequency'] = int(settings['check_frequency'])
    settings['download_resolution'] = str(settings['download_resolution'])
    settings['multi-thread'] = int(settings['multi-thread'])
    settings['zerofill'] = int(settings['zerofill'])  # ensure it is an integer
    if not re.match(r'^(all|latest|largest-sn)$', settings['default_download_mode']):
        settings['default_download_mode'] = 'latest'  # if an illegal mode is entered, reset to latest mode
    if settings['quantity_of_logs'] < 1:  # log quantity cannot be less than 1
        settings['quantity_of_logs'] = 7

    if not settings['ua']:
        # if the ua field is empty
        settings['ua'] = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/72.0.3626.96 Safari/537.36"

    # if the user customized the anime directory and it exists
    if settings['bangumi_dir'] and os.path.exists(settings['bangumi_dir']):
        # normalize the anime path
        settings['bangumi_dir'] = os.path.abspath(settings['bangumi_dir'])
    else:
        # not customized -> local bangumi dir; customized-but-missing -> warn loudly
        __warn_dir_fallback('bangumi_dir', settings['bangumi_dir'],
                            os.path.join(data_dir, 'bangumi'))
        settings['bangumi_dir'] = os.path.join(data_dir, 'bangumi')

    # if the user customized the temp directory and it exists
    if settings['temp_dir'] and os.path.exists(settings['temp_dir']):
        # normalize the temp path
        settings['temp_dir'] = os.path.abspath(settings['temp_dir'])
    else:
        # not customized -> local temp dir; customized-but-missing -> warn loudly
        __warn_dir_fallback('temp_dir', settings['temp_dir'],
                            os.path.join(data_dir, 'temp'))
        settings['temp_dir'] = os.path.join(data_dir, 'temp')

    settings['working_dir'] = working_dir
    settings['AniGamerDownloader_version'] = AniGamerDownloader_version

    if settings['multi-thread'] > max_multi_thread:
        # if the thread count exceeds the limit
        settings['multi-thread'] = max_multi_thread

    if settings['multi_downloading_segment'] > max_multi_downloading_segment:
        # if the concurrent segment count exceeds the limit
        settings['multi_downloading_segment'] = max_multi_downloading_segment

    if settings['video_filename_extension'].lower() == 'flv':
        # the flv format produces broken output, force reset
        settings['video_filename_extension'] = 'mp4'

    if settings['video_filename_extension'].lower() != 'mp4':
        # if the container format is not mp4, force-disable metadata fronting
        settings['faststart_movflags'] = False

    if settings['save_logs']:
        # delete expired logs
        __remove_superfluous_logs(settings['quantity_of_logs'])

    if settings['use_dashboard']:
        # if the dashboard is enabled, check whether the Dashboard directory exists
        if not os.path.exists(web_dir):
            settings['use_dashboard'] = False
            __color_print(0, 'Web控制面板', '未發現控制面板所必須的 web 資料夾, 強制禁用控制面板!', no_sn=True, status=1)
            # only this one key: `settings` already carries the fallback dirs, and
            # dumping it whole would store a missing download dir as ''
            update_settings_keys({'use_dashboard': False})

    return settings


def check_encoding(file_path):
    # detect file encoding, convert non-UTF-8 encodings to UTF-8
    with open(file_path, 'rb') as f:
        data = f.read()
    file_encoding = chardet.detect(data)['encoding']  # detect file encoding
    if file_encoding == 'utf-8' or file_encoding == 'ascii':
        # if it is UTF-8 encoded, no action needed
        return
    if file_encoding and file_encoding.lower() == 'big5':
        # chardet reports cp950 (Windows' Big5 superset, what zh-TW editors save) as
        # Big5, and plain big5 cannot decode cp950-only bytes such as the euro sign
        file_encoding = 'cp950'
    # if it is another encoding, convert to UTF-8, including handling the BOM header.
    # Decode BEFORE opening for write: 'wb' truncates, so a failed decode used to
    # leave an empty sn_list.txt / cookie.txt / config.json behind.
    text = data.decode(file_encoding)
    __color_print(0, '檔案讀取', file_path + ' 編碼為 ' + file_encoding + ' 將轉碼為 UTF-8', no_sn=True, status=1)
    with open(file_path, 'wb') as f2:
        f2.write(text.encode('utf-8'))
    __color_print(0, '檔案讀取', file_path + ' 轉碼成功', no_sn=True, status=2)


def lint_sn_list(text):
    """Lines of an sn_list that the parser will NOT take the way they look.

    ``read_sn_list`` is deliberately forgiving: a line it cannot read is skipped
    and an unknown mode quietly becomes the default. That is right for the daemon
    and wrong for the person who just typed ``lastest``. This applies the same
    rules to ``text`` without touching any file and reports what would be
    ignored or reinterpreted. Returns ``[{'line', 'text', 'problem'}]`` (1-based
    line numbers); an empty list means every line parses as written.
    """
    problems = []
    first_seen = {}
    for number, raw in enumerate(text.splitlines(), 1):
        if raw.startswith('@'):
            continue  # category line
        body = re.sub(r' +', ' ', re.sub(r'#.*', '', raw).strip())
        if not body:
            continue  # blank or comment-only
        parts = body.split(' ')

        def flag(problem):
            problems.append({'line': number, 'text': raw.strip(), 'problem': problem})

        if not re.match(r'^\d+$', parts[0]):
            flag('開頭不是 sn 數字, 這一行會被忽略')
            continue
        if len(parts) > 1 and not parts[1].startswith('<') \
                and not re.match(r'^(all|latest|largest-sn)$', parts[1]):
            flag('看不懂的模式「' + parts[1] + '」, 會改用預設下載模式')
        sn = int(parts[0])
        if sn in first_seen:
            flag('sn 與第 ' + str(first_seen[sn]) + ' 行重複, 以這一行為準')
        else:
            first_seen[sn] = number
    return problems


def read_sn_list():
    settings = read_settings()

    # sanity guard https://github.com/miyouzi/aniGamerPlus/issues/5
    error_sn_list_path = sn_list_path.replace('sn_list.txt', 'sn_list.txt.txt')
    if os.path.exists(error_sn_list_path):
        os.rename(error_sn_list_path, sn_list_path)

    if not os.path.exists(sn_list_path):
        return {}

    if not os.path.getsize(sn_list_path):
        # if the file is empty, https://github.com/miyouzi/aniGamerPlus/issues/38
        return {}

    # del_bom(sn_list_path)  # strip BOM
    check_encoding(sn_list_path)
    with open(sn_list_path, 'r', encoding='utf-8') as f:
        sn_dict = {}
        bangumi_tag = ''
        for i in f.readlines():
            if re.match(r'^@.+', i):  # read the anime category
                bangumi_tag = i[1:-1]
                continue
            elif re.match(r'^@ *', i):
                bangumi_tag = ''
                continue
            i = re.sub(r'#.*', '', i).strip()  # delete comments (the last line may have no \n)
            i = re.sub(r' +', ' ', i)  # remove extra spaces
            a = i.split(" ")
            if not a[0]:  # skip pure-comment lines
                continue
            if re.match(r'^\d+$', a[0]):
                rename = ''
                if len(a) > 1:  # if a download mode is explicitly specified
                    if re.match(r'^(all|latest|largest-sn)$', a[1]):  # only accept legal modes
                        sn_dict[int(a[0])] = {'mode': a[1]}
                    else:
                        sn_dict[int(a[0])] = {'mode': settings['default_download_mode']}  # replace any illegal mode with the default mode
                    # whether anime rename is configured
                    if re.match(r'.*<.*>.*', i):
                        rename = re.findall(r'<.*>', i)[0][1:-1]
                else:  # if no download mode is specified, use the default setting
                    sn_dict[int(a[0])] = {'mode': settings['default_download_mode']}
                bangumi_tag = re.sub(r"( )+$", "", bangumi_tag)
                sn_dict[int(a[0])]['tag'] = bangumi_tag
                sn_dict[int(a[0])]['rename'] = rename
        return sn_dict


def time_stamp_to_time(timestamp):
    # convert a timestamp to a time: 1479264792 to 2016-11-16 10:53:12
    # code from: https://www.cnblogs.com/shaosks/p/5614630.html
    timeStruct = time.localtime(timestamp)
    return time.strftime('%Y-%m-%d %H:%M:%S', timeStruct)


def read_latest_version_on_github():
    req = 'https://api.github.com/repos/lilasrepo/AniGamerDownloader/releases/latest'
    session = requests.session()
    remote_version = {}
    try:
        latest_releases_info = session.get(req, timeout=3).json()
        remote_version['tag_name'] = latest_releases_info['tag_name']
        remote_version['body'] = latest_releases_info['body']  # update content
        __color_print(0, '檢查更新', '檢查更新成功', no_sn=True, display=False)
    except:
        remote_version['tag_name'] = AniGamerDownloader_version  # failed to fetch the github version number
        remote_version['body'] = ''
        __color_print(0, '檢查更新', '檢查更新失敗', no_sn=True, display=False)
    return remote_version


def __remove_superfluous_logs(max_num):
    if os.path.exists(logs_dir):
        # Only the daily download logs (YYYY-MM-DD.log) are rotated. data/logs/ also
        # holds web.log*, desktop-child.log and the diag/ directory; counting those
        # toward the quota meant "keep 7" kept fewer than 7 days.
        logs_list = [x for x in os.listdir(logs_dir)
                     if re.match(r'^\d{4}-\d{2}-\d{2}\.log$', x)
                     and os.path.isfile(os.path.join(logs_dir, x))]
        if len(logs_list) > max_num:
            logs_list.sort()
            logs_need_remove = logs_list[0:len(logs_list) - max_num]
            for log in logs_need_remove:
                log_path = os.path.join(logs_dir, log)
                os.remove(log_path)
                __color_print(0, '刪除過期日誌: ' + log, no_sn=True, display=False)


# Serialises every config.json writer in this process. Re-entrant because
# read_settings can itself write (update_settings_keys) while a writer holds it.
# The window it closes: atomic_write_text's retry sleeps, and under gevent that
# yields to another writer using the same config.json.tmp name. It does NOT cover
# a second process (cli.py one-shots are not single-instance locked).
_settings_lock = threading.RLock()

# the two user-configurable dirs and the data/ subfolder each falls back to
_DIR_DEFAULTS = (('bangumi_dir', 'bangumi'), ('temp_dir', 'temp'))


def update_settings_keys(changes):
    """Persist ONLY ``changes`` (top-level keys); everything else stays as it is on disk.

    The alternative -- dumping a whole settings dict (:func:`write_settings`) --
    writes back whatever that dict happens to hold: a snapshot older than the
    operator's last save, or the ``data/bangumi`` fallback that ``read_settings``
    substitutes for a download dir whose drive is offline (stored as '', so the
    real path was lost). Prefer this for any single-purpose write.
    """
    with _settings_lock:
        current = __read_settings_file()
        current.update(changes)
        atomic_write_text(config_path, json.dumps(current, ensure_ascii=False, indent=4))


def read_raw_dirs():
    """``bangumi_dir`` / ``temp_dir`` exactly as stored ('' = not customised).

    ``read_settings`` returns the EFFECTIVE dirs (fallback applied), which is what
    the downloader needs. An editor needs what the operator typed, even while the
    drive is offline -- otherwise saving the form stores the fallback.
    """
    with _settings_lock:
        raw = __read_settings_file()
    return {key: raw.get(key) or '' for key, _ in _DIR_DEFAULTS}


def __dir_to_store(typed, default):
    # What to persist for a dir the operator typed: an existing dir is made
    # absolute; one that does not exist (yet, or right now) is kept AS TYPED --
    # read_settings warns loudly and falls back at run time; the default location
    # is stored as '' ("not customised"), as it always was.
    value = str(typed or '').strip()
    if value and os.path.exists(value):
        value = os.path.abspath(value)
    if value and os.path.normcase(os.path.abspath(value)) == os.path.normcase(os.path.abspath(default)):
        value = ''
    return value


def save_web_settings(form):
    """Save the settings page: ``form`` is ``{key: value}`` for the keys it edits.

    Read-modify-write on the raw file, so keys the page does not show and dirs
    that are merely offline are left alone. Values go through ``read_settings``
    first -- it normalises them, and raises on junk before anything is written.
    """
    with _settings_lock:
        merged = dict(__read_settings_file())
        merged.update(form)
        normalised = read_settings(dict(merged))
        changes = {key: normalised[key] for key in form if key in normalised}
        for key, subdir in _DIR_DEFAULTS:
            if key in form:
                changes[key] = __dir_to_store(form[key], os.path.join(data_dir, subdir))
        update_settings_keys(changes)


def write_settings(web_config):
    # Whole-dict save. Kept for the engine's default settings_writer and for
    # callers that really own the whole dict; the daemon and the web layer use
    # update_settings_keys / save_web_settings instead (see their docstrings).
    with _settings_lock:
        # Normalize a COPY: read_settings mutates its argument and the keys deleted
        # below must not vanish from the caller's dict -- the engine passes the
        # daemon's live settings here, and losing working_dir broke later builds.
        web_config = read_settings(dict(web_config))

        # restore the config
        a = os.path.join(data_dir, 'bangumi')  # default anime directory
        b = os.path.join(data_dir, 'temp')  # default temp directory
        if os.path.normcase(web_config['bangumi_dir']) == os.path.normcase(a):
            web_config["bangumi_dir"] = ''
        if os.path.normcase(web_config['temp_dir']) == os.path.normcase(b):
            web_config['temp_dir'] = ''
        del web_config['working_dir']
        del web_config['AniGamerDownloader_version']

        # write the config to disk
        atomic_write_text(config_path, json.dumps(web_config, ensure_ascii=False, indent=4))


def write_sn_list(sn_list_content):
    atomic_write_text(sn_list_path, sn_list_content)


def get_local_ip():
    # UDP connect sends no packet; it only asks the OS which interface would route out
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(('8.8.8.8', 80))
        local_ip = s.getsockname()[0]
    except OSError:
        local_ip = '127.0.0.1'  # offline: no route out
    finally:
        s.close()
    return local_ip


if __name__ == '__main__':
    pass
