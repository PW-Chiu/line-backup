# -*- coding: utf-8 -*-
"""
TeraBox 舊檔整理（不碰 LINE 畫面，什麼時候跑都可以）

規則（config.json 可改）：
  - 「最後一次碰」＝ 上傳時間 和 在看檔 App 打開的時間（data/views.json），取比較晚的那個。
  - compress_days（預設 365）：一個月份資料夾裡「每個檔案」都超過這麼久沒碰，就把整個資料夾
    打包成一個 .tar.xz 封存檔（無損，可以還原成一模一樣的原檔）。
    有 tools/cjxl.exe 時，JPEG 照片會先轉成 JPEG XL（無損，小約 20%，還原後和原檔每個位元都一樣）。
  - delete_days（預設 1095，三年）：超過這麼久沒碰的封存檔或檔案，先發手機通知列出清單；
    delete_notice_days（預設 7）天內在看檔 App 打開它（或按「保留」）就不刪，否則刪除（進 TeraBox 回收站，
    TeraBox 免費帳號回收站只放幾天，之後就永久消失）。

暫存：下載和打包時會暫時放在 staging_dir 底下，做完馬上刪掉。

    python archive.py                     照規則跑一次
    python archive.py --dry-run           只列出會做什麼
    python archive.py --restore 雲端路徑   把封存檔還原成原本的檔案
"""
import argparse
import datetime
import hashlib
import io
import json
import os
import shutil
import subprocess
import sys
import tarfile
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

import config                                        # noqa: E402
import previews                                      # noqa: E402
import notifier                                      # noqa: E402
from terabox import TeraBox, TeraBoxError, join       # noqa: E402

DATA = os.path.join(HERE, "data")
VIEWS = os.path.join(DATA, "views.json")
ARCHIVES = os.path.join(DATA, "archives.json")       # 封存檔 -> {last_touch, files, ...}
PENDING = os.path.join(DATA, "pending_delete.json")  # 雲端路徑 -> 第一次通知的日期
TOOLS = os.path.join(HERE, "tools")
CJXL = os.path.join(TOOLS, "cjxl.exe")
DJXL = os.path.join(TOOLS, "djxl.exe")
SUFFIX = ".封存.tar.xz"
MANIFEST = "_封存清單.json"
LOCK = threading.Lock()
NOWIN = getattr(subprocess, "CREATE_NO_WINDOW", 0)


# ---------------------------------------------------------------- 小工具
def read_json(path, default):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return default


def write_json(path, d):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(d, f, ensure_ascii=False, indent=1)
    os.replace(tmp, path)


def md5(path):
    h = hashlib.md5()
    with open(path, "rb") as f:
        for b in iter(lambda: f.read(1 << 20), b""):
            h.update(b)
    return h.hexdigest()


def ts(t):
    return datetime.datetime.fromtimestamp(t).isoformat(timespec="seconds")


def parse(iso):
    try:
        return datetime.datetime.fromisoformat(iso).timestamp()
    except (TypeError, ValueError):
        return 0


def size_text(b):
    return f"{b / 1048576:.1f} MB" if b >= 1048576 else f"{b / 1024:.0f} KB"


def is_archive(name):
    return name.endswith(SUFFIX)


def jxl_ready():
    return os.path.isfile(CJXL) and os.path.isfile(DJXL)


def last_touch(item, views, archives):
    """上傳時間、看檔 App 打開時間、封存檔記錄的時間，取最晚的"""
    t = max(int(item.get("server_mtime") or 0), int(item.get("server_ctime") or 0))
    t = max(t, parse(views.get(item["path"], "")))
    if item["path"] in archives:
        t = max(t, parse(archives[item["path"]].get("last_touch", "")))
    return t


