# -*- coding: utf-8 -*-
"""
把暫存區的備份上傳到 TeraBox，核對成功後刪掉本機檔案。

    暫存：<staging_dir>\<聊天室>\<年-月>\<檔名>
    雲端：<terabox_root>/<聊天室>/<年-月>/<檔名>

state.json 的 done[key] 會多記：
    cloud: [雲端路徑...]   上傳完成的
    src:   [LINE 自己留在電腦的檔案...]   全部上傳完才會刪（送資源回收筒）
"""
import os

from terabox import TeraBox, TeraBoxError, NotLoggedIn, md5_file


def enabled(cfg):
    return bool((cfg.get("terabox_cookie") or "").strip())


def local_root(cfg):
    """有設定 TeraBox 就存到暫存區（上傳後刪），沒有就照舊存在 output_dir"""
    return cfg["staging_dir"] if enabled(cfg) else cfg["output_dir"]


def to_trash(path):
    """送資源回收筒（不是永久刪除）"""
    from win32com.shell import shell, shellcon
    flags = (shellcon.FOF_ALLOWUNDO | shellcon.FOF_NOCONFIRMATION
             | shellcon.FOF_SILENT | shellcon.FOF_NOERRORUI)
    res, aborted = shell.SHFileOperation((0, shellcon.FO_DELETE, path, None, flags, None, None))
    return res == 0 and not aborted and not os.path.exists(path)


def _inside(path, root):
    try:
        return os.path.commonpath([os.path.abspath(path), os.path.abspath(root)]) == os.path.abspath(root)
    except ValueError:
        return False


def _roots(cfg):
    """暫存區，加上舊版存在 output_dir 的備份（也一起搬上雲端）"""
    return [r for r in (cfg.get("staging_dir"), cfg.get("output_dir")) if r]


def _root_of(cfg, path):
    for r in _roots(cfg):
        if _inside(path, r):
            return r
    return None


def remote_dir_for(cfg, local):
    rel = os.path.relpath(os.path.dirname(local), _root_of(cfg, local) or cfg["staging_dir"])
    parts = [p for p in rel.replace("\\", "/").split("/") if p and p != "."]
    return "/" + "/".join([cfg.get("terabox_root", "/LINE備份").strip("/")] + parts)


def _remove_empty_dirs(root):
    for d, subs, files in os.walk(root, topdown=False):
        if d != root and not os.listdir(d):
            try:
                os.rmdir(d)
            except OSError:
                pass


def upload_pending(cfg, state, log, tb=None):
    """上傳 state 裡還在暫存區的檔案。回傳 (成功數, 失敗數, 訊息)"""
    if not enabled(cfg):
        return 0, 0, ""
    staging = cfg["staging_dir"]
    todo = []
    for key, e in state.d["done"].items():
        locs = [e.get("path")] + list(e.get("more") or [])
        for p in locs:
            if p and _root_of(cfg, p) and os.path.isfile(p):
                todo.append((key, p))
    srcs_left = [k for k, e in state.d["done"].items() if e.get("src") and not e.get("src_done")]
    if not todo and not srcs_left:
        return 0, 0, ""
    try:
        tb = tb or TeraBox(cfg["terabox_cookie"], log=log)
        used, total = tb.login()
    except NotLoggedIn as ex:
        log("TeraBox 登入失效：", ex)
        return 0, len(todo), "TeraBox 登入過期，請在電腦點兩下「設定.bat」重新貼上 TeraBox 登入資料"
    except Exception as ex:
        log("連不上 TeraBox：", ex)
        return 0, len(todo), f"連不上 TeraBox：{ex}"
    log(f"== 上傳 TeraBox（{len(todo)} 個，雲端已用 {used / 1024 ** 3:.1f} / {total / 1024 ** 3:.0f} GB）==")
    ok = bad = 0
    note = ""
    office = None
    for key, p in todo:
        e = state.d["done"][key]
        try:
            info = tb.upload(p, remote_dir_for(cfg, p))
        except NotLoggedIn as ex:
            log("  TeraBox 登入過期，停止上傳：", ex)
            note = "TeraBox 登入過期，請在電腦點兩下「設定.bat」重新貼上 TeraBox 登入資料"
            bad += 1
            break
        except (TeraBoxError, OSError, Exception) as ex:
            log("  上傳失敗:", os.path.basename(p), ex)
            bad += 1
            continue
        e.setdefault("cloud", []).append(info["path"])
        e.setdefault("md5", {})[info["path"]] = md5_file(p)
        if cfg.get("make_previews", True):           # 文件類：趁還在電腦上先做好預覽，手機打開就不用等
            try:
                import previews
                _, office = previews.make_from_local(p, info["path"], staging, office, log)
            except Exception as ex:
                log("  預覽沒做成（之後打開時再轉）:", os.path.basename(p), ex)
        os.remove(p)                       # 雲端已核對大小，本機暫存刪掉
        if p == e.get("path"):
            e["path"] = ""
        else:
            e["more"] = [x for x in e.get("more") or [] if x != p]
        log("  已上傳:", info["path"])
        ok += 1
        state.save()
    # LINE 自己留下的副本：這則訊息的檔案全部上傳完、內容相同，才送資源回收筒
    if cfg.get("delete_line_copies", True):
        for key, e in state.d["done"].items():
            if not e.get("src") or e.get("src_done"):
                continue
            pending = [x for x in [e.get("path")] + list(e.get("more") or []) if x and os.path.isfile(x)]
            if pending or not e.get("cloud"):
                continue
            sums = set((e.get("md5") or {}).values())
            left = []
            for src in e["src"]:
                if not os.path.isfile(src) or _root_of(cfg, src):
                    continue
                if md5_file(src) not in sums:
                    log("  LINE 的副本和上傳的內容不同，不刪：", src)
                    continue                     # 內容不同就永遠不碰它
                if to_trash(src):
                    log("  已把 LINE 留在電腦的副本送資源回收筒：", src)
                else:
                    left.append(src)
            if left:
                e["src"] = left
            else:
                e["src_done"] = True
        state.save()
    for r in _roots(cfg):
        if os.path.isdir(r):
            _remove_empty_dirs(r)
    return ok, bad, note
