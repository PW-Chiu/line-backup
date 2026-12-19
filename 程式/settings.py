# -*- coding: utf-8 -*-
"""設定頁面：只有這台電腦自己打得開。

安全設計：
  - 只聽 127.0.0.1，而且每次用新的隨機連接埠；Tailscale／公開網址轉進來的那個埠（看檔 App）連不到這裡。
  - 每次開啟產生新的隨機通行碼，放在網址的 # 後面（不會送到伺服器記錄，也不會跟著連結外流），
    頁面用 X-Token 標頭帶回來；沒有通行碼什麼都讀不到、改不了。
  - Host 必須是 127.0.0.1 或 localhost，擋掉 DNS rebinding；有任何轉送標頭（X-Forwarded-For、Tailscale-…）一律拒絕。
  - 金鑰、TeraBox 登入凭證只進不出：頁面只看得到「有沒有設定」和金鑰最後 4 碼。
  - 30 分鐘沒動作自動關閉。
"""
import http.server
import json
import os
import re
import secrets
import socketserver
import subprocess
import sys
import tempfile
import threading
import time
import urllib.parse
import webbrowser

import config
import passkey

HERE = os.path.dirname(os.path.abspath(__file__))
DATA = os.path.join(HERE, "data")
PAGE = os.path.join(HERE, "settings.html")
TOKEN = secrets.token_urlsafe(32)
KINDS = ["照片", "影片", "檔案"]
IDLE_EXIT = 30 * 60
LOCK = threading.Lock()
LAST = [time.time()]
PORT = [0]
JOB = {"state": "", "msg": ""}


# ---------------------------------------------------------------- 設定檔（只改指定欄位，保留 %USERPROFILE% 這類寫法）
def raw_load():
    if not os.path.exists(config.CONFIG_PATH):
        config.load()
    with open(config.CONFIG_PATH, encoding="utf-8-sig") as f:
        return json.load(f)


def raw_update(values):
    with LOCK:
        raw = raw_load()
        raw.update(values)
        config.save(raw)


def chats_seen():
    try:
        with open(os.path.join(DATA, "chats_seen.json"), encoding="utf-8") as f:
            return [{"name": c["name"], "kind": c.get("kind") or ""} for c in json.load(f) if c.get("name")]
    except (OSError, ValueError):
        return []


def backup_today():
    """閒置備份今天的狀態（data/idle_runner.json）"""
    import datetime
    try:
        with open(os.path.join(DATA, "idle_runner.json"), encoding="utf-8") as f:
            st = json.load(f)
    except (OSError, ValueError):
        st = {}
    today = datetime.date.today().isoformat()
    return {"done": st.get("done") == today, "last_ok": st.get("last_ok", ""),
            "aborts": st.get("aborts", 0) if st.get("day") == today else 0,
            "last_abort": st.get("last_abort", "") if st.get("day") == today else ""}


def state():
    cfg = config.load()
    key = (cfg.get("gemini_api_key") or "").strip()
    chosen = list(cfg.get("chats") or [])
    kinds, exts = list(cfg.get("exclude_kinds") or []), list(cfg.get("exclude_exts") or [])
    try:
        seen_at = os.path.getmtime(os.path.join(DATA, "chats_seen.json"))
    except OSError:
        seen_at = 0
    return {
        "gemini": {"set": bool(key), "tail": key[-4:] if len(key) >= 12 else "", "model": cfg.get("gemini_model") or "",
                   "rename_photos": bool(cfg.get("rename_photos"))},
        "terabox": {"set": bool((cfg.get("terabox_cookie") or "").strip()), "root": cfg.get("terabox_root") or "/LINE備份"},
        "ntfy": {"topic": cfg.get("ntfy_topic") or "", "server": cfg.get("ntfy_server") or "https://ntfy.sh"},
        "rules": {k: cfg.get(k) for k in ("enabled", "notifications", "idle_minutes", "schedule_time", "compress_days",
                                          "delete_days", "delete_notice_days", "first_run_days")},
        "select": {"seen": chats_seen(), "seen_at": seen_at, "chosen": chosen, "exclude_kinds": kinds,
                   "exclude_exts": exts, "kinds": KINDS},
        "job": JOB,
        "today": backup_today(),
        "phones": [{"id": p["id"], "name": p.get("name") or "手機", "added": p.get("added", ""), "last": p.get("last", "")}
                   for p in passkey.phones()],
        "public_url": public_url(),
    }


