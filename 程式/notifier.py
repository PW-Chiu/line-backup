# -*- coding: utf-8 -*-
"""Windows 通知與手機通知（ntfy）"""
import json
import subprocess
import urllib.request

PS_TOAST = r"""
$ErrorActionPreference = 'Stop'
[Windows.UI.Notifications.ToastNotificationManager, Windows.UI.Notifications, ContentType = WindowsRuntime] > $null
[Windows.Data.Xml.Dom.XmlDocument, Windows.Data.Xml.Dom.XmlDocument, ContentType = WindowsRuntime] > $null
$t = [System.Security.SecurityElement]::Escape($env:TOAST_TITLE)
$b = [System.Security.SecurityElement]::Escape($env:TOAST_BODY)
$xml = New-Object Windows.Data.Xml.Dom.XmlDocument
$xml.LoadXml("<toast><visual><binding template='ToastGeneric'><text>$t</text><text>$b</text></binding></visual></toast>")
$app = '{1AC14E77-02E7-4E5D-B744-2EB1AE5198B7}\WindowsPowerShell\v1.0\powershell.exe'
[Windows.UI.Notifications.ToastNotificationManager]::CreateToastNotifier($app).Show([Windows.UI.Notifications.ToastNotification]::new($xml))
"""


def windows(title, body):
    import os
    env = dict(os.environ, TOAST_TITLE=title, TOAST_BODY=body)
    try:
        subprocess.run(["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", PS_TOAST],
                       env=env, timeout=20, capture_output=True,
                       creationflags=0x08000000)  # 不跳出黑色視窗
        return True
    except Exception:
        return False


def ntfy(cfg, title, body, priority=3, tags=None):
    topic = (cfg.get("ntfy_topic") or "").strip()
    if not topic:
        return False
    data = {"topic": topic, "title": title, "message": body, "priority": priority}
    if tags:
        data["tags"] = tags
    req = urllib.request.Request(cfg.get("ntfy_server") or "https://ntfy.sh",
                                 data=json.dumps(data).encode("utf-8"),
                                 headers={"Content-Type": "application/json"})
    try:
        urllib.request.urlopen(req, timeout=15).read()
        return True
    except Exception:
        return False


def notify(cfg, title, body, important=False):
    if cfg.get("notifications") is False or cfg.get("enabled") is False:       # 設定頁面關掉的
        return
    windows(title, body)
    ntfy(cfg, title, body, priority=4 if important else 3,
         tags=["warning"] if important else ["floppy_disk"])
