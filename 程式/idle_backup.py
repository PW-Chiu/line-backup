# -*- coding: utf-8 -*-
"""
閒置時自動備份：登入 Windows 後在背景等著，你連續 N 分鐘沒碰鍵盤滑鼠，就跑一次 backup.py。

- 一天成功一次就好；每天「最早幾點」（config 的 schedule_time）之後，第一次閒置夠久就開始。
  那個時間電腦沒開也沒關係：開機登入後，只要閒置夠久就補做（前幾天沒備份到的也會一起存）。
- 你一動滑鼠，backup.py 會立刻停下，記成「今天還沒備份」，等你下次離開電腦再接著做（已存的不會重做）。
- 螢幕鎖定時不跑（LINE 視窗看不到）。
- 每天另外跑一次舊檔整理 archive.py（壓縮 365 天沒碰的、三年沒碰的先通知再刪）；它不碰畫面，不用等閒置。
- 設定（config.json）：idle_minutes（預設 10）、schedule_time（每天最早幾點開始，預設 08:00）
- 紀錄：logs/閒置備份.log、data/idle_runner.json

    pythonw idle_backup.py          由「啟動」資料夾的捷徑在登入時開啟
    python  idle_backup.py --now    測試：只檢查一次目前狀態，不備份
"""
import ctypes
import datetime
import json
import os
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

import config                                   # noqa: E402
from guard import is_locked, logon_ui_running   # noqa: E402

STATE = os.path.join(HERE, "data", "idle_runner.json")
LOG = os.path.join(HERE, "logs", "閒置備份.log")
PYTHON = os.path.join(os.path.dirname(sys.executable), "python.exe")
CHECK_EVERY = 30            # 秒
RETRY_AFTER_ERROR = 60 * 60
MAX_ERRORS_PER_DAY = 3


class LASTINPUTINFO(ctypes.Structure):
    _fields_ = [("cbSize", ctypes.c_uint), ("dwTime", ctypes.c_uint)]


def idle_seconds():
    li = LASTINPUTINFO()
    li.cbSize = ctypes.sizeof(li)
    ctypes.windll.user32.GetLastInputInfo(ctypes.byref(li))
    return (ctypes.windll.kernel32.GetTickCount() - li.dwTime) / 1000.0


def log(*a):
    os.makedirs(os.path.dirname(LOG), exist_ok=True)
    line = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S ") + " ".join(str(x) for x in a)
    with open(LOG, "a", encoding="utf-8") as f:
        f.write(line + "\n")
    if sys.stdout:
        try:
            print(line, flush=True)
        except Exception:
            pass


def load():
    try:
        with open(STATE, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def save(st):
    os.makedirs(os.path.dirname(STATE), exist_ok=True)
    with open(STATE, "w", encoding="utf-8") as f:
        json.dump(st, f, ensure_ascii=False, indent=1)


def single_instance():
    """同一個登入只開一個（重複點捷徑不會跑兩份）"""
    h = ctypes.windll.kernel32.CreateMutexW(None, False, "Local\\LineBackupIdleRunner")
    if ctypes.windll.kernel32.GetLastError() == 183:      # ERROR_ALREADY_EXISTS
        return None
    return h


def run_backup():
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    p = subprocess.run([PYTHON, os.path.join(HERE, "backup.py"), "--quiet-abort"], cwd=HERE,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, creationflags=flags)
    return p.returncode


ARCHIVE_LOG = os.path.join(HERE, "logs", "舊檔整理.log")


def start_archive():
    """舊檔整理（壓縮、三年刪除）在旁邊跑，不擋住閒置備份（TeraBox 大檔下載很慢，可能要很久）"""
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    os.makedirs(os.path.dirname(ARCHIVE_LOG), exist_ok=True)
    f = open(ARCHIVE_LOG, "a", encoding="utf-8")
    f.write("\n==== " + datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S") + " ====\n")
    f.flush()
    return subprocess.Popen([PYTHON, os.path.join(HERE, "archive.py")], cwd=HERE, stdout=f, stderr=subprocess.STDOUT,
                            creationflags=flags, env={**os.environ, "PYTHONIOENCODING": "utf-8"})


def earliest_today(cfg):
    """今天最早幾點可以開始備份"""
    try:
        h, m = (int(x) for x in str(cfg.get("schedule_time") or "08:00").split(":"))
    except ValueError:
        h, m = 8, 0
    return datetime.datetime.now().replace(hour=h, minute=m, second=0, microsecond=0)


def main():
    if "--now" in sys.argv:
        cfg = config.load()
        st = load()
        print("閒置秒數:", round(idle_seconds()), "需要:", int(cfg.get("idle_minutes", 10)) * 60)
        print("螢幕鎖定:", is_locked() or logon_ui_running())
        print("今天最早:", earliest_today(cfg).strftime("%H:%M"), "現在可以開始:", datetime.datetime.now() >= earliest_today(cfg))
        print("今天已完成:", st.get("done") == datetime.date.today().isoformat(), st)
        return
    if not single_instance():
        return
    log("閒置自動備份已啟動")
    rearm = True          # 中止後要等你回來用過電腦、再次離開，才重試
    arch = None
    wait_until = 0
    while True:
        try:
            cfg = config.load()
            if cfg.get("enabled") is False:
                time.sleep(CHECK_EVERY)
                continue
            need = max(1, int(cfg.get("idle_minutes", 10))) * 60
            today = datetime.date.today().isoformat()
            st = load()
            if st.get("day") != today:
                st = {"day": today, "errors": 0, "aborts": 0, "done": st.get("done", "")}
                save(st)
            if arch is not None and arch.poll() is not None:
                log("舊檔整理" + ("完成" if arch.returncode == 0 else f"出錯（{arch.returncode}）") + "，詳情看 logs/舊檔整理.log")
                arch = None
            if arch is None and st.get("archived") != today and datetime.datetime.now().hour >= 3:
                arch = start_archive()
                st["archived"] = today
                save(st)
                log("開始舊檔整理（在旁邊跑）")
            idle = idle_seconds()
            if idle < 60:
                rearm = True
            if (st.get("done") != today and rearm and time.time() >= wait_until
                    and datetime.datetime.now() >= earliest_today(cfg)
                    and st.get("errors", 0) < MAX_ERRORS_PER_DAY and idle >= need
                    and not is_locked() and not logon_ui_running()):
                log(f"已閒置 {int(idle // 60)} 分鐘，開始備份")
                code = run_backup()
                if code == 0:
                    st["done"] = today
                    st["last_ok"] = datetime.datetime.now().strftime("%Y-%m-%d %H:%M")
                    log("備份完成")
                elif code == 2:
                    rearm = False
                    st["aborts"] = st.get("aborts", 0) + 1
                    st["last_abort"] = datetime.datetime.now().strftime("%Y-%m-%d %H:%M")
                    log(f"備份中止（有人用電腦、螢幕鎖定或 LINE 沒開），今天還沒備份；等你用過電腦、下次再閒置 {need // 60} 分鐘就接著做")
                else:
                    st["errors"] = st.get("errors", 0) + 1
                    wait_until = time.time() + RETRY_AFTER_ERROR
                    log(f"備份出錯（今天第 {st['errors']} 次），1 小時後再試；詳情看 logs 裡今天的紀錄")
                save(st)
        except Exception as ex:
            log("閒置監看出錯：", ex)
        time.sleep(CHECK_EVERY)


if __name__ == "__main__":
    main()
