# -*- coding: utf-8 -*-
"""
一鍵維護：
    python maintenance.py disable              停用所有功能（不備份、不上傳、不整理舊檔、不通知、不自動啟動）
    python maintenance.py enable               重新啟用
    python maintenance.py uninstall            刪除這個工具的所有東西（會一步一步問）
    python maintenance.py uninstall --dry-run  只列出會刪什麼，什麼都不動
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import config  # noqa: E402

STARTUP = os.path.join(os.environ.get("APPDATA", ""), r"Microsoft\Windows\Start Menu\Programs\Startup")
SHORTCUTS = ["LINE備份手機看檔.lnk", "LINE備份閒置自動備份.lnk"]
TASKS = ["LINE自動備份", "LINE備份檔案管理"]
NOWIN = getattr(subprocess, "CREATE_NO_WINDOW", 0)


PARKED = os.path.join(HERE, "data", "停用的啟動捷徑")
TOOL_DIR = os.path.dirname(HERE)                       # 外面那層（放「設定.bat」的資料夾）
OUTER_FILES = ["設定.bat", "README.md", "LICENSE", ".gitignore"]


def set_flags(**kw):
    with open(config.CONFIG_PATH, encoding="utf-8-sig") as f:
        raw = json.load(f)
    raw.update(kw)
    config.save(raw)


def disable():
    set_flags(enabled=False, notifications=False)
    for p in our_processes():
        try:
            p.kill()
            print("已停止", " ".join(p.cmdline())[-60:])
        except Exception as ex:
            print("停止失敗", p.pid, ex)
    os.makedirs(PARKED, exist_ok=True)
    for n in SHORTCUTS:
        src = os.path.join(STARTUP, n)
        if os.path.exists(src):
            shutil.move(src, os.path.join(PARKED, n))
            print("已取消登入時自動啟動：", n)
    print("\n已停用所有功能：")
    print("  - 不再自動備份 LINE、不上傳 TeraBox、不整理（壓縮／刪除）舊檔")
    print("  - 不發 Windows 通知和手機通知")
    print("  - 看檔 App 和閒置自動備份已停止，登入時也不會再自動開")
    print("  - 雲端和電腦上的檔案都沒有刪；想看舊備份仍可在設定頁面按「在電腦上看備份」")
    print("想再用：設定頁面「操作」→「重新啟用」。想連檔案一起刪：「操作」→「刪除這個工具」。")


def install_startup(start=True):
    """登入 Windows 時自動開：閒置自動備份、看檔 App。用這台電腦自己的 pythonw，不寫死路徑。"""
    pyw = os.path.join(os.path.dirname(sys.executable), "pythonw.exe")
    if not os.path.exists(pyw):
        pyw = sys.executable
    items = [("LINE備份閒置自動備份.lnk", "idle_backup.py", "", "LINE 備份：電腦閒置時自動備份"),
             ("LINE備份手機看檔.lnk", "manager.py", " --remote --no-browser", "LINE 備份：手機看檔")]
    ps = "$sh = New-Object -ComObject WScript.Shell\n"
    for lnk, script, args, desc in items:
        q = lambda s: s.replace("'", "''")
        ps += (f"$s = $sh.CreateShortcut('{q(os.path.join(STARTUP, lnk))}'); $s.TargetPath = '{q(pyw)}'; "
               f"$s.Arguments = '\"{q(os.path.join(HERE, script))}\"{args}'; $s.WorkingDirectory = '{q(HERE)}'; "
               f"$s.WindowStyle = 7; $s.Description = '{q(desc)}'; $s.Save()\n")
    subprocess.run(["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", ps], creationflags=NOWIN)
    subprocess.run(["schtasks", "/delete", "/f", "/tn", "LINE自動備份"], capture_output=True, creationflags=NOWIN)
    for lnk, *_ in items:
        print(("已設定" if os.path.exists(os.path.join(STARTUP, lnk)) else "設定失敗：") + "登入時自動開啟 " + lnk[:-4])
    if start:
        running = " ".join(" ".join(p.cmdline()) for p in our_processes())
        for script, args, name in (("idle_backup.py", [], "閒置自動備份"), ("manager.py", ["--remote", "--no-browser"], "看檔 App")):
            if script not in running:
                subprocess.Popen([pyw, os.path.join(HERE, script)] + args, cwd=HERE, creationflags=NOWIN)
                print("已啟動", name)


def enable():
    set_flags(enabled=True, notifications=True)
    pyw = os.path.join(os.path.dirname(sys.executable), "pythonw.exe")
    for n in SHORTCUTS:
        src = os.path.join(PARKED, n)
        if os.path.exists(src):
            shutil.move(src, os.path.join(STARTUP, n))
            print("已恢復登入時自動啟動：", n)
    if not all(os.path.exists(os.path.join(STARTUP, n)) for n in SHORTCUTS):
        install_startup(start=False)
    running = " ".join(" ".join(p.cmdline()) for p in our_processes())
    for script, args in (("manager.py", ["--remote", "--no-browser"]), ("idle_backup.py", [])):
        if script not in running:
            subprocess.Popen([pyw, os.path.join(HERE, script)] + args, cwd=HERE, creationflags=NOWIN)
            print("已啟動", script)
    import notifier
    notifier.notify(config.load(), "LINE 備份", "已重新啟用：閒置自動備份、上傳、舊檔整理、通知都打開了。")
    print("\n已重新啟用所有功能（剛剛發了一則測試通知）。")


def set_notifications(on):
    with open(config.CONFIG_PATH, encoding="utf-8-sig") as f:
        raw = json.load(f)
    raw["notifications"] = bool(on)
    config.save(raw)
    if on:
        import notifier
        notifier.notify(config.load(), "LINE 備份", "通知已重新開啟。")
        print("通知已重新開啟（剛剛發了一則測試通知）。")
    else:
        print("所有通知已關閉：Windows 通知和手機 ntfy 通知都不會再發。")
        print("備份、上傳、舊檔整理照常進行；三年刪除不會再先通知，但看檔 App 首頁仍會列出「即將刪除」。")
        print("想再打開：在設定頁面「規則」把通知打開。")


def our_processes():
    """這個資料夾裡的程式（看檔、閒置備份、備份、舊檔整理）"""
    import psutil
    me = os.getpid()
    out = []
    for p in psutil.process_iter(["pid", "name", "cmdline"]):
        try:
            cmd = " ".join(p.info["cmdline"] or [])
        except Exception:
            continue
        if p.info["pid"] != me and "python" in (p.info["name"] or "").lower() and HERE.lower() in cmd.lower() \
                and "maintenance.py" not in cmd:
            out.append(p)
    return out


def ask(prompt, word):
    try:
        return input(prompt).strip() == word
    except EOFError:
        return False


def uninstall(dry):
    cfg = config.load()
    staging = cfg.get("staging_dir", "")
    root = "/" + (cfg.get("terabox_root") or "/LINE備份").strip("/")
    print("=== 刪除 LINE 備份工具 ===\n")
    print("會做這些事：")
    print("  1. 停止正在跑的看檔 App、閒置自動備份")
    print("  2. 刪除開機（登入）自動啟動的捷徑和排程")
    print("  3. 刪除電腦上的暫存資料夾：" + staging)
    print("  4. （另外問你）刪除 TeraBox 雲端的 " + root + " 整個資料夾")
    print("  5. 刪除這個工具：" + HERE + "，和外面的「設定.bat」")
    print("     （裡面有設定、TeraBox 登入憑證、Gemini 金鑰、紀錄，都會一起刪掉）\n")
    procs = our_processes()
    links = [os.path.join(STARTUP, n) for n in SHORTCUTS if os.path.exists(os.path.join(STARTUP, n))]
    print(f"目前：{len(procs)} 個程式在跑、{len(links)} 個自動啟動捷徑、暫存資料夾{'存在' if os.path.isdir(staging) else '不存在'}")
    if dry:
        for p in procs:
            print("  會停止 PID", p.pid, " ".join(p.cmdline())[-80:])
        for x in links:
            print("  會刪除", x)
        print("\n（只列出，什麼都沒動）")
        return
    if not ask("\n確定要刪除？請輸入「刪除」兩個字後按 Enter（其他任何輸入都會取消）：", "刪除"):
        print("已取消，什麼都沒動。")
        return
    for p in procs:
        try:
            p.kill()
            print("已停止", p.pid)
        except Exception as ex:
            print("停止失敗", p.pid, ex)
    for x in links:
        os.remove(x)
        print("已刪除捷徑", x)
    for t in TASKS:
        subprocess.run(["schtasks", "/delete", "/f", "/tn", t], capture_output=True, creationflags=NOWIN)
    if staging and os.path.isdir(staging) and "LINE" in staging:
        shutil.rmtree(staging, ignore_errors=True)
        print("已刪除暫存資料夾")
    # 雲端（另外確認）
    if (cfg.get("terabox_cookie") or "").strip():
        print(f"\nTeraBox 雲端的 {root} 裡是你所有的備份。刪掉後只在 TeraBox 回收站放幾天，之後永久消失。")
        if ask(f"也要刪除雲端備份？要刪請輸入「刪除雲端」，要保留直接按 Enter：", "刪除雲端"):
            try:
                from terabox import TeraBox
                tb = TeraBox(cfg["terabox_cookie"])
                tb.login()
                tb.delete([root])
                print("已刪除雲端", root, "（在 TeraBox 回收站）")
            except Exception as ex:
                print("雲端刪除失敗（請到 TeraBox 網頁自己刪）：", ex)
        else:
            print("雲端備份保留。")
    print("\n還要你自己處理（程式沒辦法幫你刪）：")
    print("  - Gemini 金鑰：https://aistudio.google.com/apikey 刪掉金鑰")
    print("  - 手機：刪掉 ntfy App 的訂閱、Tailscale（如果不再用）、主畫面上的看檔捷徑、手機密碼裡的「LINE 備份」通行金鑰")
    print("  - TeraBox：在網頁登出一次，讓這個工具用過的登入憑證失效")
    # 刪掉整個資料夾：本程式還在用資料夾，交給一個稍後執行的指令
    bat = os.path.join(tempfile.gettempdir(), "remove_line_backup_tool.cmd")
    with open(bat, "w", encoding="utf-8") as f:
        f.write("@echo off\r\nchcp 65001 >nul\r\ntimeout /t 4 /nobreak >nul\r\n"
                f'cd /d "%TEMP%"\r\nrmdir /s /q "{HERE}"\r\n'
                + "".join(f'del /f /q "{os.path.join(TOOL_DIR, n)}" 2>nul\r\n' for n in OUTER_FILES)
                + f'rmdir /s /q "{os.path.join(TOOL_DIR, ".git")}" 2>nul\r\n'
                + f'rmdir "{TOOL_DIR}" 2>nul\r\n'                      # 外層只有空了才刪（不會動到你放在旁邊的其他檔案）
                f'if exist "{HERE}" (echo 有些檔案刪不掉，請關掉開著的視窗後自己刪除：{HERE}) else (echo 工具已刪除。)\r\n'
                "pause\r\n(goto) 2>nul & del \"%~f0\"\r\n")
    subprocess.Popen(["cmd", "/c", bat], cwd=tempfile.gettempdir(), creationflags=subprocess.CREATE_NEW_CONSOLE)
    print("\n幾秒後會刪除這個資料夾。")


def main():
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except Exception:
        pass
    cmd = sys.argv[1] if len(sys.argv) > 1 else ""
    if cmd == "disable":
        disable()
    elif cmd == "enable":
        enable()
    elif cmd == "notify-off":
        set_notifications(False)
    elif cmd == "notify-on":
        set_notifications(True)
    elif cmd == "startup":
        install_startup()
    elif cmd == "uninstall":
        uninstall("--dry-run" in sys.argv)
    else:
        print(__doc__)


if __name__ == "__main__":
    main()