def public_url():
    """看檔 App 的公開網址（Tailscale Funnel）；看檔 App 每次啟動會寫進 data/manager.json"""
    try:
        with open(os.path.join(DATA, "manager.json"), encoding="utf-8") as f:
            u = json.load(f).get("public_url") or ""
        if re.fullmatch(r"https://[a-z0-9.-]+\.ts\.net:\d+/", u):
            return u
    except (OSError, ValueError):
        pass
    return ""


def new_phone(_v):
    base = public_url()
    if not base:
        raise ValueError("還沒有手機用的網址：請照 README「用手機看備份」裝好 Tailscale、打開 Funnel，再重新開機（或重新登入 Windows）")
    import qr
    code = passkey.new_pair_code()
    url = base + "pair#c=" + code
    return {"svg": qr.svg(url, px=6), "url": url, "code": code[:5] + "-" + code[5:], "seconds": passkey.PAIR_SECONDS}


def remove_phone(v):
    if not passkey.remove_phone(str(v.get("id") or "")):
        raise ValueError("找不到這支手機")
    return {}


# ---------------------------------------------------------------- 檢查與儲存
def as_int(v, lo, hi, name):
    try:
        n = int(v)
    except (TypeError, ValueError):
        raise ValueError(f"{name}要填數字")
    if not lo <= n <= hi:
        raise ValueError(f"{name}要在 {lo} 到 {hi} 之間")
    return n


def save_rules(v):
    t = str(v.get("schedule_time") or "08:00").strip()
    if not re.fullmatch(r"([01]\d|2[0-3]):[0-5]\d", t):
        raise ValueError("每天最早幾點要像 08:00 這樣寫")
    out = {
        "enabled": bool(v.get("enabled")),
        "notifications": bool(v.get("notifications")),
        "idle_minutes": as_int(v.get("idle_minutes"), 1, 240, "閒置幾分鐘"),
        "schedule_time": t,
        "compress_days": as_int(v.get("compress_days"), 30, 3650, "幾天沒打開就壓縮"),
        "delete_days": as_int(v.get("delete_days"), 60, 7300, "幾天沒打開就刪除"),
        "delete_notice_days": as_int(v.get("delete_notice_days"), 1, 60, "刪除前幾天通知"),
        "first_run_days": as_int(v.get("first_run_days"), 1, 3650, "第一次備份往前幾天"),
    }
    if out["delete_days"] <= out["compress_days"]:
        raise ValueError("刪除的天數要比壓縮的天數多")
    raw_update(out)
    # 以前用 Windows 工作排程器「每天固定時間」跑；那個時間電腦沒開就會漏掉，現在改由閒置備份補做，舊排程拿掉
    subprocess.run(["schtasks", "/delete", "/f", "/tn", "LINE自動備份"], capture_output=True, creationflags=0x08000000)
    return {}


def save_select(v):
    seen = {c["name"] for c in chats_seen()}
    chosen = [str(n) for n in v.get("chosen") or [] if isinstance(n, str) and n.strip()]
    chosen = [n for n in chosen if n in seen or n in (config.load().get("chats") or [])][:500]
    kinds = [k for k in v.get("exclude_kinds") or [] if k in KINDS]
    exts = []
    for e in v.get("exclude_exts") or []:
        e = str(e).strip().lower().lstrip(".")
        if re.fullmatch(r"[a-z0-9]{1,10}", e) and e not in exts:
            exts.append(e)
    raw_update({"chats": chosen, "exclude_kinds": kinds, "exclude_exts": exts, "selection_local": True})
    return {"chosen": len(chosen)}


