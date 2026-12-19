# -*- coding: utf-8 -*-
"""
TeraBox 檔案管理＋看檔（沒有廣告）

    python manager.py                  只在這台電腦用，啟動並打開瀏覽器
    python manager.py --remote         也讓 Tailscale 裡你自己的手機/平板連進來（固定網址，可加書籤）

看原檔時，檔案從 TeraBox 一邊讀一邊轉給瀏覽器，只經過記憶體，不會存到電腦的硬碟。
用這裡看過的檔案會記在 data/views.json（給「超過 365 天沒看」的規則用）。
"""
import base64
import datetime
import hashlib
import hmac
import http.cookies
import json
import mimetypes
import os
import subprocess
import re
import secrets
import socket
import sys
import threading
import time
import urllib.parse
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import archive
import config
import docview
import previews
import passkey
from terabox import TeraBox, TeraBoxError, NotLoggedIn

HERE = os.path.dirname(os.path.abspath(__file__))
PAGE = os.path.join(HERE, "manager.html")
DATA = os.path.join(HERE, "data")
SETTINGS = os.path.join(DATA, "manager.json")      # 固定的通行碼和連接埠（手機書籤用）
VIEWS = os.path.join(DATA, "views.json")
TAILSCALE = r"C:\Program Files\Tailscale\tailscale.exe"
TOKEN = secrets.token_urlsafe(24)
ALLOWED_HOSTS = {"127.0.0.1", "localhost"}
PUBLIC_HOST = None          # Tailscale Funnel 的網址（例如 desktop-xxx.tailxxxx.ts.net）：要配對過的手機解鎖，只能看、下載、刪除
PUBLIC_PORT = 8443
THEMES = os.path.join(HERE, "themes")


def load_theme(want=""):
    """外觀風格檔 themes/<名字>.css；網址 ?theme= 可以暫時換（給預覽用），不然用 config 的 viewer_theme"""
    names = {f[:-4] for f in os.listdir(THEMES) if f.endswith(".css")} if os.path.isdir(THEMES) else set()
    name = want if want in names else (config.load().get("viewer_theme") or "shelf")
    if name not in names:
        return "", "#06c755"
    with open(os.path.join(THEMES, name + ".css"), encoding="utf-8") as f:
        css = f.read()
    m = re.search(r"theme-color:\s*(#[0-9a-fA-F]{6})", css)
    return css, (m.group(1) if m else "#ffffff")


ICONS = {"/icon-192.png": "icon-192.png", "/icon-512.png": "icon-512.png", "/apple-touch-icon.png": "apple-touch-icon.png"}
MANIFEST = {
    "name": "LINE 備份檔案", "short_name": "LINE備份", "lang": "zh-Hant-TW",
    "start_url": "/", "scope": "/", "display": "standalone",
    "background_color": "#fdfdfb", "theme_color": "#fdfdfb",
    "icons": [{"src": "/icon-192.png", "sizes": "192x192", "type": "image/png"},
              {"src": "/icon-512.png", "sizes": "512x512", "type": "image/png"},
              {"src": "/icon-512.png", "sizes": "512x512", "type": "image/png", "purpose": "maskable"}],
}
SESSION_DAYS = 30
PHONE_IDLE = 15 * 60        # 手機解鎖後多久沒動作就要重新 Face ID
PHONE_MAX = 12 * 3600       # 解鎖最長有效時間
PHONE_SESS = {}             # 解鎖碼 -> {"pid", "idle", "end"}（只放記憶體，看檔 App 重開就全部作廢）
CHALLENGES = {}             # 票 -> {"kind", "ch", "exp"}
UNLOCK_TRIES = []           # 防亂試
PAIR_TRIES = []           # 配對碼猜錯的時間（10 分鐘內最多 10 次）
SLOCK = threading.Lock()


def b64url(b):
    return base64.urlsafe_b64encode(b).decode("ascii")
EXTRA_TYPES = {".heic": "image/heic", ".m4a": "audio/mp4", ".mov": "video/quicktime", ".webp": "image/webp"}
THUMB_HOSTS = re.compile(r"^([a-z0-9-]+\.)*(terabox\.com|1024terabox\.com|teraboxcdn\.com|terabox\.app|freeterabox\.com|"
                         r"teraboxapp\.com|4funbox\.com|mirrobox\.com|nephobox\.com|momerybox\.com|tibibox\.com)$")