class Work:
    def __init__(self, cfg=None, log=print, tb=None):
        self.cfg = cfg or config.load()
        self.log = log
        self.root = "/" + (self.cfg.get("terabox_root") or "/LINE備份").strip("/")
        self.tb = tb
        self.tmp_root = os.path.join(self.cfg["staging_dir"], "_封存暫存")

    def client(self):
        if self.tb is None:
            self.tb = TeraBox(self.cfg["terabox_cookie"], log=self.log)
            self.tb.login()
        return self.tb

    def tmpdir(self):
        d = os.path.join(self.tmp_root, datetime.datetime.now().strftime("%Y%m%d_%H%M%S_%f"))
        os.makedirs(d)
        return d

    # ------------------------------------------------------------ 掃描
    def months(self, only=None):
        """回傳 [(月份資料夾路徑, [檔案…])]"""
        tb = self.client()
        out = []
        chats = [x for x in tb.list_all(self.root) if int(x.get("isdir", 0))]
        for c in chats:
            if only and c["path"] != only and not only.startswith(c["path"] + "/"):
                continue
            for m in tb.list_all(c["path"]):
                if not int(m.get("isdir", 0)):
                    continue
                if only and only != c["path"] and m["path"] != only:
                    continue
                files = [f for f in tb.list_all(m["path"]) if not int(f.get("isdir", 0))]
                out.append((m["path"], files))
        return out

    # ------------------------------------------------------------ 壓縮
    def compress_month(self, folder, files, touch):
        """把 folder 裡不是封存檔的檔案打包成一個封存檔；全部驗證過才刪原檔"""
        tb = self.client()
        files = [f for f in files if not is_archive(f["server_filename"])]
        if not files:
            return 0
        work = self.tmpdir()
        try:
            src = os.path.join(work, "src")
            os.makedirs(src)
            manifest = {"folder": folder, "created": ts(time.time()), "last_touch": ts(touch),
                        "files": [], "jxl": False}
            for f in files:
                name = f["server_filename"]
                local = os.path.join(src, name)
                tb.download(f["path"], local, f.get("size"))
                entry = {"name": name, "size": os.path.getsize(local), "md5": md5(local),
                         "mtime": int(f.get("server_mtime") or 0), "stored": name}
                if jxl_ready() and name.lower().endswith((".jpg", ".jpeg")):
                    jx = local + ".jxl"
                    ok = subprocess.run([CJXL, local, jx, "--lossless_jpeg=1", "-e", "7"], capture_output=True,
                                        creationflags=NOWIN).returncode == 0 and os.path.isfile(jx)
                    back = local + ".back.jpg"
                    if ok:          # 先試著還原一次，確定每個位元都一樣才用
                        ok = subprocess.run([DJXL, jx, back], capture_output=True,
                                            creationflags=NOWIN).returncode == 0 and md5(back) == entry["md5"]
                    use = ok and os.path.getsize(jx) < entry["size"]
                    if use:
                        os.remove(local)
                        entry["stored"] = name + ".jxl"
                        manifest["jxl"] = True
                    for x in ([back] if use else [jx, back]):
                        if os.path.exists(x):
                            os.remove(x)
                manifest["files"].append(entry)
            month = folder.rsplit("/", 1)[-1]
            arc_name = f"{month}_{len(files)}個檔{SUFFIX}"
            arc = os.path.join(work, arc_name)
            with tarfile.open(arc, "w:xz", preset=6) as t:
                data = json.dumps(manifest, ensure_ascii=False, indent=1).encode("utf-8")
                ti = tarfile.TarInfo(MANIFEST)
                ti.size = len(data)
                t.addfile(ti, io.BytesIO(data))
                for e in manifest["files"]:
                    t.add(os.path.join(src, e["stored"]), arcname=e["stored"])
            self.check_archive(arc, work)                    # 打開檢查一次
            orig = sum(e["size"] for e in manifest["files"])
            new = os.path.getsize(arc)
            info = tb.upload(arc, folder, arc_name)
            remote = info.get("path") or join(folder, arc_name)
            tb.delete([f["path"] for f in files])            # 進 TeraBox 回收站
            np_ = previews.pack([f["path"] for f in files], remote)     # 預覽跟著一起打包
            if np_:
                self.log(f"  {np_} 個預覽也一起打包了")
            with LOCK:
                reg = read_json(ARCHIVES, {})
                reg[remote] = {"last_touch": ts(touch), "created": manifest["created"], "original_bytes": orig,
                               "archive_bytes": new, "files": [e["name"] for e in manifest["files"]],
                               "jxl": manifest["jxl"]}
                write_json(ARCHIVES, reg)
            self.log(f"  已封存 {folder}：{len(files)} 個檔，{size_text(orig)} → {size_text(new)}")
            return orig - new
        finally:
            shutil.rmtree(work, ignore_errors=True)

    def check_archive(self, arc, work):
        """解開到另一個暫存資料夾，逐一比對 MD5（JPEG XL 會先還原）"""
        out = os.path.join(work, "check")
        files = self.extract(arc, out)
        shutil.rmtree(out, ignore_errors=True)
        return files

    def extract(self, arc, out):
        """解開封存檔，回傳 [(本機路徑, 原檔名, mtime)]；任何一個 MD5 不符就丟錯"""
        os.makedirs(out, exist_ok=True)
        with tarfile.open(arc, "r:xz") as t:
            mf = json.loads(t.extractfile(MANIFEST).read().decode("utf-8"))
            for e in mf["files"]:
                m = t.getmember(e["stored"])
                if not m.isfile() or "/" in e["stored"] or "\\" in e["stored"] or e["stored"].startswith(".."):
                    raise TeraBoxError("封存檔內容不正常：" + e["stored"])
                with t.extractfile(m) as r, open(os.path.join(out, e["stored"]), "wb") as w:
                    shutil.copyfileobj(r, w)
        res = []
        for e in mf["files"]:
            p = os.path.join(out, e["stored"])
            if e["stored"] != e["name"]:
                if not os.path.isfile(DJXL):
                    raise TeraBoxError("還原 JPEG XL 需要 tools/djxl.exe")
                back = os.path.join(out, e["name"])
                if subprocess.run([DJXL, p, back], capture_output=True, creationflags=NOWIN).returncode != 0:
                    raise TeraBoxError("JPEG XL 還原失敗：" + e["name"])
                os.remove(p)
                p = back
            if md5(p) != e["md5"] or os.path.getsize(p) != e["size"]:
                raise TeraBoxError("檢查不通過（內容和原檔不同）：" + e["name"])
            res.append((p, e["name"], e.get("mtime", 0)))
        return res

    # ------------------------------------------------------------ 還原
    def restore(self, remote):
        tb = self.client()
        folder, name = remote.rsplit("/", 1)
        if not is_archive(name) or not remote.startswith(self.root + "/"):
            raise TeraBoxError("這不是封存檔：" + remote)
        work = self.tmpdir()
        try:
            arc = os.path.join(work, "a.tar.xz")
            tb.download(remote, arc)
            files = self.extract(arc, os.path.join(work, "out"))
            for p, n, mt in files:
                if mt:
                    os.utime(p, (mt, mt))
                tb.upload(p, folder, n)
            tb.delete([remote])
            previews.unpack(remote)                          # 預覽也解回來
            now = ts(time.time())
            with LOCK:
                reg = read_json(ARCHIVES, {})
                reg.pop(remote, None)
                write_json(ARCHIVES, reg)
                views = read_json(VIEWS, {})
                for _, n, _ in files:
                    views[join(folder, n)] = now          # 還原＝剛剛用過，重新算 365 天
                write_json(VIEWS, views)
                pend = read_json(PENDING, {})
                pend.pop(remote, None)
                write_json(PENDING, pend)
            self.log(f"  已還原 {remote}：{len(files)} 個檔")
            return len(files)
        finally:
            shutil.rmtree(work, ignore_errors=True)

    # ------------------------------------------------------------ 主流程
    def run(self, dry=False, only=None, compress_days=None, delete_days=None):
        cfg = self.cfg
        if cfg.get("enabled") is False:
            self.log("這個工具已停用，不整理舊檔")
            return {"disabled": True}
        cdays = compress_days if compress_days is not None else int(cfg.get("compress_days", 365))
        ddays = delete_days if delete_days is not None else int(cfg.get("delete_days", 1095))
        notice = int(cfg.get("delete_notice_days", 7))
        now = time.time()
        views = read_json(VIEWS, {})
        archives = read_json(ARCHIVES, {})
        pend = read_json(PENDING, {})
        saved = 0
        compressed = []
        old = []                     # (path, last_touch, size)
        months = self.months(only)
        self.log(f"舊檔整理：{len(months)} 個月份資料夾；壓縮 {cdays} 天、刪除 {ddays} 天" + ("（只列出）" if dry else ""))
        for folder, files in months:
            for f in files:
                t = last_touch(f, views, archives)
                if now - t >= ddays * 86400:
                    old.append((f["path"], t, int(f.get("size") or 0)))
            plain = [f for f in files if not is_archive(f["server_filename"])]
            if not plain:
                continue
            touch = max(last_touch(f, views, archives) for f in plain)
            if now - touch < cdays * 86400:
                continue
            if any(p in pend for p in (f["path"] for f in plain)):
                continue                 # 已在刪除通知期間的，不先壓縮
            compressed.append(folder)
            if dry:
                self.log(f"  會封存 {folder}（{len(plain)} 個檔，最後一次碰 {ts(touch)[:10]}）")
                continue
            try:
                saved += self.compress_month(folder, plain, touch)
            except Exception as ex:
                self.log(f"  封存 {folder} 失敗（原檔沒動）：{ex}")
        # ---- 三年沒碰：先通知、再刪
        old_paths = {p for p, _, _ in old}
        for p in list(pend):
            if p not in old_paths:
                pend.pop(p)              # 期間內被打開過（或已不存在），取消
        new_notice = []
        to_delete = []
        for p, t, sz in old:
            if p not in pend:
                pend[p] = ts(now)
                new_notice.append((p, t, sz))
            elif now - parse(pend[p]) >= notice * 86400:
                to_delete.append(p)
        if dry:
            for p, t, _ in old:
                self.log(f"  {'會刪除' if p in to_delete else '會通知要刪'} {p}（最後一次碰 {ts(t)[:10]}）")
            return {"compressed": compressed, "notice": [p for p, _, _ in new_notice], "delete": to_delete}
        if to_delete:
            self.client().delete(to_delete)
            for p in to_delete:
                pend.pop(p, None)
                archives.pop(p, None)
                previews.drop(p)                 # 預覽跟著刪
                previews.drop_archive(p)
            with LOCK:
                reg = read_json(ARCHIVES, {})
                for p in to_delete:
                    reg.pop(p, None)
                write_json(ARCHIVES, reg)
            self.log(f"  已刪除 {len(to_delete)} 個三年沒碰的檔案（進 TeraBox 回收站）")
            notifier.notify(cfg, "LINE 備份：已刪除舊檔", f"{len(to_delete)} 個三年沒打開的檔案已刪除（在 TeraBox 回收站，幾天後永久消失）：\n"
                            + "\n".join(p[len(self.root) + 1:] for p in to_delete[:15]), True)
        write_json(PENDING, pend)
        if new_notice:
            self.log(f"  {len(new_notice)} 個檔案三年沒碰，已通知，{notice} 天後刪除")
            notifier.notify(cfg, f"LINE 備份：{notice} 天後要刪除 {len(new_notice)} 個舊檔",
                            "這些檔案三年沒打開了。想留下的，請在看檔 App 首頁「即將刪除」按「保留」：\n"
                            + "\n".join(p[len(self.root) + 1:] for p, _, _ in new_notice[:15])
                            + ("\n…" if len(new_notice) > 15 else ""), True)
        if saved > 0:
            self.log(f"  這次封存省下 {size_text(saved)}")
        return {"compressed": compressed, "notice": [p for p, _, _ in new_notice], "delete": to_delete, "saved": saved}


def pending_list():
    pend = read_json(PENDING, {})
    cfg = config.load()
    notice = int(cfg.get("delete_notice_days", 7))
    return [{"path": p, "since": t, "delete_on": ts(parse(t) + notice * 86400)[:10]} for p, t in sorted(pend.items())]


def keep(path):
    """「保留」：記成剛打開過，並從刪除清單拿掉"""
    with LOCK:
        views = read_json(VIEWS, {})
        views[path] = ts(time.time())
        write_json(VIEWS, views)
        pend = read_json(PENDING, {})
        pend.pop(path, None)
        write_json(PENDING, pend)


def main():
    ap = argparse.ArgumentParser(description="TeraBox 舊檔整理")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--restore")
    ap.add_argument("--only", help="只處理這個雲端資料夾（測試用）")
    ap.add_argument("--compress-days", type=int)
    ap.add_argument("--delete-days", type=int)
    a = ap.parse_args()
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except Exception:
        pass
    w = Work()
    if a.restore:
        w.restore(a.restore)
        return
    print(json.dumps(w.run(a.dry_run, a.only, a.compress_days, a.delete_days), ensure_ascii=False))


if __name__ == "__main__":
    main()