def save_ntfy(v):
    topic = str(v.get("topic") or "").strip()
    if topic and not re.fullmatch(r"[A-Za-z0-9_-]{8,64}", topic):
        raise ValueError("頻道名稱只能用英文、數字、- 和 _，至少 8 個字（越長越不會被別人猜到）")
    raw_update({"ntfy_topic": topic})
    return {}


def test_ntfy(_v):
    import notifier
    cfg = config.load()
    if not (cfg.get("ntfy_topic") or "").strip():
        raise ValueError("還沒設定頻道")
    if not notifier.ntfy(cfg, "LINE 備份：測試通知", "看到這則就代表手機通知設定好了"):
        raise ValueError("送不出去，請確認網路")
    return {}


def set_gemini(v):
    if v.get("remove"):
        raw_update({"gemini_api_key": ""})
        return {}
    key = str(v.get("key") or "").strip()
    if not re.fullmatch(r"[A-Za-z0-9_-]{20,100}", key):
        raise ValueError("金鑰格式不對，請從 Google AI Studio 重新複製完整的金鑰")
    from PIL import Image, ImageDraw
    import namer
    fd, tmp = tempfile.mkstemp(suffix=".jpg")
    os.close(fd)
    try:
        im = Image.new("RGB", (640, 400), (250, 230, 120))
        d = ImageDraw.Draw(im)
        d.ellipse((220, 100, 420, 300), fill=(230, 80, 60))
        d.rectangle((300, 40, 340, 110), fill=(60, 140, 60))
        im.save(tmp, quality=90)
        last = None
        for m in namer.candidate_models(key)[:4]:
            try:
                name = namer.clean(namer.describe(tmp, key, m, timeout=60))
                raw_update({"gemini_api_key": key, "gemini_model": m, "rename_photos": True})
                return {"model": m, "sample": name}
            except Exception as ex:
                last = ex
        raise ValueError(f"金鑰試不成功，沒有存：{short(last)}")
    except ValueError:
        raise
    except Exception as ex:
        raise ValueError(f"金鑰試不成功，沒有存：{short(ex)}")
    finally:
        os.remove(tmp)


def set_rename(v):
    raw_update({"rename_photos": bool(v.get("on"))})
    return {}


def set_terabox(v):
    cookie = str(v.get("cookie") or "").strip()
    if v.get("remove"):
        raw_update({"terabox_cookie": ""})
        return {}
    if "=" not in cookie and re.fullmatch(r"[A-Za-z0-9_\-.%]{20,}", cookie):
        cookie = "ndus=" + cookie                # 只貼了 ndus 那一格的值
    if "ndus=" not in cookie or len(cookie) > 8000:
        raise ValueError("貼上的內容不對，請照上面的步驟複製 ndus 那一格的值")
    import terabox
    try:
        tb = terabox.TeraBox(cookie, log=lambda *a: None)
        used, total = tb.login()
    except Exception as ex:
        raise ValueError(f"登入 TeraBox 失敗，沒有存：{short(ex)}")
    raw_update({"terabox_cookie": cookie})
    return {"used": used, "total": total}


def read_chats(_v):
    """叫 LINE 電腦版讀左邊的聊天列表（只捲動，不點開聊天室），讀完 chats_seen.json 會更新"""
    if JOB.get("state") == "running":
        return {}
    JOB.update(state="running", msg="正在讀 LINE 的聊天列表，大約 1 分鐘，請不要動滑鼠…")

    def run():
        exe = sys.executable.replace("pythonw.exe", "python.exe")
        try:
            r = subprocess.run([exe, os.path.join(HERE, "backup.py"), "--list-chats"], cwd=HERE,
                               capture_output=True, timeout=900, creationflags=0x08000000)
            JOB.update(state="done" if r.returncode == 0 else "error",
                       msg="讀好了" if r.returncode == 0 else "沒讀成功（LINE 有登入嗎？）")
        except Exception as ex:
            JOB.update(state="error", msg=f"沒讀成功：{short(ex)}")
    threading.Thread(target=run, daemon=True).start()
    return {}


