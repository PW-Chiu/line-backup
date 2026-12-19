# -*- coding: utf-8 -*-
"""
TeraBox 雲端（網頁版介面，用你自己瀏覽器登入後的 Cookie）

不是官方開放平台：TeraBox 改版時這裡可能要跟著改。
Cookie 只存在本機 config.json，不會傳給 TeraBox 以外的地方。
"""
import hashlib
import json
import os
import re
import time
import urllib.parse

import requests

APP = {"app_id": "250528", "web": "1", "channel": "dubox", "clienttype": "0"}
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0 Safari/537.36")
SINGLE_LIMIT = 2 * 1024 ** 3 - 1       # 小於 2GB 整個檔案一次傳
CHUNK = 120 * 1024 ** 2                # 大檔每片 120MB


class TeraBoxError(Exception):
    pass


class NotLoggedIn(TeraBoxError):
    pass


def parse_cookie(text):
    """接受整串 Cookie（a=1; b=2）或只有 ndus 的值；回傳 dict"""
    text = (text or "").strip().strip('"').strip("'")
    if not text:
        return {}
    if "=" not in text:
        return {"ndus": text}
    out = {}
    for part in text.split(";"):
        if "=" in part:
            k, v = part.split("=", 1)
            if k.strip():
                out[k.strip()] = v.strip()
    return out


def md5_file(path, start=0, length=None):
    h = hashlib.md5()
    with open(path, "rb") as f:
        f.seek(start)
        left = length
        while True:
            n = 1024 * 1024 if left is None else min(1024 * 1024, left)
            if n == 0:
                break
            b = f.read(n)
            if not b:
                break
            h.update(b)
            if left is not None:
                left -= len(b)
    return h.hexdigest()


def join(*parts):
    p = "/".join(s.strip("/") for s in parts if s and s.strip("/"))
    return "/" + p


class _Slice:
    """讓 requests 只讀檔案的一段"""

    def __init__(self, path, start, length):
        self.f = open(path, "rb")
        self.f.seek(start)
        self.left = length

    def read(self, n=-1):
        if self.left <= 0:
            return b""
        n = self.left if n is None or n < 0 else min(n, self.left)
        b = self.f.read(n)
        self.left -= len(b)
        return b

    def close(self):
        self.f.close()