DATE_RE = re.compile(r"^(\d{4}-\d{2}-\d{2})_(\d{2})(\d{2})_(.*)$")
KIND = {1: "影片", 2: "音樂", 3: "照片", 4: "文件"}


class Cloud:
    def __init__(self):
        self.cfg = config.load()
        self.root = "/" + (self.cfg.get("terabox_root") or "/LINE備份").strip("/")
        self.tb = None
        self.lock = threading.Lock()
        self.cache = {}            # dir -> (time, items)
        self.dlinks = {}           # path -> (time, url)
        self.vlock = threading.Lock()
        try:
            with open(VIEWS, encoding="utf-8") as f:
                self.views = json.load(f)
        except (OSError, ValueError):
            self.views = {}

    def viewed(self, path):
        archive.keep(path)          # 打開過就從「即將刪除」拿掉
        with self.vlock:
            self.views[path] = datetime.datetime.now().isoformat(timespec="seconds")
            os.makedirs(DATA, exist_ok=True)
            tmp = VIEWS + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(self.views, f, ensure_ascii=False, indent=1)
            os.replace(tmp, VIEWS)

    def forget_views(self, paths):
        with self.vlock:
            for p in paths:
                self.views.pop(p, None)
            tmp = VIEWS + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(self.views, f, ensure_ascii=False, indent=1)
            os.replace(tmp, VIEWS)

    def moved(self, old, new):
        with self.vlock:
            if old in self.views:
                self.views[new] = self.views.pop(old)

    def recent(self, n=60):
        items = sorted(self.views.items(), key=lambda kv: kv[1], reverse=True)
        return [{"path": p, "at": t} for p, t in items if p.startswith(self.root + "/")][:n]

    def dlink(self, path):
        hit = self.dlinks.get(path)
        if hit and time.time() - hit[0] < 600:
            return hit[1]
        r = self.call(lambda tb: tb._get("/api/filemetas", {"target": json.dumps([path], ensure_ascii=False),
                                                           "dlink": "1"}, "讀檔案"))
        info = (r.get("info") or [{}])[0]
        url = info.get("dlink")
        if not url:
            raise TeraBoxError("TeraBox 沒有給這個檔案的讀取網址")
        self.dlinks[path] = (time.time(), url)
        return url

    def client(self):
        with self.lock:
            if self.tb is None:
                if not (self.cfg.get("terabox_cookie") or "").strip():
                    raise NotLoggedIn("還沒設定 TeraBox（請先點兩下 設定.bat）")
                tb = TeraBox(self.cfg["terabox_cookie"])
                tb.login()
                self.tb = tb
            return self.tb

    def call(self, fn):
        try:
            return fn(self.client())
        except NotLoggedIn:
            self.tb = None
            raise

    @staticmethod
    def item(it):
        name = it.get("server_filename", "")
        m = DATE_RE.match(name)
        thumbs = it.get("thumbs") or {}
        return {
            "name": name,
            "show": m.group(4) if m else name,
            "date": m.group(1) if m else "",
            "time": f"{m.group(2)}:{m.group(3)}" if m else "",
            "path": it.get("path", ""),
            "dir": bool(int(it.get("isdir", 0) or 0)),
            "size": int(it.get("size", 0) or 0),
            "mtime": int(it.get("server_mtime", 0) or 0),
            "kind": KIND.get(int(it.get("category", 6) or 6), "其他"),
            "thumb": thumbs.get("url3") or thumbs.get("url2") or "",
            "viewed": CLOUD.views.get(it.get("path", ""), "") if CLOUD else "",
        }

    def list(self, d, fresh=False):
        hit = self.cache.get(d)
        if hit and not fresh and time.time() - hit[0] < 120:
            return hit[1]
        items = [self.item(x) for x in self.call(lambda tb: tb.list_all(d))]
        dirs = sorted([x for x in items if x["dir"]], key=lambda x: x["name"])
        files = sorted([x for x in items if not x["dir"]], key=lambda x: x["name"], reverse=True)   # 新的在前
        out = dirs + files
        self.cache[d] = (time.time(), out)
        return out

    def cover(self, chat_dir):
        """聊天室最新一張有縮圖的照片（當頭像用）"""
        for m in [x for x in self.list(chat_dir) if x["dir"]][::-1]:
            for x in self.list(m["path"]):
                if not x["dir"] and x["thumb"] and x["kind"] == "照片":
                    return x["thumb"]
        return ""

    def search(self, q):
        res = [self.item(x) for x in self.call(lambda tb: tb.search(q, self.root))]
        res = [x for x in res if x["path"].startswith(self.root + "/")]
        res.sort(key=lambda x: x["name"], reverse=True)
        return res

    def check_path(self, p):
        p = "/" + str(p).strip("/")
        parts = p.split("/")[1:]
        if (not p.startswith(self.root + "/") or "\\" in p or any(ord(ch) < 32 for ch in p)
                or any(x in ("", ".", "..") for x in parts) or len(p) > 1024):
            raise TeraBoxError("只能管理 " + self.root + " 裡面的檔案")
        return p

    def forget(self, *paths):
        for p in paths:
            self.cache.pop(p.rsplit("/", 1)[0], None)
            self.cache.pop(p, None)