def python_exe(windowless=False):
    d = os.path.dirname(sys.executable)
    want = "pythonw.exe" if windowless else "python.exe"
    return os.path.join(d, want) if os.path.exists(os.path.join(d, want)) else sys.executable


def backup_now(_v):
    """馬上備份一次（跟閒置備份一樣：動滑鼠或按 F12 就停）"""
    if JOB.get("state") == "running":
        return {}
    JOB.update(state="running", msg="正在備份，電腦會自己操作 LINE；動一下滑鼠或按 F12 就會停…")

    def run():
        try:
            r = subprocess.run([python_exe(), os.path.join(HERE, "backup.py"), "--quiet-abort"], cwd=HERE,
                               capture_output=True, timeout=6 * 3600, creationflags=0x08000000)
            if r.returncode == 0:
                JOB.update(state="done", msg="備份完成")
            elif r.returncode == 2:
                JOB.update(state="error", msg="備份中止了（動到滑鼠、螢幕鎖定或 LINE 沒開），之後閒置時會接著做")
            else:
                JOB.update(state="error", msg="備份出錯，詳情看「程式\\logs」裡今天的紀錄")
        except Exception as ex:
            JOB.update(state="error", msg=f"備份出錯：{short(ex)}")
    threading.Thread(target=run, daemon=True).start()
    return {}


def viewer_running():
    import maintenance
    return any("manager.py" in " ".join(p.cmdline()) for p in maintenance.our_processes())


def open_viewer(_v):
    """在這台電腦上看 TeraBox 裡的備份：看檔 App 沒在跑就先開，回傳帶通行碼的本機網址"""
    if not viewer_running():
        subprocess.Popen([python_exe(True), os.path.join(HERE, "manager.py"), "--remote", "--no-browser"],
                         cwd=HERE, creationflags=0x08000000)
        time.sleep(1)
    import urllib.request
    for _ in range(40):
        try:
            with open(os.path.join(DATA, "manager.json"), encoding="utf-8") as f:
                m = json.load(f)
            url = f"http://127.0.0.1:{m['port']}/?t={m['token']}"
            urllib.request.urlopen(url, timeout=2).close()
            return {"url": url}
        except Exception:
            time.sleep(0.5)
    raise ValueError("看檔 App 打不開，請確認 TeraBox 已經設定好")


def set_enabled(v):
    import maintenance
    if v.get("on"):
        maintenance.enable()
    else:
        maintenance.disable()
    return {"enabled": bool(v.get("on"))}


def uninstall(_v):
    """刪除要一步一步確認（雲端要不要一起刪），所以開一個黑色視窗來問"""
    subprocess.Popen([python_exe(), os.path.join(HERE, "maintenance.py"), "uninstall"], cwd=HERE,
                     creationflags=subprocess.CREATE_NEW_CONSOLE)
    return {}


def short(ex):
    s = str(ex)
    s = re.sub(r"(key=|ndus=)[^&\s]+", r"\1…", s)       # 錯誤訊息裡萬一帶到金鑰，不顯示
    return s[:200]


POSTS = {
    "/api/rules": save_rules, "/api/select": save_select, "/api/ntfy": save_ntfy,
    "/api/ntfy/test": test_ntfy, "/api/gemini": set_gemini, "/api/rename": set_rename,
    "/api/terabox": set_terabox, "/api/read-chats": read_chats,
    "/api/phone/new": new_phone, "/api/phone/remove": remove_phone,
    "/api/backup-now": backup_now, "/api/open-viewer": open_viewer, "/api/enabled": set_enabled,
    "/api/uninstall": uninstall,
}


