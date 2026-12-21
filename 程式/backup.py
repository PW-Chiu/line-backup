# -*- coding: utf-8 -*-
"""
LINE 自動備份：把指定聊天室的照片、檔案存到 TeraBox
    <terabox_root>/<聊天室名稱>/<年-月>/<日期>_<時間>_<檔名>
（先存到本機暫存區，上傳並核對後刪掉；沒設定 TeraBox 時照舊存在 output_dir）

用法：
    python backup.py                 依名單備份（名單在「設定.bat」的設定頁面勾選，存在 config.json 的 chats）
    python backup.py --only Keep筆記  只備份一個聊天室（測試用）
    python backup.py --dry-run       只掃描、列出會存哪些檔案，不存檔
    python backup.py --list-chats    只讀左側聊天列表（不點開任何聊天室），存到 data/chats_seen.json 給設定頁面用

執行中：動一下滑鼠或按 F12 就會立刻停止。
"""
import argparse
import csv
import datetime
import json
import os
import sys
import time
import traceback

import cloud
import config
import notifier
import screen_off
from guard import G, Aborted, is_locked, logon_ui_running
from line_core import (Logger, find_main_window, open_main_window, is_logged_in, Chat, ChatList, State,
                       safe_name, close_menus, find_save_dialog, cancel_dialog, normalize_title,
                       parse_date, close_viewers, is_expired, dismiss_alerts, EXPIRED_TEXT)
from namer import Namer

HERE = os.path.dirname(os.path.abspath(__file__))
DATA = os.path.join(HERE, "data")
LOGS = os.path.join(HERE, "logs")


AVATARS = os.path.join(DATA, "avatars")


def avatar_path(name):
    import hashlib
    return os.path.join(AVATARS, hashlib.sha1(name.encode("utf-8")).hexdigest()[:16] + ".png")


def save_avatar(name, im, log):
    """看檔 App 用的聊天室頭像（96×96 小圖，只存在這台電腦的工具資料夾）"""
    if im is None:
        return
    try:
        os.makedirs(AVATARS, exist_ok=True)
        im.save(avatar_path(name))
    except Exception as ex:
        log("  存頭像失敗：", ex)


def ext_of(fname):
    return os.path.splitext(fname or "")[1].lower().lstrip(".")


