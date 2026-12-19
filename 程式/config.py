# -*- coding: utf-8 -*-
"""設定檔 config.json（第一次執行會自動從預設值建立）"""
import os
import json

HERE = os.path.dirname(os.path.abspath(__file__))
CONFIG_PATH = os.path.join(HERE, "config.json")

DEFAULTS = {
    "_說明": "修改後存檔即可，下次執行生效。路徑可以用 %USERPROFILE% 這類環境變數。",
    "output_dir": r"%USERPROFILE%\Documents\LINE備份",
    "download_dir": r"%USERPROFILE%\Downloads",
    "chats": [],                        # 要備份的聊天室：用「設定.bat」打開設定頁面勾選
    "exclude_kinds": [],
    "exclude_exts": [],
    "first_run_days": 60,
    "max_attempts": 3,
    "rename_photos": True,
    "gemini_api_key": "",
    "gemini_model": "gemini-2.5-flash",
    "ntfy_topic": "",
    "enabled": True,                    # 總開關：False＝停用（不備份、不上傳、不整理舊檔、不通知）
    "notifications": True,              # 總開關：False 就完全不發 Windows 和手機通知
    "idle_minutes": 10,                 # 閒置幾分鐘後自動備份
    "compress_days": 365,               # 多久沒碰就封存（壓縮）
    "delete_days": 1095,                # 多久沒碰就刪除（三年）
    "delete_notice_days": 7,            # 刪除前幾天先通知
    "ntfy_server": "https://ntfy.sh",
    "schedule_time": "08:00",           # 每天最早幾點開始（之後第一次閒置夠久就備份）
    "terabox_cookie": "",
    "terabox_root": "/LINE備份",
    "staging_dir": r"%TEMP%\LINE備份暫存",
    "delete_line_copies": True,
    "viewer_theme": "shelf",            # 看檔 App 的外觀（themes 資料夾裡的檔名）
}


def load():
    cfg = dict(DEFAULTS)
    if os.path.exists(CONFIG_PATH):
        with open(CONFIG_PATH, encoding="utf-8-sig") as f:
            cfg.update(json.load(f))
    else:
        save(cfg)
    for k in ("output_dir", "download_dir", "staging_dir"):
        cfg[k] = os.path.expandvars(cfg[k])
    cfg["exclude_exts"] = [e.lower().lstrip(".") for e in cfg.get("exclude_exts") or []]
    return cfg


def save(cfg):
    with open(CONFIG_PATH, "w", encoding="utf-8") as f:
        json.dump(cfg, f, ensure_ascii=False, indent=2)
