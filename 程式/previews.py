# -*- coding: utf-8 -*-
"""
文件預覽的「預先做好的頁面圖片」（存在 data/previews，跟雲端的原檔綁在一起）

- 備份上傳前（檔案還在電腦上）就把 Word／PPT／Excel／PDF／DWG／DXF 轉成每頁一張 JPEG，
  手機打開時直接給圖，不用從 TeraBox 下載原檔、也不用再轉。
- 跟原檔一起走：
    原檔改名        → 預覽跟著改（move）
    原檔一年沒開被封存 → 預覽也打包成一個 zip（pack），還原時一起解開（unpack）
    三年沒開被刪除   → 預覽一起刪（drop / drop_archive）
"""
import hashlib
import json
import os
import shutil
import threading
import time
import zipfile

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.join(HERE, "data", "previews")
PACKED = os.path.join(ROOT, "_封存")
WIDTH = 1080            # 手機看夠清楚，又不會太大
QUALITY = 72
MAX_PAGES = 300         # 超過的只存前 300 頁，後面的頁再即時轉
LOCK = threading.Lock()


def key(path):
    return hashlib.sha1(path.encode("utf-8")).hexdigest()[:20]


def folder(path):
    return os.path.join(ROOT, key(path))


def info(path):
    """有做好的預覽就回傳 {"pages": 總頁數, "saved": 存了幾頁}，沒有回傳 None"""
    try:
        with open(os.path.join(folder(path), "meta.json"), encoding="utf-8") as f:
            m = json.load(f)
        return m if m.get("path") == path else None
    except (OSError, ValueError):
        return None


def page(path, n):
    p = os.path.join(folder(path), f"{n:04d}.jpg")
    try:
        with open(p, "rb") as f:
            return f.read()
    except OSError:
        return None


def save_pdf(path, pdf_bytes):
    """把 PDF 每一頁畫成 JPEG 存起來"""
    import pymupdf
    final = folder(path)
    tmp = final + ".making"
    shutil.rmtree(tmp, ignore_errors=True)
    os.makedirs(tmp)
    try:
        with pymupdf.open(stream=pdf_bytes, filetype="pdf") as d:
            total = d.page_count
            saved = min(total, MAX_PAGES)
            for n in range(saved):
                pg = d[n]
                zoom = max(0.3, min(4.0, WIDTH / max(1.0, pg.rect.width)))
                pix = pg.get_pixmap(matrix=pymupdf.Matrix(zoom, zoom), alpha=False)
                with open(os.path.join(tmp, f"{n:04d}.jpg"), "wb") as f:
                    f.write(pix.tobytes("jpeg", jpg_quality=QUALITY))
        with open(os.path.join(tmp, "meta.json"), "w", encoding="utf-8") as f:
            json.dump({"path": path, "pages": total, "saved": saved,
                       "made": time.strftime("%Y-%m-%dT%H:%M:%S")}, f, ensure_ascii=False)
        with LOCK:
            shutil.rmtree(final, ignore_errors=True)
            os.replace(tmp, final)
        return total
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def make_from_local(src, path, work_root, office=None, log=print):
    """電腦上的檔案 src（雲端路徑 path）→ 做預覽。office 是 docview._OfficeWorker（可共用）"""
    import docview
    kind = docview.kind_of(src)
    if not kind:
        return None, office
    t = time.time()
    if kind == "pdf":
        with open(src, "rb") as f:
            data = f.read()
    else:
        work = os.path.join(work_root, "_預覽暫存", f"{time.time():.6f}".replace(".", ""))
        os.makedirs(work)
        try:
            ext = os.path.splitext(src)[1].lower()
            copy = os.path.join(work, "src" + ext)
            shutil.copyfile(src, copy)
            if kind == "cad":
                data = docview.cad_to_pdf(copy, work)
            else:
                office = office or docview._OfficeWorker()
                out = os.path.join(work, "out.pdf")
                office.convert(copy, out)
                with open(out, "rb") as f:
                    data = f.read()
        finally:
            shutil.rmtree(work, ignore_errors=True)
    n = save_pdf(path, data)
    log(f"  預覽做好了：{os.path.basename(path)}（{n} 頁，{time.time() - t:.1f} 秒）")
    return n, office


# ---------------------------------------------------------------- 跟原檔一起走
def move(old, new):
    src = folder(old)
    if not os.path.isdir(src):
        return
    with LOCK:
        dst = folder(new)
        shutil.rmtree(dst, ignore_errors=True)
        os.replace(src, dst)
        mp = os.path.join(dst, "meta.json")
        with open(mp, encoding="utf-8") as f:
            m = json.load(f)
        m["path"] = new
        with open(mp, "w", encoding="utf-8") as f:
            json.dump(m, f, ensure_ascii=False)


def drop(path):
    shutil.rmtree(folder(path), ignore_errors=True)


def pack(paths, archive_path):
    """原檔被封存時：這些檔的預覽打包成一個 zip（跟著封存檔），原本的資料夾刪掉"""
    have = [p for p in paths if info(p)]
    if not have:
        return 0
    os.makedirs(PACKED, exist_ok=True)
    zp = os.path.join(PACKED, key(archive_path) + ".zip")
    with LOCK:
        with zipfile.ZipFile(zp, "a", zipfile.ZIP_DEFLATED, compresslevel=9) as z:
            for p in have:
                d = folder(p)
                for name in os.listdir(d):
                    z.write(os.path.join(d, name), f"{key(p)}/{name}")
        for p in have:
            shutil.rmtree(folder(p), ignore_errors=True)
    return len(have)


def unpack(archive_path):
    """封存檔還原時：預覽也解回來"""
    zp = os.path.join(PACKED, key(archive_path) + ".zip")
    if not os.path.isfile(zp):
        return 0
    with LOCK:
        with zipfile.ZipFile(zp) as z:
            for n in z.namelist():
                parts = n.split("/")
                if len(parts) != 2 or ".." in n or "\\" in n:
                    continue
                z.extract(n, ROOT)
            count = len({n.split("/")[0] for n in z.namelist()})
        os.remove(zp)
    return count


def drop_archive(archive_path):
    try:
        os.remove(os.path.join(PACKED, key(archive_path) + ".zip"))
    except OSError:
        pass


def total_size():
    t = 0
    for base, _, files in os.walk(ROOT):
        t += sum(os.path.getsize(os.path.join(base, f)) for f in files)
    return t
