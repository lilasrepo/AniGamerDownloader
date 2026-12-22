#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Windows toast notifications, through the PowerShell that ships with Windows.

No dependency and no network. The text travels in environment variables, never
inside the script, so a title cannot become PowerShell code. Every toast carries
the same tag: a new one replaces the previous one instead of piling up during a
long batch. Best effort -- a failure is logged and never reaches the caller.
"""

import os
import subprocess
import threading

from core.logging import err_print

APP_ID = 'AniGamerDownloader'

# The HKCU key only gives the toast its sender name; without it Windows drops a
# toast from an unregistered sender.
_SCRIPT = r'''
$ErrorActionPreference = 'Stop'
$id = $env:AGD_TOAST_APP
$key = "HKCU:\Software\Classes\AppUserModelId\$id"
if (-not (Test-Path $key)) {
  New-Item -Path $key -Force | Out-Null
  New-ItemProperty -Path $key -Name DisplayName -Value $id -PropertyType String -Force | Out-Null
}
[Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, ContentType = WindowsRuntime] | Out-Null
$xml = [Windows.UI.Notifications.ToastNotificationManager]::GetTemplateContent([Windows.UI.Notifications.ToastTemplateType]::ToastText02)
$text = $xml.GetElementsByTagName('text')
$text.Item(0).AppendChild($xml.CreateTextNode($env:AGD_TOAST_TITLE)) | Out-Null
$text.Item(1).AppendChild($xml.CreateTextNode($env:AGD_TOAST_BODY)) | Out-Null
$toast = [Windows.UI.Notifications.ToastNotification]::new($xml)
$toast.Tag = 'agd'
[Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier($id).Show($toast)
'''

# setting value -> the kinds it lets through
LEVELS = {'off': (), 'problems': ('problem',), 'all': ('problem', 'done')}


def wanted(level, kind):
    return kind in LEVELS.get(level, ())


def _show(title, body):
    exe = os.path.join(os.environ.get('SystemRoot', r'C:\Windows'),
                       'System32', 'WindowsPowerShell', 'v1.0', 'powershell.exe')
    env = dict(os.environ, AGD_TOAST_APP=APP_ID, AGD_TOAST_TITLE=title[:120], AGD_TOAST_BODY=body[:240])
    # powershell.exe (5.1) must not inherit PowerShell 7's module path
    env.pop('PSModulePath', None)
    try:
        p = subprocess.run([exe, '-NoProfile', '-NonInteractive', '-Command', _SCRIPT], env=env,
                           stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
                           timeout=30, creationflags=0x08000000)
        if p.returncode != 0:
            raise RuntimeError(p.stderr.decode('utf-8', 'replace').strip()[:200])
        return True
    except Exception as e:
        err_print(0, '桌面通知', '無法顯示: ' + str(e), no_sn=True, status=1, display=False)
        return False


def send(level, kind, title, body):
    if os.name == 'nt' and wanted(level, kind):
        threading.Thread(target=_show, args=(str(title), str(body)), daemon=True).start()