CLOUD = None
DOCS = None          # docview.DocViewer
JOBS = {}            # 封存檔路徑 -> {"state": "running"|"done"|"error", "msg": ""}


def restore_job(path):
    JOBS[path] = {"state": "running", "msg": "還原中…"}
    try:
        n = archive.Work(tb=CLOUD.client()).restore(path)
        CLOUD.forget(path)
        CLOUD.cache.pop(path.rsplit("/", 1)[0], None)
        with CLOUD.vlock:
            CLOUD.views.update(archive.read_json(VIEWS, {}))
        JOBS[path] = {"state": "done", "msg": f"已還原 {n} 個檔案"}
    except Exception as ex:
        JOBS[path] = {"state": "error", "msg": f"還原失敗（封存檔沒動）：{ex}"}


class Handler(BaseHTTPRequestHandler):
    server_version = "LineBackupManager"

    def log_message(self, fmt, *args):
        pass

    def _host(self):
        return (self.headers.get("Host") or "").split(":")[0].lower().rstrip(".")

    def _proxied(self):
        """經過 Tailscale serve／Funnel 轉送進來的（會帶這些標頭）"""
        return any(h.lower() in ("x-forwarded-for", "forwarded", "x-forwarded-host") or h.lower().startswith("tailscale-")
                   for h in self.headers.keys())

    def _host_ok(self):
        if self._proxied() and not self._public():
            return False             # 轉送進來卻假裝是 127.0.0.1／區網：一律拒絕，只准走要手機解鎖的公開模式
        return self._host() in ALLOWED_HOSTS or (PUBLIC_HOST and self._host() == PUBLIC_HOST)

    def _public(self):
        return bool(PUBLIC_HOST) and self._host() == PUBLIC_HOST

    def _cookie(self, name):
        c = http.cookies.SimpleCookie()
        try:
            c.load(self.headers.get("Cookie") or "")
        except http.cookies.CookieError:
            return ""
        return c[name].value if name in c else ""

    def _redirect(self, where, cookies=()):
        self.send_response(302)
        self.send_header("Location", where)
        for c in cookies:
            self.send_header("Set-Cookie", c)
        self.send_header("Content-Length", "0")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()

    def _page(self, code, text):
        html = ("<!DOCTYPE html><meta charset='utf-8'><meta name='viewport' content='width=device-width,initial-scale=1'>"
                "<body style='font:16px/1.6 system-ui,sans-serif;padding:40px 24px;max-width:520px;margin:auto'>" + text)
        return self._send(code, html, "text/html; charset=utf-8")

    def _send(self, code, body, ctype="application/json; charset=utf-8", extra=None):
        if isinstance(body, (dict, list)):
            body = json.dumps(body, ensure_ascii=False).encode("utf-8")
        elif isinstance(body, str):
            body = body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("X-Frame-Options", "SAMEORIGIN")
        for k, v in (extra or {}).items():
            if k == "Referrer-Policy":
                continue
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def _auth(self, q):
        if self._public():
            return self._phone_session(self.headers.get("X-Token") or (q.get("t") or [""])[0]) is not None
        t = self.headers.get("X-Token") or (q.get("t") or [""])[0]
        return secrets.compare_digest(t, TOKEN)

    def _phone_session(self, tok):
        """手機的解鎖碼：存在、沒過期、那支手機還在配對清單裡"""
        if not tok:
            return None
        now = time.time()
        with SLOCK:
            for k in [k for k, v in PHONE_SESS.items() if v["idle"] < now or v["end"] < now]:
                PHONE_SESS.pop(k)
            ses = PHONE_SESS.get(tok)
            if not ses:
                return None
            if not any(p["id"] == ses["pid"] for p in passkey.phones()):
                PHONE_SESS.pop(tok, None)            # 電腦上取消配對了：馬上失效
                return None
            ses["idle"] = now + PHONE_IDLE
        return ses

    def _origin(self):
        return f"https://{PUBLIC_HOST}:{PUBLIC_PORT}"

    def _ticket(self, kind, ch):
        now = time.time()
        with SLOCK:
            for k in [k for k, v in CHALLENGES.items() if v["exp"] < now]:
                CHALLENGES.pop(k)
            if len(CHALLENGES) > 200:
                raise ValueError("太多人在試，請稍後再試")
            t = secrets.token_urlsafe(24)
            CHALLENGES[t] = {"kind": kind, "ch": ch, "exp": now + 180}
        return t

    def _take_ticket(self, t, kind):
        with SLOCK:
            v = CHALLENGES.pop(str(t or ""), None)
        if not v or v["kind"] != kind or v["exp"] < time.time():
            raise ValueError("逾時了，請再試一次")
        return v["ch"]

    def _phone_api(self, path, body):
        """手機配對和 Face ID 解鎖（還沒解鎖也能叫，但什麼資料都拿不到）"""
        rp = PUBLIC_HOST
        if path == "/api/pair/start":
            now = time.time()
            with SLOCK:
                PAIR_TRIES[:] = [t for t in PAIR_TRIES if now - t < 600]
                if len(PAIR_TRIES) >= 10:          # 配對碼可以手打，猜錯太多次就先擋 10 分鐘
                    raise ValueError("配對碼錯太多次了，請 10 分鐘後再試")
            if not passkey.use_pair_code(body.get("code")):
                with SLOCK:
                    PAIR_TRIES.append(now)
                raise ValueError("配對碼不對或過期了，請在電腦的設定頁面重新按「加一支手機」")
            ch = secrets.token_bytes(32)
            return {"ticket": self._ticket("reg", ch), "challenge": passkey.b64u(ch), "rp": rp,
                    "user": passkey.b64u(secrets.token_bytes(16))}
        if path == "/api/pair/finish":
            ch = self._take_ticket(body.get("ticket"), "reg")
            ph = passkey.finish_register(rp, self._origin(), ch, body.get("client"), body.get("att"), body.get("name"),
                                        body.get("dev"))
            return {"name": ph["name"]}
        if path == "/api/unlock/start":
            now = time.time()
            with SLOCK:
                UNLOCK_TRIES[:] = [t for t in UNLOCK_TRIES if now - t < 600]
                if len(UNLOCK_TRIES) >= 60:
                    raise ValueError("試太多次了，請 10 分鐘後再試")
                UNLOCK_TRIES.append(now)
            ch = secrets.token_bytes(32)
            return {"ticket": self._ticket("get", ch), "challenge": passkey.b64u(ch), "rp": rp}
        if path == "/api/unlock/finish":
            ch = self._take_ticket(body.get("ticket"), "get")
            ph = passkey.verify_assertion(rp, self._origin(), ch, body.get("cred"), body.get("client"),
                                          body.get("ad"), body.get("sig"), body.get("dev"))
            passkey.touch(ph["id"])
            tok = secrets.token_urlsafe(32)
            now = time.time()
            with SLOCK:
                PHONE_SESS[tok] = {"pid": ph["id"], "idle": now + PHONE_IDLE, "end": now + PHONE_MAX}
            return {"token": tok}
        if path == "/api/lock":
            with SLOCK:
                PHONE_SESS.pop(str(body.get("token") or ""), None)
            return {}
        raise ValueError("not found")

    def _api(self, fn):
        try:
            self._send(200, {"ok": True, "data": fn()})
        except NotLoggedIn as ex:
            self._send(200, {"ok": False, "login": True, "error": str(ex)})
        except Exception as ex:
            self._send(200, {"ok": False, "error": str(ex)})

    def do_GET(self):
        if not self._host_ok():
            return self._send(403, "forbidden", "text/plain")
        u = urllib.parse.urlsplit(self.path)
        q = urllib.parse.parse_qs(u.query)
        if u.path == "/manifest.webmanifest":          # 加入主畫面用（沒有個人資料，不用登入）
            return self._send(200, json.dumps(MANIFEST, ensure_ascii=False), "application/manifest+json; charset=utf-8")
        if u.path in ICONS:
            with open(os.path.join(HERE, "app_icons", ICONS[u.path]), "rb") as f:
                return self._send(200, f.read(), "image/png", {"Cache-Control": "public, max-age=86400"})
        if self._public() and u.path in ("/", "/pair"):
            # 手機：頁面本身沒有任何資料，要先用 Face ID 解鎖才拿得到東西
            with open(PAGE, encoding="utf-8") as f:
                theme_css, theme_color = load_theme("")
                html = (f.read().replace("__TOKEN__", "").replace("__THEME__", theme_css)
                        .replace("__THEMECOLOR__", theme_color).replace("__ROOT__", json.dumps(CLOUD.root))
                        .replace("__MODE__", "phone"))
            return self._send(200, html, "text/html; charset=utf-8",
                              {"Content-Security-Policy": "default-src 'self'; img-src 'self' data:; media-src 'self'; "
                                                          "frame-src 'self'; style-src 'self' 'unsafe-inline'; "
                                                          "script-src 'self' 'unsafe-inline'; frame-ancestors 'none'",
                               "X-Frame-Options": "DENY"})
        if u.path == "/":
            if not self._auth(q):
                if self._public():
                    return self._redirect("/login")
                return self._send(403, "請從「設定.bat」→「在電腦上看備份」打開", "text/plain; charset=utf-8")
            with open(PAGE, encoding="utf-8") as f:
                theme_css, theme_color = load_theme((q.get("theme") or [""])[0])
                html = (f.read().replace("__TOKEN__", "" if self._public() else TOKEN)
                        .replace("__THEME__", theme_css).replace("__THEMECOLOR__", theme_color)
                        .replace("__ROOT__", json.dumps(CLOUD.root))
                        .replace("__MODE__", "view" if self._public() else "full"))
            return self._send(200, html, "text/html; charset=utf-8",
                              {"Content-Security-Policy": "default-src 'self'; img-src 'self' data:; media-src 'self'; "
                                                          "frame-src 'self'; style-src 'self' 'unsafe-inline'; "
                                                          "script-src 'self' 'unsafe-inline'",
                               "Referrer-Policy": "no-referrer"})
        if not self._auth(q):
            return self._send(403, {"ok": False, "locked": self._public(), "error": "請重新解鎖" if self._public() else "通行碼錯誤"})
        if u.path == "/api/info":
            def info():
                tb = CLOUD.client()
                used, total = tb.login()
                return {"root": CLOUD.root, "used": used, "total": total,
                        "web": tb.base + "/main?category=all&path="}
            return self._api(info)
        if u.path == "/api/list":
            d = (q.get("dir") or [CLOUD.root])[0]
            fresh = (q.get("fresh") or ["0"])[0] == "1"
            return self._api(lambda: CLOUD.list(CLOUD.root if d == CLOUD.root else CLOUD.check_path(d), fresh))
        if u.path == "/api/pending":
            return self._api(archive.pending_list)
        if u.path == "/api/archive":
            def ainfo():
                p = CLOUD.check_path((q.get("path") or [""])[0])
                return {"info": archive.read_json(archive.ARCHIVES, {}).get(p), "job": JOBS.get(p)}
            return self._api(ainfo)
        if u.path == "/api/recent":
            return self._api(lambda: CLOUD.recent())
        if u.path == "/api/file":
            try:
                path = CLOUD.check_path((q.get("path") or [""])[0])
            except TeraBoxError as ex:
                return self._send(403, str(ex), "text/plain; charset=utf-8")
            return self._file(path, (q.get("dl") or ["0"])[0] == "1")
        if u.path in ("/api/doc", "/api/page"):
            try:
                path = CLOUD.check_path((q.get("path") or [""])[0])
            except TeraBoxError as ex:
                return self._send(403, str(ex), "text/plain; charset=utf-8")
            if not docview.kind_of(path):
                return self._send(400, {"ok": False, "error": "這種檔案不能轉成頁面"})
            tb = CLOUD.client()

            def fetch_bytes(p):
                with tb.s.get(CLOUD.dlink(p), timeout=(15, 120)) as r:
                    r.raise_for_status()
                    return r.content

            def get_pdf():
                return DOCS.pdf(path, fetch_bytes, lambda p, local: tb.download(p, local, None))
            ready = previews.info(path)

            def doc_pages():
                if ready:
                    return {"pages": ready["pages"]}
                data = get_pdf()
                threading.Thread(target=lambda: previews.save_pdf(path, data), daemon=True).start()  # 下次就快了
                return {"pages": DOCS.pages(data)}
            if u.path == "/api/doc" and (q.get("ready") or [""])[0] == "1":
                return self._api(lambda: {"ready": bool(ready)})          # 只問有沒有做好的預覽，不轉檔
            if u.path == "/api/doc":
                return self._api(doc_pages)
            try:
                n = int((q.get("n") or ["0"])[0])
                w = max(400, min(2000, int((q.get("w") or ["1200"])[0])))
                img = previews.page(path, n) if ready else None
                if img is None:
                    img = DOCS.page_jpeg(get_pdf(), n, w)
            except Exception as ex:
                return self._send(500, "轉頁面失敗：%s" % ex, "text/plain; charset=utf-8")
            return self._send(200, img, "image/jpeg")
        if u.path == "/api/search":
            return self._api(lambda: CLOUD.search((q.get("q") or [""])[0].strip()))
        if u.path == "/api/avatar":
            # 聊天室頭像：備份時從 LINE 截下來的；還沒有就用這個聊天室最新一張照片
            chat = os.path.basename((q.get("chat") or [""])[0])
            av = os.path.join(HERE, "data", "avatars", hashlib.sha1(chat.encode("utf-8")).hexdigest()[:16] + ".png")
            if chat and os.path.isfile(av):
                with open(av, "rb") as f:
                    return self._send(200, f.read(), "image/png", {"Cache-Control": "no-store"})
            try:
                cover = chat and CLOUD.cover(CLOUD.root + "/" + chat)
            except Exception:
                cover = ""
            if not cover:
                return self._send(404, "no avatar", "text/plain")
            t = (q.get("t") or [""])[0]
            return self._redirect("/api/thumb?t=" + urllib.parse.quote(t) + "&u=" + urllib.parse.quote(cover, safe=""))
        if u.path == "/api/thumb":
            url = (q.get("u") or [""])[0]
            host = urllib.parse.urlsplit(url).hostname or ""
            if not url.startswith("https://") or not THUMB_HOSTS.match(host):
                return self._send(400, "bad thumb", "text/plain")
            try:
                r = CLOUD.client().s.get(url, timeout=20)
                ct = r.headers.get("Content-Type", "")
                if r.status_code != 200 or not ct.startswith("image/"):
                    return self._send(404, "no thumb", "text/plain")
                return self._send(200, r.content, ct, {"Cache-Control": "no-store"})
            except Exception:
                return self._send(502, "thumb error", "text/plain")
        self._send(404, {"ok": False, "error": "not found"})

    def _file(self, path, download=False):
        """把 TeraBox 的原檔一段一段轉給瀏覽器（支援影片拖拉），不寫進硬碟"""
        hdr = {}
        if self.headers.get("Range"):
            hdr["Range"] = self.headers["Range"]
        try:
            r = None
            for attempt in range(2):
                url = CLOUD.dlink(path)
                r = CLOUD.client().s.get(url, headers=hdr, stream=True, timeout=30, allow_redirects=True)
                if r.status_code in (200, 206):
                    break
                r.close()
                CLOUD.dlinks.pop(path, None)       # 網址過期就重拿一次
            if r.status_code not in (200, 206):
                return self._send(502, "TeraBox 讀檔失敗（%s）" % r.status_code, "text/plain; charset=utf-8")
        except Exception as ex:
            return self._send(502, "TeraBox 讀檔失敗：%s" % ex, "text/plain; charset=utf-8")
        name = path.rsplit("/", 1)[-1]
        ext = os.path.splitext(name)[1].lower()
        ctype = EXTRA_TYPES.get(ext) or mimetypes.guess_type(name)[0] or r.headers.get("Content-Type") or "application/octet-stream"
        self.send_response(r.status_code)
        self.send_header("Content-Type", ctype)
        for k in ("Content-Length", "Content-Range"):
            if r.headers.get(k):
                self.send_header(k, r.headers[k])
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Disposition", ("attachment" if download else "inline")
                         + "; filename*=UTF-8''" + urllib.parse.quote(name))
        self.send_header("Cache-Control", "no-store")         # 不讓瀏覽器把檔案存進硬碟快取
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        try:
            for chunk in r.iter_content(256 * 1024):
                self.wfile.write(chunk)
        except (ConnectionError, OSError):
            pass                                   # 使用者關掉預覽或拖動影片
        finally:
            r.close()

    def do_POST(self):
        if not self._host_ok():
            return self._send(403, "forbidden", "text/plain")
        u = urllib.parse.urlsplit(self.path)
        n = int(self.headers.get("Content-Length") or 0)
        if n > 256 * 1024:
            return self._send(413, {"ok": False, "error": "內容太大"})
        try:
            body = json.loads(self.rfile.read(n) or b"{}")
            if not isinstance(body, dict):
                raise ValueError
        except ValueError:
            return self._send(400, {"ok": False, "error": "格式錯誤"})
        if self._public() and u.path in ("/api/pair/start", "/api/pair/finish", "/api/unlock/start",
                                         "/api/unlock/finish", "/api/lock"):
            if not (self.headers.get("Content-Type") or "").startswith("application/json"):
                return self._send(415, {"ok": False, "error": "格式錯誤"})
            try:
                return self._send(200, {"ok": True, "data": self._phone_api(u.path, body)})
            except ValueError as ex:
                return self._send(200, {"ok": False, "error": str(ex)})
            except Exception:
                return self._send(200, {"ok": False, "error": "驗證失敗"})
        if not self._auth({}):
            return self._send(403, {"ok": False, "locked": True, "error": "請重新解鎖"})
        if self._public() and u.path not in ("/api/viewed", "/api/delete", "/api/keep", "/api/rename"):
            return self._send(403, {"ok": False, "error": "手機只能看、下載、改名和刪除"})
        if u.path == "/api/rename":
            def rename():
                p = CLOUD.check_path(body.get("path", ""))
                new = " ".join(str(body.get("newname", "")).split())          # 換行、Tab、連續空白都變一個空白
                if not new or new in (".", "..") or new.startswith(".") or len(new) > 200 \
                        or any(ch in new for ch in '/\\:*?"<>|') or any(ord(ch) < 32 for ch in new):
                    raise TeraBoxError('新名稱不能空白、不能以 . 開頭、不能超過 200 字，也不能有 / \\ : * ? " < > |')
                if archive.is_archive(p):
                    raise TeraBoxError("封存檔不能改名（改了就還原不回去）")
                folder = p.rsplit("/", 1)[0]
                if new == p.rsplit("/", 1)[1]:
                    return {"path": p}
                if any(x.get("name") == new for x in CLOUD.list(folder, True)):
                    raise TeraBoxError("這個資料夾已經有同名的檔案了")
                CLOUD.call(lambda tb: tb.rename(p, new))
                CLOUD.forget(p)
                np = p.rsplit("/", 1)[0] + "/" + new
                CLOUD.moved(p, np)
                previews.move(p, np)
                return {"path": np}
            return self._api(rename)
        if u.path == "/api/restore":
            def restore():
                p = CLOUD.check_path(body.get("path", ""))
                if not archive.is_archive(p):
                    raise TeraBoxError("這不是封存檔")
                if (JOBS.get(p) or {}).get("state") != "running":
                    threading.Thread(target=restore_job, args=(p,), daemon=True).start()
                return {}
            return self._api(restore)
        if u.path == "/api/keep":
            def keep():
                p = CLOUD.check_path(body.get("path", ""))
                archive.keep(p)
                with CLOUD.vlock:
                    CLOUD.views[p] = archive.ts(time.time())
                return {}
            return self._api(keep)
        if u.path == "/api/viewed":
            def viewed():
                CLOUD.viewed(CLOUD.check_path(body.get("path", "")))
                return {}
            return self._api(viewed)
        if u.path == "/api/delete":
            def delete():
                paths = [CLOUD.check_path(p) for p in body.get("paths") or []]
                if not paths:
                    raise TeraBoxError("沒有選檔案")
                CLOUD.call(lambda tb: tb.delete(paths))
                CLOUD.forget(*paths)
                for p in paths:                     # 原檔刪了，預覽也刪
                    previews.drop(p)
                    previews.drop_archive(p)
                CLOUD.forget_views(paths)           # 看過紀錄也清掉
                return {"deleted": len(paths)}
            return self._api(delete)
        self._send(404, {"ok": False, "error": "not found"})