# ---------------------------------------------------------------- 伺服器
class Handler(http.server.BaseHTTPRequestHandler):
    server_version = "LineBackupSettings"

    def log_message(self, fmt, *args):
        pass

    def _local(self):
        if self.client_address[0] != "127.0.0.1":
            return False
        if self.headers.get("Host", "") not in (f"127.0.0.1:{PORT[0]}", f"localhost:{PORT[0]}"):
            return False
        for h in self.headers.keys():
            hl = h.lower()
            if hl in ("x-forwarded-for", "x-forwarded-host", "forwarded", "x-real-ip") or hl.startswith("tailscale-"):
                return False
        origin = self.headers.get("Origin")
        return not origin or origin in (f"http://127.0.0.1:{PORT[0]}", f"http://localhost:{PORT[0]}")

    def _token(self):
        return secrets.compare_digest(self.headers.get("X-Token") or "", TOKEN)

    def _send(self, code, body, ctype="application/json; charset=utf-8"):
        if not isinstance(body, (bytes, str)):
            body = json.dumps(body, ensure_ascii=False)
        if isinstance(body, str):
            body = body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Content-Security-Policy", "default-src 'none'; style-src 'unsafe-inline'; script-src 'unsafe-inline'; "
                                                    "connect-src 'self'; img-src 'self' data:; frame-ancestors 'none'; "
                                                    "form-action 'none'; base-uri 'none'")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        LAST[0] = time.time()
        if not self._local():
            return self._send(403, "只能在這台電腦上打開", "text/plain; charset=utf-8")
        path = urllib.parse.urlsplit(self.path).path
        if path == "/":
            with open(PAGE, encoding="utf-8") as f:
                return self._send(200, f.read(), "text/html; charset=utf-8")
        if not self._token():
            return self._send(403, {"ok": False, "error": "通行碼錯誤，請重新打開設定.bat"})
        if path == "/api/state":
            return self._send(200, {"ok": True, "data": state()})
        self._send(404, {"ok": False, "error": "not found"})

    def do_POST(self):
        LAST[0] = time.time()
        if not self._local() or not self._token():
            return self._send(403, {"ok": False, "error": "只能在這台電腦上用，請重新打開設定.bat"})
        if not (self.headers.get("Content-Type") or "").startswith("application/json"):
            return self._send(415, {"ok": False, "error": "格式錯誤"})
        fn = POSTS.get(urllib.parse.urlsplit(self.path).path)
        if not fn:
            return self._send(404, {"ok": False, "error": "not found"})
        n = int(self.headers.get("Content-Length") or 0)
        if n > 64 * 1024:
            return self._send(413, {"ok": False, "error": "內容太大"})
        try:
            body = json.loads(self.rfile.read(n) or b"{}")
            if not isinstance(body, dict):
                raise ValueError("格式錯誤")
            return self._send(200, {"ok": True, "data": fn(body)})
        except ValueError as ex:
            return self._send(200, {"ok": False, "error": str(ex)})
        except Exception as ex:
            return self._send(200, {"ok": False, "error": "出錯了：" + short(ex)})


class Server(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True
    allow_reuse_address = False


def main():
    srv = Server(("127.0.0.1", 0), Handler)
    PORT[0] = srv.server_address[1]
    url = f"http://127.0.0.1:{PORT[0]}/#k={TOKEN}"
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    print("設定頁面已打開（只有這台電腦能用）。設定完關掉瀏覽器分頁就好，30 分鐘沒動作會自己結束。")
    if "--no-browser" not in sys.argv:
        webbrowser.open(url)
    else:
        print(url)
    while time.time() - LAST[0] < IDLE_EXIT:
        time.sleep(5)
    srv.shutdown()


if __name__ == "__main__":
    main()