class Runner:
    def __init__(self, args):
        self.args = args
        self.cfg = config.load()
        today = datetime.date.today().isoformat()
        self.log = Logger(os.path.join(LOGS, f"{today}.log"))
        self.debug_dir = os.path.join(LOGS, "debug")
        os.makedirs(self.debug_dir, exist_ok=True)
        self.state = State(os.path.join(DATA, "state.json"))
        self.results = []      # [{'name','new','fail','skip','note'}]
        self.saved = []        # [(key, path, prefix)]
        self.chats_seen = []
        self.opened_line = False
        self.not_logged_in = False
        self.win = None
        self.uploaded = self.upload_failed = 0

    # ---------------- 準備

    def notify(self, title, body, important=False):
        if not self.args.no_notify:
            notifier.notify(self.cfg, title, body, important)

    def preflight(self):
        if is_locked() or logon_ui_running():
            raise Aborted("螢幕鎖定中，這次跳過")
        try:                                     # 動到滑鼠鍵盤之前先看螢幕是不是黑的，做完再關回去
            self.was_dark = screen_off.is_dark()
        except Exception:
            self.was_dark = None
        if self.was_dark:
            self.log("開始前螢幕是黑的（" + ("關閉" if self.was_dark == "off" else "全黑畫面") + "），做完會再關掉")
        win, self.opened_line = open_main_window(log=self.log)
        if not win:
            self.not_logged_in = True
            raise Aborted("找不到電腦版 LINE（打不開，或已登出）")
        try:
            if win.is_minimized():
                win.restore()
                time.sleep(1)
        except Exception:
            pass
        if not is_logged_in(win):
            self.not_logged_in = True
            raise Aborted("LINE 還沒登入")
        win.set_focus()
        time.sleep(0.8)
        self.win = win
        G.reset()

    def settings(self):
        chats = list(self.cfg.get("chats") or [])
        kinds = list(self.cfg.get("exclude_kinds") or [])
        exts = list(self.cfg.get("exclude_exts") or [])
        if self.args.only:
            chats = [self.args.only]
        return chats, set(kinds), set(exts)

    # ---------------- 聊天列表

    def read_chat_list(self):
        cl = ChatList(self.win, self.log)
        self.chats_seen = cl.read_all()
        os.makedirs(DATA, exist_ok=True)
        with open(os.path.join(DATA, "chats_seen.json"), "w", encoding="utf-8") as f:
            json.dump(self.chats_seen, f, ensure_ascii=False, indent=1)
        self.log(f"聊天列表共 {len(self.chats_seen)} 個")
        self.announce_new_chats()
        return self.chats_seen

    def announce_new_chats(self):
        """聊天列表裡出現以前沒看過的聊天室，就通知手機（第一次只記下來，不通知）"""
        known_file = os.path.join(DATA, "chats_known.json")
        names = [c["name"] for c in self.chats_seen if c.get("name")]
        if not names:
            return
        try:
            with open(known_file, encoding="utf-8") as f:
                known = set(json.load(f))
            first = False
        except (OSError, ValueError):
            known, first = set(), True
        picked = set(self.cfg.get("chats") or [])
        new = [n for n in names if n not in known and n not in picked]
        with open(known_file, "w", encoding="utf-8") as f:
            json.dump(sorted(known | set(names)), f, ensure_ascii=False, indent=1)
        if first or not new or self.args.dry_run:
            return
        self.log("發現新聊天室：", "、".join(new))
        body = ("聊天列表多了 " + str(len(new)) + " 個聊天室：\n" + "\n".join(new[:10])
                + (f"\n……還有 {len(new) - 10} 個" if len(new) > 10 else "")
                + "\n要備份的話，在電腦點兩下「設定.bat」把它勾起來。")
        self.notify("LINE 備份：發現新聊天室", body)

    def open_chat(self, name):
        """打開聊天室並核對標題；回傳 Chat 或 None"""
        chat = Chat(self.win, self.log)
        if chat.header_title() == name:
            return chat
        cl = ChatList(self.win, self.log)
        if not cl.open(name):
            return None
        save_avatar(safe_name(name, 80), cl.avatar, self.log)
        G.sleep(1.0)
        chat = Chat(self.win, self.log)
        got = chat.header_title()
        if got != name:
            self.log("  打開的聊天室標題不符：", repr(got))
            return None
        return chat

    # ---------------- 備份一個聊天室

    def backup_chat(self, name, kinds, exts):
        res = {"name": name, "new": 0, "fail": 0, "skip": 0, "expired": 0, "note": ""}
        self.results.append(res)
        self.log(f"== {name} ==")
        leftover = find_save_dialog()
        if leftover:
            cancel_dialog(leftover)
        close_menus()
        dismiss_alerts(self.log)
        try:
            Chat(self.win, self.log).exit_select_mode()
        except Exception:
            pass
        chat = self.open_chat(name)
        if chat is None:
            res["note"] = "找不到或打不開"
            self.log("  找不到這個聊天室，略過")
            return
        cs = self.state.chat(name)
        stop_before = cs.get("last_date")
        if not stop_before:
            stop_before = (datetime.date.today()
                           - datetime.timedelta(days=int(self.cfg.get("first_run_days") or 60))).isoformat()
        self.log("  掃描到", stop_before, "為止…")
        seq = chat.scan(stop_before=stop_before)
        media = [m for m in chat.media_in(seq) if m[4] and m[4] >= stop_before]
        self.log(f"  共 {len(seq)} 則，範圍內照片/檔案 {len(media)} 則")

        occ = {}
        keyed = []
        for m in media:
            k0 = (m[4], m[5])
            occ[k0] = occ.get(k0, 0) + 1
            keyed.append((m, occ[k0]))

        out_root = cloud.local_root(self.cfg)
        chat_dir = os.path.join(out_root, safe_name(name, 80))
        retry_dates = []
        max_att = int(self.cfg.get("max_attempts") or 3)
        for (t, kind, fname, hhmm, date, raw), n in reversed(keyed):
            key = State.key(name, date, raw) + ("" if n == 1 else f"#{n}")
            if self.state.has(key):
                res["skip"] += 1
                continue
            if kind in kinds or (fname and ext_of(fname) in exts):
                continue
            if self.state.gave_up(key, max_att) or key in self.state.d.get("expired", {}):
                res["skip"] += 1
                continue
            if is_expired(raw):
                self.log(f"- [{date} {hhmm}] {kind} {fname or '(無檔名)'}：已過期，LINE 已經下載不到，略過")
                self.mark_expired(key, res)
                continue
            G.check()
            close_viewers()
            dismiss_alerts(self.log)
            if chat.header_title() != name:
                res["note"] = "聊天室被切換，中途停止"
                self.log("  聊天室被關掉或切換了，停止這個聊天室")
                retry_dates.append(date)
                break
            self.log(f"- [{date} {hhmm}] {kind} {fname or '(無檔名)'}")
            if self.args.dry_run:
                continue
            prefix = f"{date}_{hhmm or '0000'}_"
            target = os.path.join(chat_dir, date[:7])
            try:
                paths, reason = chat.save_item(seq, t, kind, fname, date, target, prefix,
                                               self.cfg["download_dir"], debug_dir=self.debug_dir)
            except Aborted:
                raise
            except Exception:
                self.log("  錯誤:\n" + traceback.format_exc())
                paths, reason = [], "程式錯誤"
            fresh = self.drop_uploaded(key, paths)
            if paths and not fresh and not reason:         # 補存相簿，但全部都早就上傳過了
                self.state.d["done"][key].pop("partial", None)
                self.state.d["failed"].pop(key, None)
            elif fresh:
                paths = fresh
                for i, path in enumerate(paths):
                    self.log("  已存:", os.path.relpath(path, out_root))
                    self.saved.append((key, path, prefix))
                self.state.add(key, paths[0])
                if len(paths) > 1:
                    self.state.d["done"][key].setdefault("more", []).extend(paths[1:])
                if chat.line_srcs:
                    self.state.d["done"][key]["src"] = list(dict.fromkeys(chat.line_srcs))
                res["new"] += len(paths)
                if reason:                                 # 相簿少了幾張：記下來，下次再補
                    self.log("  沒存完整:", reason)
                    tries = self.state.d.setdefault("partial_tries", {})
                    tries[key] = tries.get(key, 0) + 1
                    self.state.d["done"][key]["partial"] = True
                    self.state.fail(key, reason)
                    self.state.d["failed"][key]["count"] = tries[key]
                    res["fail"] += 1
                    if not self.state.gave_up(key, max_att):
                        retry_dates.append(date)
            elif any(w in " ".join(dismiss_alerts(self.log)) for w in EXPIRED_TEXT):
                close_menus()
                self.log("  LINE 說這個檔案已過期，下載不到，略過")
                self.mark_expired(key, res)
            else:
                self.log("  失敗:", reason)
                self.state.fail(key, reason)
                res["fail"] += 1
                if not self.state.gave_up(key, max_att):
                    retry_dates.append(date)
            self.state.save()

        if not self.args.dry_run:
            dates = [d for d in (parse_date(x) for x in seq) if d]
            newest = max(dates + [stop_before])
            cs["last_date"] = min(retry_dates) if retry_dates else newest
            cs["last_run"] = datetime.datetime.now().isoformat(timespec="seconds")
            self.state.save()

    def drop_uploaded(self, key, paths):
        """補存相簿時，上次已經上傳過的那幾張不要再傳一次"""
        have = self.state.uploaded_md5(key)
        out = []
        for p in paths:
            if have and cloud.md5_file(p) in have:
                os.remove(p)
                self.log("  上次已經上傳過，不重複:", os.path.basename(p))
            else:
                out.append(p)
        return out

    def mark_expired(self, key, res):
        """已過期的不算失敗、也不再重試"""
        self.state.d.setdefault("expired", {})[key] = datetime.datetime.now().isoformat(timespec="seconds")
        self.state.d["failed"].pop(key, None)
        res["expired"] += 1

    # ---------------- 收尾

    def rename_photos(self):
        namer = Namer(self.cfg, self.log)
        if not namer.enabled or not self.saved:
            return
        self.log("== 照片命名（Gemini）==")
        for key, path, prefix in self.saved:
            new = namer.rename(path, prefix)
            if new != path:
                self.log("  ", os.path.basename(path), "→", os.path.basename(new))
                self.state.replace_path(key, path, new)
        self.state.save()

    def upload(self):
        if self.args.dry_run or not cloud.enabled(self.cfg):
            return ""
        ok, bad, note = cloud.upload_pending(self.cfg, self.state, self.log)
        self.uploaded, self.upload_failed = ok, bad
        if bad:
            note = note or f"有 {bad} 個檔案還沒上傳成功，先留在暫存區，下次會再傳"
        return note

    def write_summary(self, note=""):
        total = sum(r["new"] for r in self.results)
        fails = sum(r["fail"] for r in self.results)
        now = datetime.datetime.now().isoformat(timespec="seconds")
        os.makedirs(DATA, exist_ok=True)
        path = os.path.join(DATA, "總表.csv")
        first = not os.path.exists(path)
        with open(path, "a", encoding="utf-8-sig", newline="") as f:
            w = csv.writer(f)
            if first:
                w.writerow(["時間", "聊天室", "新增", "失敗", "已存過或略過", "備註"])
            for r in self.results:
                note2 = r["note"] + (f"（已過期 {r['expired']} 個）" if r.get("expired") else "")
                w.writerow([now, r["name"], r["new"], r["fail"], r["skip"], note2])
            if note:
                w.writerow([now, "(整體)", total, fails, "", note])
        return total, fails, now

    def finish(self, note=""):
        total, fails, now = self.write_summary(note)
        lines = [f"{r['name']}：+{r['new']}" + (f"（失敗 {r['fail']}）" if r["fail"] else "")
                 + (f"（已過期 {r['expired']}）" if r.get("expired") else "")
                 for r in self.results if r["new"] or r["fail"]]
        body = (f"這次新增 {total} 個檔案" + (f"，失敗 {fails} 個" if fails else "")
                + (f"，已上傳 TeraBox {self.uploaded} 個" if self.uploaded else "")
                + ("\n" + "\n".join(lines[:8]) if lines else "") + (f"\n{note}" if note else ""))
        self.log("== 完成 ==\n" + body)
        if not self.args.dry_run:
            self.notify("LINE 備份" + ("（中止）" if note else "完成"), body, important=bool(note))

    # ---------------- 主流程

    def put_back(self):
        """視窗是我們叫出來的，用完把視窗關掉（LINE 縮回右下角，不登出）"""
        if self.opened_line:
            self.opened_line = False
            try:
                w = getattr(self, "win", None) or find_main_window()
                if w:
                    import win32con, win32gui          # 跟按視窗右上角 X 一樣：LINE 縮回右下角，不會結束
                    win32gui.PostMessage(w.handle, win32con.WM_CLOSE, 0, 0)
                    self.log("LINE 視窗已關掉")
            except Exception:
                pass

    def run(self):
        try:
            return self._run()
        finally:
            self.put_back()
            self.dark_again()

    def dark_again(self):
        """開始前螢幕是黑的，LINE 操作做完就關回去；你動了滑鼠中止的話就不關（你人在電腦前）"""
        if not getattr(self, "was_dark", None) or getattr(self, "user_aborted", False) or getattr(self, "darkened", False):
            return
        if self.cfg.get("restore_dark", True) is False:
            return
        self.darkened = True
        try:
            time.sleep(1)
            screen_off.turn_off()
            self.log("已把螢幕關回去")
        except Exception as ex:
            self.log("關螢幕失敗：", ex)

    def _run(self):
        a = self.args
        if self.cfg.get("enabled") is False:
            self.log("這個工具已停用，不備份也不上傳。要用請打開「設定.bat」→「操作」→「重新啟用」。")
            return 0
        self.log("==== LINE 備份開始" + ("（只掃描）" if a.dry_run else "") + " ====")
        self.log("執行中動一下滑鼠或按 F12 就會停止")
        try:
            if a.upload_only:
                note = self.upload()
                self.log("== 上傳完成 ==", f"成功 {self.uploaded}，失敗 {self.upload_failed}", note)
                return 0 if not self.upload_failed else 1
            self.preflight()
            if a.list_chats:
                self.read_chat_list()
                for c in self.chats_seen:
                    self.log(f"  [{c['kind']}] {c['name']}")
                self.put_back()
                return 0
            chats, kinds, exts = self.settings()
            if not chats:
                self.log("名單是空的，沒有要備份的聊天室")
                return 0
            if not a.only:
                self.read_chat_list()            # 順便更新設定頁面的聊天室清單，也才知道有沒有新的聊天室
            for name in chats:
                G.check()
                self.win.set_focus()
                self.backup_chat(normalize_title(name), kinds, exts)
            self.state.save()
            self.put_back()
            self.dark_again()                    # 改名、上傳不碰畫面，先把螢幕關回去
            if not a.dry_run and not a.no_rename:
                self.rename_photos()
            self.finish(note=self.upload())
            return 0
        except Aborted as ex:
            self.log("中止：", ex)
            G.enabled = False
            close_menus()
            self.state.save()
            self.user_aborted = "滑鼠" in str(ex) or "F12" in str(ex)
            self.put_back()
            self.dark_again()
            up = ""
            try:
                up = self.upload()           # 上傳不碰 LINE 畫面，中止後照樣把已存的傳上去
            except Exception:
                self.log("上傳錯誤:\n" + traceback.format_exc())
            if self.not_logged_in:
                self.log("今天沒備份到：LINE 沒登入（不發通知）")
                with open(os.path.join(DATA, "沒備份到.txt"), "a", encoding="utf-8") as f:
                    f.write(time.strftime("%Y-%m-%d %H:%M") + f"  {ex}\n")
            elif a.quiet_abort:
                self.log("（閒置模式：不發中止通知，下次閒置時接著做）")
            elif self.results or "鎖定" not in str(ex):
                self.finish(note=f"已中止：{ex}" + (f"；{up}" if up else ""))
            else:
                self.notify("LINE 備份跳過", str(ex), important=True)
            return 2
        except Exception:
            self.log("發生錯誤:\n" + traceback.format_exc())
            self.state.save()
            self.notify("LINE 備份發生錯誤", "請看 logs 資料夾裡今天的紀錄", important=True)
            return 1


def main():
    p = argparse.ArgumentParser(description="LINE 自動備份")
    p.add_argument("--only", help="只備份這個聊天室（測試用）")
    p.add_argument("--dry-run", action="store_true", help="只掃描，不存檔")
    p.add_argument("--list-chats", action="store_true", help="只讀聊天列表")
    p.add_argument("--no-rename", action="store_true", help="不用 Gemini 改名")
    p.add_argument("--no-notify", action="store_true", help="不發通知")
    p.add_argument("--quiet-abort", action="store_true", help="被滑鼠中止時不發通知（閒置自動備份用）")
    p.add_argument("--upload-only", action="store_true", help="不開 LINE，只把還在電腦上的備份傳到 TeraBox")
    args = p.parse_args()
    try:
        sys.stdout.reconfigure(encoding="utf-8")
    except Exception:
        pass
    sys.exit(Runner(args).run())


if __name__ == "__main__":
    main()