def port_in_use(p):
    """任何程式（包括綁在 0.0.0.0 的）已經在用這個埠就跳過"""
    with socket.socket() as c:
        c.settimeout(0.3)
        if c.connect_ex(("127.0.0.1", p)) == 0:
            return True
    return False


class Server(ThreadingHTTPServer):
    allow_reuse_address = False          # 搭配 SO_EXCLUSIVEADDRUSE，不搶別人的埠
    daemon_threads = True


def bind(ip, p):
    srv = Server((ip, p), Handler, bind_and_activate=False)
    if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):       # Windows：不和別的程式共用同一個埠
        srv.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
    try:
        srv.server_bind()
        srv.server_activate()
    except OSError:
        srv.server_close()
        raise
    return srv


def tailscale_self():
    """回傳 (IP, 名稱)；沒裝或沒登入就是 (None, None)"""
    try:
        out = subprocess.run([TAILSCALE, "status", "--self", "--peers=false", "--json"], capture_output=True,
                             timeout=10, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)).stdout
        me = json.loads(out)["Self"]
        ip = next((x for x in me.get("TailscaleIPs") or [] if "." in x), None)
        return ip, (me.get("DNSName") or "").rstrip(".") or None
    except Exception:
        return None, None


def make_servers(ips, prefer=None, first=8791, last=8830):
    """所有 ip 都用同一個埠（手機書籤才不會變）"""
    order = ([prefer] if prefer else []) + [p for p in range(first, last) if p != prefer]
    for p in order:
        if port_in_use(p) or any(ip != "127.0.0.1" and port_open(ip, p) for ip in ips):
            continue
        srvs = []
        try:
            for ip in ips:
                srvs.append(bind(ip, p))
            return srvs
        except OSError:
            for s2 in srvs:
                s2.server_close()
    raise SystemExit("找不到可以用的連接埠")