class TeraBox:
    def __init__(self, cookie, base="https://www.terabox.com", log=print):
        self.cookies = parse_cookie(cookie)
        if "ndus" not in self.cookies:
            raise NotLoggedIn("Cookie 裡沒有 ndus（請照說明重新複製）")
        self.base = base.rstrip("/")
        self.log = log
        self.s = requests.Session()
        self.s.headers.update({"User-Agent": UA, "Referer": self.base + "/main"})
        for k, v in self.cookies.items():
            self.s.cookies.set(k, v)
        self.js_token = ""
        self.bdstoken = ""
        self.upload_host = ""
        self._dirs = set()

    # ------------------------------------------------ 基本
    def _check(self, d, what):
        no = d.get("errno", d.get("error_code", 0))
        if no in (0, "0", None):
            return d
        msg = d.get("errmsg") or d.get("error_msg") or d.get("show_msg") or ""
        if no in (-6, 9019, 4000023) or "need verify" in str(msg) or "login" in str(msg).lower():
            raise NotLoggedIn(f"TeraBox 登入過期（{what}：errno {no} {msg}）")
        raise TeraBoxError(f"{what} 失敗：errno {no} {msg}".strip())

    def _params(self, extra=None):
        p = dict(APP)
        if self.js_token:
            p["jsToken"] = self.js_token
        if self.bdstoken:
            p["bdstoken"] = self.bdstoken
        if extra:
            p.update(extra)
        return p

    def _get(self, path, params=None, what=""):
        r = self.s.get(self.base + path, params=self._params(params), timeout=30)
        return self._check(self._json(r, what), what or path)

    def _post(self, path, params=None, data=None, what=""):
        r = self.s.post(self.base + path, params=self._params(params), data=data, timeout=60)
        return self._check(self._json(r, what), what or path)

    @staticmethod
    def _json(r, what):
        try:
            return r.json()
        except ValueError:
            raise TeraBoxError(f"{what or r.url} 回傳的不是資料（HTTP {r.status_code}）") from None

    def login(self):
        """取得 jsToken / bdstoken，並確認登入有效；回傳 (已用, 總容量) bytes"""
        r = self.s.get(self.base + "/main", timeout=30, allow_redirects=True)
        u = urllib.parse.urlsplit(r.url)
        if u.netloc and u.netloc != urllib.parse.urlsplit(self.base).netloc:
            self.base = f"{u.scheme}://{u.netloc}"            # 例如轉到 www.1024terabox.com
            self.s.headers["Referer"] = self.base + "/main"
        html = r.text
        for pat in (r"fn%28%22(\w+)%22%29", r'"jsToken"\s*:\s*"(\w+)"', r"jsToken\s*=\s*['\"](\w+)"):
            m = re.search(pat, html)
            if m:
                self.js_token = m.group(1)
                break
        m = re.search(r'"bdstoken"\s*:\s*"(\w+)"', html)
        if m:
            self.bdstoken = m.group(1)
        if not self.bdstoken:
            try:
                d = self._get("/api/gettemplatevariable",
                              {"fields": json.dumps(["bdstoken", "token", "uk"])}, "讀取 bdstoken")
                res = d.get("result") or {}
                self.bdstoken = res.get("bdstoken", "")
                self.js_token = self.js_token or res.get("token", "")
            except NotLoggedIn:
                raise
            except TeraBoxError:
                pass
        q = self._get("/api/quota", {"checkfree": "1", "checkexpire": "1"}, "讀取容量")
        return int(q.get("used", 0)), int(q.get("total", 0))

    # ------------------------------------------------ 資料夾 / 列表
    def list(self, d, page=1, num=1000):
        res = self._get("/api/list", {"dir": d, "num": num, "page": page, "order": "name",
                                      "desc": "0", "showempty": "0"}, "讀取資料夾")
        return res.get("list", [])

    def list_all(self, d):
        out, page = [], 1
        while True:
            got = self.list(d, page=page)
            out += got
            if len(got) < 1000:
                return out
            page += 1

    def exists(self, path):
        parent, name = path.rsplit("/", 1)
        try:
            for it in self.list_all(parent or "/"):
                if it.get("server_filename") == name:
                    return it
        except TeraBoxError:
            return None
        return None

    def mkdir(self, path):
        """一層一層建立；已存在就略過"""
        cur = ""
        for part in [p for p in path.split("/") if p]:
            cur += "/" + part
            if cur in self._dirs:
                continue
            it = self.exists(cur)
            if not it:
                self._post("/api/create", {"a": "commit"},
                           {"path": cur, "isdir": "1", "size": "0", "block_list": "[]",
                            "rtype": "0", "local_mtime": str(int(time.time()))}, "建立資料夾")
            self._dirs.add(cur)

    def search(self, key, d="/", recursion=True):
        res = self._get("/api/search", {"key": key, "dir": d, "recursion": "1" if recursion else "0",
                                        "num": "500", "page": "1"}, "搜尋")
        return res.get("list", [])

    def rename(self, path, newname):
        self._post("/api/filemanager", {"opera": "rename", "async": "1", "onnest": "fail"},
                   {"filelist": json.dumps([{"path": path, "newname": newname}], ensure_ascii=False)}, "改名")

    def delete(self, paths):
        self._post("/api/filemanager", {"opera": "delete", "async": "1", "onnest": "fail"},
                   {"filelist": json.dumps(list(paths), ensure_ascii=False)}, "刪除")

    # ------------------------------------------------ 上傳
    def dlink(self, path):
        r = self._get("/api/filemetas", {"target": json.dumps([path], ensure_ascii=False), "dlink": "1"}, "讀檔案")
        url = ((r.get("info") or [{}])[0]).get("dlink")
        if not url:
            raise TeraBoxError("TeraBox 沒有給這個檔案的讀取網址：" + path)
        return url

    def download(self, path, local, size=None, tries=5):
        """下載到 local（只給壓縮／還原／預覽的暫存用，用完要刪）。斷線會從斷掉的地方接著下載"""
        open(local, "wb").close()
        err = None
        for attempt in range(tries):
            have = os.path.getsize(local)
            if size is not None and have >= int(size):
                break
            hdr = {"Range": f"bytes={have}-"} if have else {}
            try:
                with self.s.get(self.dlink(path), headers=hdr, stream=True, timeout=(15, 30),
                                allow_redirects=True) as r:
                    if r.status_code == 200 and have:            # 伺服器不支援續傳，從頭來
                        open(local, "wb").close()
                    elif r.status_code not in (200, 206):
                        raise TeraBoxError(f"下載失敗（{r.status_code}）：{path}")
                    with open(local, "ab") as f:
                        mark, got = time.time(), 0
                        for chunk in r.iter_content(8 * 1024):
                            f.write(chunk)
                            got += len(chunk)
                            if time.time() - mark > 120:          # 每兩分鐘檢查一次：幾乎沒在動就斷掉重連（會接著下載）
                                if got < 64 * 1024:
                                    raise TeraBoxError("下載卡住（兩分鐘不到 64 KB）")
                                mark, got = time.time(), 0
                if size is None:
                    break
            except Exception as ex:
                err = ex
                time.sleep(2 + attempt * 3)
        got = os.path.getsize(local)
        if size is not None and got != int(size):
            raise TeraBoxError(f"下載不完整（{got} / {size}）：{path}；{err or ''}")
        if size is None and err is not None and got == 0:
            raise TeraBoxError(f"下載失敗：{path}；{err}")
        return local

    def _locate_host(self):
        if self.upload_host:
            return self.upload_host
        dom = urllib.parse.urlsplit(self.base).netloc.split(".", 1)[-1]      # terabox.com
        try:
            r = self.s.get(f"https://d.{dom}/rest/2.0/pcs/file",
                           params={"method": "locateupload", "upload_version": "2.0", "app_id": APP["app_id"]},
                           timeout=20)
            d = r.json()
            host = d.get("host") or ((d.get("servers") or [{}])[0].get("server") or "")
            host = re.sub(r"^https?://", "", host).strip("/")
            if host:
                self.upload_host = host
                return host
        except Exception:
            pass
        self.upload_host = f"c-jp.{dom}"
        return self.upload_host

    def upload(self, local, remote_dir, name=None, progress=None):
        """上傳一個檔案到 remote_dir；同名時自動改名。回傳雲端檔案資訊 {path, size, md5...}"""
        name = name or os.path.basename(local)
        size = os.path.getsize(local)
        mtime = str(int(os.path.getmtime(local)))
        remote = join(remote_dir, name)
        self.mkdir(remote_dir)
        if size <= SINGLE_LIMIT:
            parts = [(0, size)]
        else:
            parts = [(i, min(CHUNK, size - i)) for i in range(0, size, CHUNK)]
        blocks = [md5_file(local, s, n) for s, n in parts]
        pre = self._post("/api/precreate", None,
                         {"path": remote, "autoinit": "1", "target_path": remote_dir.rstrip("/") + "/",
                          "block_list": json.dumps(blocks), "size": str(size), "local_mtime": mtime,
                          "rtype": "1"}, "準備上傳")
        upid = pre.get("uploadid")
        if pre.get("return_type") == 2 and pre.get("info"):         # 雲端已有同內容，秒傳
            return self._verify(pre["info"], size, local)
        if not upid:
            raise TeraBoxError("準備上傳沒有拿到 uploadid：" + json.dumps(pre, ensure_ascii=False)[:200])
        need = pre.get("block_list")
        need = list(range(len(parts))) if need in (None, []) and len(parts) == 1 else (need or [])
        host = self._locate_host()
        for seq in need:
            s, n = parts[seq]
            body = _Slice(local, s, n)
            try:
                r = self.s.post(f"https://{host}/rest/2.0/pcs/superfile2",
                                params={"method": "upload", "type": "tmpfile", "app_id": APP["app_id"],
                                        "channel": "dubox", "clienttype": "0", "web": "1",
                                        "path": remote, "uploadid": upid, "uploadsign": "0",
                                        "partseq": str(seq)},
                                files={"file": ("blob", body, "application/octet-stream")},
                                timeout=max(120, n // (256 * 1024)))
            finally:
                body.close()
            d = self._json(r, "上傳分片")
            if d.get("error_code") or "md5" not in d:
                raise TeraBoxError(f"上傳分片 {seq} 失敗：{json.dumps(d, ensure_ascii=False)[:200]}")
            if d["md5"] != blocks[seq]:
                raise TeraBoxError(f"上傳分片 {seq} 的 MD5 不符")
            if progress:
                progress(seq + 1, len(parts))
        info = self._post("/api/create", {"isdir": "0", "rtype": "1"},
                          {"path": remote, "size": str(size), "uploadid": upid,
                           "target_path": remote_dir.rstrip("/") + "/", "block_list": json.dumps(blocks),
                           "local_mtime": mtime}, "完成上傳")
        return self._verify(info.get("info") or info, size, local)

    def _verify(self, info, size, local):
        path = info.get("path")
        if not path:
            raise TeraBoxError("上傳完成但沒有回傳雲端路徑")
        got = info.get("size")
        if got is not None and int(got) != size:
            raise TeraBoxError(f"雲端大小 {got} 和本機 {size} 不同")
        it = self.exists(path)
        if not it:
            raise TeraBoxError("上傳後在雲端找不到檔案：" + path)
        if int(it.get("size", -1)) != size:
            raise TeraBoxError(f"雲端大小 {it.get('size')} 和本機 {size} 不同")
        return {"path": path, "size": size, "fs_id": it.get("fs_id")}