def port_open(ip, p):
    with socket.socket() as c:
        c.settimeout(0.3)
        return c.connect_ex((ip, p)) == 0


def load_settings():
    try:
        with open(SETTINGS, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def save_settings(d):
    os.makedirs(DATA, exist_ok=True)
    with open(SETTINGS, "w", encoding="utf-8") as f:
        json.dump(d, f, ensure_ascii=False, indent=1)


def main():
    global CLOUD
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except Exception:
        pass
    global TOKEN
    CLOUD = Cloud()
    global DOCS
    DOCS = docview.DocViewer(CLOUD.cfg["staging_dir"], log=lambda *a: None)
    remote = "--remote" in sys.argv
    ips = ["127.0.0.1"]
    st = {}
    if remote:
        ts_ip, ts_name = tailscale_self()
        if not ts_ip:                            # 沒裝 Tailscale：只有這台電腦能看，手機要等裝好 Tailscale 才能用
            print("找不到 Tailscale：先只開給這台電腦看；要用手機看，請照說明裝好 Tailscale 後重新開機")
            ts_name = None
        # 手機一律走公開網址＋Face ID；不再開 Tailscale 內網的「網址＋通行碼」入口
        global PUBLIC_HOST
        if ts_name:
            PUBLIC_HOST = ts_name.lower()          # 這個名稱只給 Funnel 公開網址用（要手機解鎖）
        st = load_settings()
        if not st.get("token"):
            st["token"] = secrets.token_urlsafe(24)
        TOKEN = st["token"]
    srvs = make_servers(ips, st.get("port"))
    port = srvs[0].server_port
    url = f"http://127.0.0.1:{port}/?t={TOKEN}"
    print("TeraBox 檔案管理已啟動。關掉這個視窗就結束。")
    if remote:
        st["port"] = port
        st.pop("phone_url", None)
        st["public_url"] = f"https://{PUBLIC_HOST}:{PUBLIC_PORT}/" if PUBLIC_HOST else ""
        save_settings(st)
        old = os.path.join(HERE, "手機網址.txt")       # 舊的「網址＋通行碼」入口已關掉
        if os.path.exists(old):
            os.remove(old)
        print("手機請用設定頁面的「加一支手機」掃碼配對")
    if "--no-browser" not in sys.argv:
        webbrowser.open(url)
    for s2 in srvs[1:]:
        threading.Thread(target=s2.serve_forever, daemon=True).start()
    try:
        srvs[0].serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
