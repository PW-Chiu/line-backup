import subprocess
# -*- coding: utf-8 -*-
"""
LINE 備份工具 - 核心操作（電腦版 LINE 自動化）

安全規則：
- 右鍵選單只會點名稱「完全等於」另存新檔的按鈕
- 不在訊息輸入框輸入任何文字、不按傳送；唯一會填文字的地方是左上角「搜尋聊天和訊息」和存檔對話框
- 只在指定的聊天室動作；打開聊天室後一定先核對標題
- 所有滑鼠動作經過 guard.G：動到滑鼠、按 F12 或螢幕鎖定就立刻中止
"""
import os
import re
import time
import json
import datetime
import shutil

from pywinauto import Desktop, keyboard, findwindows
from PIL import ImageGrab
import psutil

from guard import G, Aborted

SAVE_AS = "另存新檔"
OPEN_FOLDER = "開啟資料夾"
MEDIA_KINDS = {"照片": "照片", "檔案": "檔案", "影片": "影片",
               "Photo": "照片", "Photos": "照片", "File": "檔案", "Video": "影片"}

DATE_PATTERNS = [
    re.compile(r"^(\d{4})年(\d{1,2})月(\d{1,2})日"),          # 2026年12月18日 / 2026年12月18日(四)
    re.compile(r"^(\d{4})[/.\-](\d{1,2})[/.\-](\d{1,2})"),     # 2026/12/18、2026.12.18
]
EN_DATE = re.compile(r"^(?:[A-Za-z]{3},\s*)?([A-Za-z]{3})\s+(\d{1,2}),\s*(\d{4})$")  # Dec 18, 2026 / Fri, Dec 18, 2026
EN_MONTHS = {m: i + 1 for i, m in enumerate(
    ["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"])}
TIME_RE = re.compile(r"(上午|下午)\s*(\d{1,2}):(\d{2})\s*$")
TIME_ONLY = re.compile(r"^\s*((上午|下午)\s*\d{1,2}:\d{2}|\d{1,2}:\d{2}(\s*[AaPp][Mm])?)\s*$")
STATUS_WORDS = ("已過期", "已讀", "未讀")
TIME_EN = re.compile(r"(\d{1,2}):(\d{2})\s*(AM|PM)\s*$", re.I)
TIME_24 = re.compile(r"(?<![\d:])(\d{1,2}):(\d{2})\s*$")
GROUP_COUNT_RE = re.compile(r"\s*[\(（]\s*[\d,]+\s*[\)）]\s*$")
MAX_PATH = 240


class Logger:
    def __init__(self, path):
        os.makedirs(os.path.dirname(path), exist_ok=True)
        self.f = open(path, "a", encoding="utf-8")

    def __call__(self, *a):
        s = datetime.datetime.now().strftime("%H:%M:%S ") + " ".join(str(x) for x in a)
        try:
            print(s)
        except UnicodeEncodeError:
            print(s.encode("ascii", "replace").decode())
        self.f.write(s + "\n")
        self.f.flush()


# ---------------------------------------------------------------- 視窗

def line_pids():
    pids = set()
    for p in psutil.process_iter(["name"]):
        try:
            if (p.info["name"] or "").lower() == "line.exe":
                pids.add(p.pid)
        except Exception:
            pass
    return pids


def find_main_window():
    pids = line_pids()
    for w in Desktop(backend="uia").windows():
        try:
            if w.process_id() in pids and w.window_text() == "LINE" \
                    and w.element_info.class_name != "LcContextMenu":
                return w
        except Exception:
            pass
    return None


LAUNCHER = os.path.join(os.environ.get("LOCALAPPDATA", ""), "LINE", "bin", "LineLauncher.exe")


def open_main_window(timeout=90, log=print):
    """LINE 視窗被關掉（縮到右下角）或 LINE 根本沒開時，用 LINE 自己的啟動程式把視窗叫出來。
    回傳 (視窗, 是不是我們叫出來的)"""
    win = find_main_window()
    if win:
        return win, False
    if not os.path.exists(LAUNCHER):
        return None, False
    log("LINE 視窗沒開，" + ("把它叫出來" if line_pids() else "啟動 LINE"))
    subprocess.Popen([LAUNCHER], close_fds=True)
    end = time.time() + timeout
    while time.time() < end:
        time.sleep(2)
        win = find_main_window()
        if win and is_logged_in(win):
            return win, True
    return find_main_window(), True


def is_logged_in(win):
    """登入後主視窗左側有「搜尋聊天和訊息」與聊天列表"""
    try:
        for e in win.descendants(control_type="Edit"):
            if (e.element_info.name or "") == "搜尋聊天和訊息":
                return True
    except Exception:
        pass
    return False


def context_menus():
    pids = line_pids()
    res = []
    for w in Desktop(backend="uia").windows():
        try:
            if w.process_id() in pids and w.element_info.class_name == "LcContextMenu":
                res.append(w)
        except Exception:
            pass
    return res


def viewer_pids():
    pids = set()
    for p in psutil.process_iter(["name"]):
        try:
            if (p.info["name"] or "").lower() == "linemediaplayer.exe":
                pids.add(p.pid)
        except Exception:
            pass
    return pids


def _dialog_handles():
    hs = set()
    for pid in line_pids() | viewer_pids():
        for kw in ({"title": SAVE_AS}, {"class_name": "#32770"}):
            try:
                hs.update(findwindows.find_windows(process=pid, **kw))
            except Exception:
                pass
    return hs


def find_save_dialog(exclude=()):
    """LINE 開出來的存檔對話框；exclude 是觸發前就已經存在的對話框（避免找錯）"""
    hs = _dialog_handles() - set(exclude)
    # 標題剛好是「另存新檔」的優先
    ranked = []
    for h in hs:
        try:
            w = Desktop(backend="uia").window(handle=h).wrapper_object()
            if w.is_visible():
                ranked.append((0 if w.window_text() == SAVE_AS else 1, w))
        except Exception:
            pass
    ranked.sort(key=lambda x: x[0])
    return ranked[0][1] if ranked else None


ALERT_OK = ("確定", "OK", "確認")
EXPIRED_TEXT = ("儲存期限", "已過期", "無法讀取")


def line_alerts():
    """LINE 跳出的提示視窗（AlertWindow）：[(wrapper, 文字)]"""
    out = []
    for pid in line_pids():
        try:
            hs = findwindows.find_windows(process=pid)
        except Exception:
            continue
        for h in hs:
            try:
                w = Desktop(backend="uia").window(handle=h).wrapper_object()
                if w.element_info.class_name != "AlertWindow" or not w.is_visible():
                    continue
                text = " ".join(t for t in (d.window_text() for d in w.descendants()) if t)
                out.append((w, text))
            except Exception:
                pass
    return out


def dismiss_alerts(log=None):
    """只關「只有一個『確定』按鈕」的提示（例如：因儲存期限已過，無法讀取檔案）。回傳提示文字列表"""
    seen = []
    for w, text in line_alerts():
        btns = [b for b in w.descendants(control_type="Button")]
        ok = [b for b in btns if b.window_text().strip() in ALERT_OK]
        if len(btns) != 1 or len(ok) != 1:
            if log:
                log("  LINE 有提示視窗但不是單一「確定」，不碰它：", text)
            continue
        r = ok[0].rectangle()
        G.click((r.left + r.right) // 2, (r.top + r.bottom) // 2)
        G.sleep(0.8)
        if log:
            log("  關掉 LINE 提示：", text)
        seen.append(text)
    return seen


def line_windows_desc():
    out = []
    for pid in line_pids():
        try:
            for h in findwindows.find_windows(process=pid):
                try:
                    w = Desktop(backend="uia").window(handle=h).wrapper_object()
                    if w.is_visible():
                        out.append(f"{w.window_text()!r}/{w.element_info.class_name}")
                except Exception:
                    pass
        except Exception:
            pass
    return out


# ---------------------------------------------------------------- 解析

def safe_name(s, maxlen=150):
    s = re.sub(r'[\\/:*?"<>|\r\n\t]+', "_", s).strip().strip(".")
    return s[:maxlen] or "file"


def fit_path(folder, filename):
    """整條路徑超過上限時，截短檔名（保留副檔名）"""
    room = MAX_PATH - len(folder) - 1
    if len(filename) <= room:
        return os.path.join(folder, filename)
    base, ext = os.path.splitext(filename)
    keep = max(8, room - len(ext))
    return os.path.join(folder, base[:keep] + ext)


def parse_date(name):
    s = (name or "").strip()
    for rx in DATE_PATTERNS:
        m = rx.match(s)
        if m:
            y, mo, d = int(m.group(1)), int(m.group(2)), int(m.group(3))
            rest = s[m.end():].strip()
            # 只接受「整段就是日期」（可帶星期），避免把訊息內容誤判成分隔線
            if rest and not re.fullmatch(r"[\(（][^\)）]{1,4}[\)）]", rest):
                return None
            return f"{y:04d}-{mo:02d}-{d:02d}"
    m = EN_DATE.match(s)
    if m and m.group(1).lower()[:3] in EN_MONTHS:
        return f"{int(m.group(3)):04d}-{EN_MONTHS[m.group(1).lower()[:3]]:02d}-{int(m.group(2)):02d}"
    return None


def parse_time(name):
    s = name or ""
    m = TIME_RE.search(s)
    if m:
        ap, h, mi = m.group(1), int(m.group(2)), int(m.group(3))
        if ap == "下午" and h != 12:
            h += 12
        if ap == "上午" and h == 12:
            h = 0
        return f"{h:02d}{mi:02d}"
    m = TIME_EN.search(s)
    if m:
        h, mi, ap = int(m.group(1)), int(m.group(2)), m.group(3).upper()
        if ap == "PM" and h != 12:
            h += 12
        if ap == "AM" and h == 12:
            h = 0
        return f"{h:02d}{mi:02d}"
    m = TIME_24.search(s)
    if m:
        return f"{int(m.group(1)):02d}{int(m.group(2)):02d}"
    return None


def parse_item(name):
    """'檔案, a.pptx, 下午 1:23' -> ('檔案', 'a.pptx', '1323')；照片可能沒有檔名。
    別人傳的訊息前面可能多了發言人名字：'王小明, 照片, 下午 1:23'"""
    parts = [p.strip() for p in (name or "").split(", ")]
    if len(parts) < 2:
        return None
    k = None
    for i in (0, 1):
        if i < len(parts) and parts[i] in MEDIA_KINDS:
            k = i
            break
    if k is None:
        return None
    if k == 1 and len(parts) < 3:
        return None
    kind = MEDIA_KINDS[parts[k]]
    rest = [p for p in parts[k + 1:] if p not in STATUS_WORDS]
    # 時間那一段後面可能還有別的（例如已讀），所以找「整段就是時間」的那一個
    ti = next((i for i in range(len(rest) - 1, -1, -1) if parse_time(rest[i]) and TIME_ONLY.match(rest[i])), None)
    if ti is None:
        t = parse_time(name)
        fname = ", ".join(rest[:-1]) if len(rest) >= 2 else ""
    else:
        t = parse_time(rest[ti])
        fname = ", ".join(rest[:ti])
    return kind, fname, t


def is_expired(name):
    """訊息上標著「已過期」：檔案已經下載不到了"""
    return "已過期" in [p.strip() for p in (name or "").split(", ")]


def normalize_title(t):
    """群組標題可能帶人數，例如「高雄仲恒群(19)」"""
    return GROUP_COUNT_RE.sub("", (t or "").strip())


def parse_chat_entry(name):
    """左側聊天列表的一項：'高雄仲恒群, 19人, 67, OK, 2026年12月18日' -> {'name','kind'}"""
    parts = [p.strip() for p in (name or "").split(", ")]
    if not parts or not parts[0]:
        return None
    kind = "其他"
    if len(parts) > 1 and re.fullmatch(r"[\d,]+人", parts[1]):
        kind = "群組"
    elif len(parts) > 2 and re.fullmatch(r"[\d,]+", parts[1]) and re.fullmatch(r"[\d,]+\+?", parts[2]):
        kind = "社群"
    return {"name": parts[0], "kind": kind}


# ---------------------------------------------------------------- 左側聊天列表

def grab_avatar(rect):
    """從聊天列表的一列截出左邊的頭像（只讀螢幕，不點任何東西）。找不到回傳 None"""
    try:
        h = rect.bottom - rect.top
        im = ImageGrab.grab(bbox=(rect.left, rect.top, rect.left + h, rect.bottom), all_screens=True).convert("RGB")
        w, hh = im.size
        bg = im.getpixel((1, hh // 2))
        px = im.load()

        def differs(x, y):
            p = px[x, y]
            return sum(abs(p[i] - bg[i]) for i in range(3)) > 40
        xs, ys = [], []
        for y in range(0, hh, 2):
            for x in range(0, w, 2):
                if differs(x, y):
                    xs.append(x)
                    ys.append(y)
        if not xs:
            return None
        l, r, t, b = min(xs), max(xs), min(ys), max(ys)
        bw, bh = r - l, b - t
        if bw < h * 0.35 or bh < h * 0.35 or abs(bw - bh) > max(bw, bh) * 0.25:
            return None                       # 不像一個方方正正的頭像
        side = max(bw, bh)
        cx, cy = (l + r) // 2, (t + b) // 2
        box = (max(0, cx - side // 2), max(0, cy - side // 2), min(w, cx + side // 2 + 1), min(hh, cy + side // 2 + 1))
        return trim_avatar(im.crop(box)).resize((96, 96))
    except Exception:
        return None


def trim_avatar(im, rounds=3):
    """再切一次：用角落的顏色當背景，只留中間圓形的頭像（去掉選取列的底色、細分隔線）"""
    im = im.convert("RGB")
    for _ in range(rounds):
        w, h = im.size
        bg = im.getpixel((2, 2))
        px = im.load()
        cols, rows = [0] * w, [0] * h
        for y in range(h):
            for x in range(w):
                p = px[x, y]
                if sum(abs(p[i] - bg[i]) for i in range(3)) > 30:
                    cols[x] += 1
                    rows[y] += 1
        xs = [x for x in range(w) if 0.08 * h < cols[x] < 0.9 * h or (cols[x] >= 0.9 * h and 0.1 * w < x < 0.9 * w)]
        ys = [y for y in range(h) if 0.08 * w < rows[y] < 0.9 * w or (rows[y] >= 0.9 * w and 0.1 * h < y < 0.9 * h)]
        if not xs or not ys:
            return im
        l, r, t, b = min(xs), max(xs) + 1, min(ys), max(ys) + 1
        side = max(r - l, b - t)
        if side < min(w, h) * 0.3 or side >= min(w, h) - 2:
            return im                              # 已經切好了（或找不到）
        cx, cy = (l + r) / 2, (t + b) / 2
        im = im.crop((int(max(0, cx - side / 2)), int(max(0, cy - side / 2)),
                      int(min(w, cx + side / 2)), int(min(h, cy + side / 2))))
    return im


class ChatList:
    def __init__(self, win, log):
        self.win = win
        self.log = log
        self.avatar = None                    # 最後一次點的聊天室頭像（PIL 圖）

    def _panel_list(self):
        """左側 MainChatPanel 裡的 List"""
        best = None
        for l in self.win.descendants(control_type="List"):
            try:
                if l.element_info.class_name != "LcListView":
                    continue
                r = l.rectangle()
                if best is None or r.left < best.rectangle().left:
                    best = l
            except Exception:
                pass
        return best

    def search_box(self):
        for e in self.win.descendants(control_type="Edit"):
            try:
                if (e.element_info.name or "") == "搜尋聊天和訊息" \
                        and e.element_info.class_name == "LcTextField":
                    return e
            except Exception:
                pass
        return None

    def _entries(self, lst):
        out = []
        for b in lst.children():
            try:
                nm = b.element_info.name or ""
                p = parse_chat_entry(nm)
                if p:
                    out.append((p, b))
            except Exception:
                pass
        return out

    def _scroll(self, lst, n):
        r = lst.rectangle()
        G.scroll((r.left + r.right) // 2, (r.top + r.bottom) // 2, n)
        G.sleep(0.35)

    def read_all(self, max_steps=80):
        """讀出整個聊天列表（只捲動，不點任何聊天室）"""
        lst = self._panel_list()
        if lst is None:
            return []
        for _ in range(20):
            before = [p["name"] for p, _ in self._entries(lst)][:3]
            self._scroll(lst, 15)
            if [p["name"] for p, _ in self._entries(lst)][:3] == before:
                break
        seen = {}
        same = 0
        for _ in range(max_steps):
            n0 = len(seen)
            for p, _b in self._entries(lst):
                seen.setdefault(p["name"], p)
            if len(seen) == n0:
                same += 1
                if same >= 2:
                    break
            else:
                same = 0
            self._scroll(lst, -10)
        return list(seen.values())

    def _click_visible(self, lst, name):
        lr = lst.rectangle()
        for p, b in self._entries(lst):
            if p["name"] != name:
                continue
            r = b.rectangle()
            cy = (r.top + r.bottom) // 2
            if lr.top + 10 < cy < lr.bottom - 10:
                self.avatar = grab_avatar(r)
                cx = (r.left + r.right) // 2
                G.move(cx - 5, cy)
                G.sleep(0.15)
                G.click(cx, cy)
                G.sleep(1.2)
                return True
            return "offscreen"
        return False

    def open_from_list(self, name, max_steps=80):
        lst = self._panel_list()
        if lst is None:
            return False
        for _ in range(20):
            before = [p["name"] for p, _ in self._entries(lst)][:3]
            self._scroll(lst, 15)
            if [p["name"] for p, _ in self._entries(lst)][:3] == before:
                break
        last = None
        for _ in range(max_steps):
            res = self._click_visible(lst, name)
            if res is True:
                return True
            names = tuple(p["name"] for p, _ in self._entries(lst))
            if res is False and names == last:
                return False
            last = names
            self._scroll(lst, -3)
        return False

    def open_by_search(self, name):
        box = self.search_box()
        if box is None:
            return False
        try:
            box.set_edit_text(name)
        except Exception as ex:
            self.log("  無法使用搜尋框:", ex)
            return False
        G.sleep(1.5)
        ok = False
        try:
            lst = self._panel_list()
            if lst is not None:
                for _ in range(6):
                    res = self._click_visible(lst, name)
                    if res is True:
                        ok = True
                        break
                    if res == "offscreen":
                        self._scroll(lst, -2)
                    else:
                        break
        finally:
            try:
                box = self.search_box()
                if box is not None:
                    box.set_edit_text("")
            except Exception:
                pass
        return ok

    def open(self, name):
        if self.open_from_list(name):
            return True
        self.log("  聊天列表找不到，改用搜尋")
        return self.open_by_search(name)


# ---------------------------------------------------------------- 聊天室

class Chat:
    """目前開著的聊天室"""

    def __init__(self, win, log):
        self.win = win
        self.log = log
        self.debug_dir = None
        self.extra = []
        self.album_item = None
        self.menu_xy = None
        self.line_srcs = []
        lists = [l for l in win.descendants(control_type="List")
                 if l.element_info.class_name == "LcListView"]
        self.list = max(lists, key=lambda l: l.rectangle().left)

    def header_title(self):
        lr = self.list.rectangle()
        best = None
        for b in self.win.descendants(control_type="Button"):
            try:
                r = b.rectangle()
                if r.left >= lr.left - 5 and r.bottom <= lr.top + 5 and r.top >= lr.top - 110:
                    t = b.window_text()
                    if t and t not in ("搜尋聊天", "其他功能", "以個別視窗開啟", "聊天室排序", "收起聊天視窗"):
                        if best is None or r.left < best[0]:
                            best = (r.left, t)
            except Exception:
                pass
        return normalize_title(best[1]) if best else None

    def lrect(self):
        return self.list.rectangle()

    def snapshot(self):
        """目前列表裡的訊息：[(name, wrapper)]（LINE 會只保留附近的訊息，所以每次重新讀）"""
        out = []
        for it in self.list.children():
            try:
                out.append(((it.element_info.name or "").strip(), it))
            except Exception:
                pass
        return out

    def _scroll(self, n):
        lr = self.lrect()
        G.scroll((lr.left + lr.right) // 2, (lr.top + lr.bottom) // 2, n)
        G.sleep(0.35)

    def scroll_to_bottom(self):
        last = None
        for _ in range(30):
            self._scroll(-15)
            names = tuple(n for n, _ in self.snapshot())
            if names == last:
                break
            last = names
        G.sleep(0.5)

    @staticmethod
    def _merge(seq, snap):
        """把往上捲看到的新片段 snap 接到 seq 前面"""
        if not seq:
            return list(snap)
        best = 0
        for k in range(min(len(snap), len(seq)), 0, -1):
            if snap[-k:] == seq[:k]:
                best = k
                break
        if best == 0:
            if all(n in seq for n in snap):
                return seq
            return snap + seq
        return snap[:-best] + seq

    @staticmethod
    def oldest_date(seq):
        for nm in seq:
            d = parse_date(nm)
            if d:
                return d
        return None

    def scan(self, stop_before=None, max_steps=400):
        """從最下面往上捲，得到聊天室的訊息順序（名稱列表）。
        stop_before='2026-12-10'：看到比這天更早的日期分隔線就停（增量備份）"""
        self.scroll_to_bottom()
        seq = []
        same = 0
        reached_top = False
        for _ in range(max_steps):
            snap = [n for n, _ in self.snapshot()]
            before = len(seq)
            seq = self._merge(seq, snap)
            if stop_before:
                od = self.oldest_date(seq)
                if od and od < stop_before:
                    break
            if len(seq) == before:
                same += 1
                if same >= 3:
                    reached_top = True
                    break
            else:
                same = 0
            self._scroll(5)
        self.reached_top = reached_top
        return seq

    @staticmethod
    def media_in(seq):
        """[(seq_index, kind, fname, time, date, raw)]"""
        out = []
        cur_date = None
        for i, nm in enumerate(seq):
            d = parse_date(nm)
            if d:
                cur_date = d
                continue
            p = parse_item(nm)
            if p:
                out.append((i, p[0], p[1], p[2], cur_date, nm))
        return out

    @staticmethod
    def _align(seq, names, hint):
        """找出畫面上這段 names 在 seq 裡的起點 o（可以是負數或超出尾端：只部分重疊也可以）"""
        n = len(names)
        if n == 0:
            return None
        need = min(3, n)
        cands = []
        for o in range(-n + 1, len(seq)):
            lo, hi = max(0, o), min(len(seq), o + n)
            if hi - lo < need:
                continue
            if all(seq[j] == names[j - o] for j in range(lo, hi)):
                cands.append((-(hi - lo), abs(o - hint), o))
        if not cands:
            return None
        return min(cands)[2]

    def bring_into_view(self, seq, t, tries=120):
        """把 seq 第 t 則捲到畫面中，回傳 wrapper"""
        hint = t
        for _ in range(tries):
            snap = self.snapshot()
            names = [n for n, _ in snap]
            o = self._align(seq, names, hint)
            if o is None:
                self._scroll(1)
                continue
            hint = o
            if t < o:
                self._scroll(3)
                continue
            if t >= o + len(snap):
                self._scroll(-3)
                continue
            it = snap[t - o][1]
            lr = self.lrect()
            r = it.rectangle()
            y = r.top + int(r.height() * 0.45)
            if y < lr.top + 40:
                self._scroll(1)
            elif y > lr.bottom - 40:
                self._scroll(-1)
            else:
                return it
        return None

    def open_menu(self, it, points=None):
        """右鍵打開訊息選單；回傳 (選單按鈕名稱列表, 另存新檔按鈕或 None, 開啟資料夾按鈕或 None)。
        自己的訊息氣泡在右邊、別人的在左邊（左邊還有頭像），所以兩側都試"""
        r = it.rectangle()
        lr = self.lrect()
        names_seen = []
        spots = [(r.right - 45, 0.45), (r.right - 45, 0.3), (r.left + 130, 0.45),
                 (r.left + 130, 0.6), (r.left + 200, 0.45)]
        pts = points or [(sx, r.top + r.height() * yf) for sx, yf in spots]
        for sx, sy in pts:
            close_menus()
            x = int(sx)
            y = max(lr.top + 20, min(lr.bottom - 20, int(sy)))
            self.menu_xy = (x, y)
            G.move(x, y)
            G.sleep(0.25)
            G.right_click(x, y)
            G.sleep(0.8)
            names = []
            target = None
            opener = None
            for menu in context_menus():
                for b in menu.descendants(control_type="Button"):
                    t = (b.window_text() or "").strip()
                    names.append(t)
                    if t == SAVE_AS:
                        target = b
                    elif t == OPEN_FOLDER:
                        opener = b
            if target is not None or opener is not None:
                return names, target, opener
            # 點到空白處會出現「全選、背景設定」，換位置再試
            names_seen = names if names and "全選" not in names else names_seen
            close_menus()
        return names_seen, None, None

    # ---------------- 多選模式（照片、相簿按「另存新檔」後，下方出現「另存新檔(N) / 取消」）

    def select_bar(self):
        save = cancel = None
        try:
            for b in self.win.descendants(control_type="Button"):
                t = b.element_info.name or ""
                if re.fullmatch(r"另存新檔\(\d+\)", t):
                    save = b
                elif t == "取消":
                    cancel = b
        except Exception:
            pass
        return (save, cancel) if save is not None else None

    def album_tiles(self, it):
        """相簿氣泡裡每張圖片的方框 [(x0, y0, x1, y1)]（螢幕座標），用截圖找出跟背景不同的矩形"""
        import numpy as np
        r = it.rectangle()
        lr = self.lrect()
        # 聊天室最上面會浮著日期標籤（例如「今天」），蓋在圖片上會被誤認成另一張圖，所以避開
        top, bot = max(r.top, lr.top + 60), min(r.bottom, lr.bottom)
        if bot - top < 40:
            return []
        # 截圖前確認這塊畫面真的是 LINE（剛關掉的檔案總管、看圖視窗可能還蓋在上面）
        for _ in range(12):
            if all(line_owns_point(x, (top + bot) // 2) for x in (r.left + 20, (r.left + r.right) // 2, r.right - 20)):
                break
            try:
                self.win.set_focus()
            except Exception:
                pass
            G.sleep(0.25)
        a = np.asarray(ImageGrab.grab(bbox=(r.left, top, r.right, bot), all_screens=True).convert("RGB")).astype(int)
        bg = np.median(a[:, :40].reshape(-1, 3), axis=0)
        ink = np.abs(a - bg).sum(axis=2) > 30

        def runs(v, min_len, max_gap=2):
            out, start, gap = [], None, 0
            for i, on in enumerate(v):
                if on:
                    if start is None:
                        start = i
                    gap = 0
                elif start is not None:
                    gap += 1
                    if gap > max_gap:
                        if i - gap - start + 1 >= min_len:
                            out.append((start, i - gap))
                        start, gap = None, 0
            if start is not None and len(v) - start >= min_len:
                out.append((start, len(v) - 1 - gap))
            return out

        # 先找出圖片所在的左右範圍，再只在這個範圍裡看「整列都是背景色」的橫縫
        # （照片裡的暗色條紋不會整列都跟背景一樣）
        spans = runs(ink.mean(axis=0) > 0.3, 100, max_gap=3)   # 忽略 1 像素的分隔線、時間文字
        if not spans:
            return []
        xa, xb = spans[0][0], spans[-1][1] + 1
        tiles = []
        for y0, y1 in runs(ink[:, xa:xb].mean(axis=1) >= 0.05, 80, max_gap=0):
            band = ink[y0:y1 + 1]
            # 相簿圖片之間的縫幾乎完全是背景色；單張照片裡的暗色條紋不會到這個程度
            for x0, x1 in runs(band.mean(axis=0) >= 0.05, 100, max_gap=0):
                tiles.append((r.left + x0, top + y0, r.left + x1, top + y1))
        # LINE 的相簿至少有一列是「左右並排」的；只有上下切開代表是單張照片裡有一條跟背景一樣暗的橫帶
        rows_with_pair = {}
        for t_ in tiles:
            rows_with_pair[(t_[1], t_[3])] = rows_with_pair.get((t_[1], t_[3]), 0) + 1
        if tiles and max(rows_with_pair.values()) < 2:
            tiles = [(min(t_[0] for t_ in tiles), min(t_[1] for t_ in tiles),
                      max(t_[2] for t_ in tiles), max(t_[3] for t_ in tiles))]
        if len(tiles) >= 2 and self.debug_dir:
            try:
                from PIL import Image
                Image.fromarray(a.astype("uint8")).save(os.path.join(self.debug_dir, f"album_{int(time.time()*1000)}.png"))
                self.log("  相簿方框:", tiles, "滑鼠:", G.expected)
            except Exception:
                pass
        return tiles

    def selected_count(self):
        """下方「另存新檔(N)」的 N，也就是 LINE 認定目前勾了幾張"""
        bar = self.select_bar()
        return int(re.search(r"\((\d+)\)", bar[0].element_info.name).group(1)) if bar else 0

    def _toggle(self, cx, cy, before):
        """點一下勾選圈，等數字變化；回傳新的張數"""
        G.move(cx - 4, cy)
        G.sleep(0.15)
        G.click(cx, cy)
        now = before
        for _ in range(6):
            G.sleep(0.25)
            now = self.selected_count()
            if now != before:
                break
        return now

    def select_album_rest(self, it, expected):
        """多選模式下，把相簿裡其他圖片也勾起來。回傳 (勾到幾張, 是否確定全部勾到)。
        以前靠「灰色未勾選圈」找，但圈是半透明的，照片右上角很暗或很亮時會認不出來而漏掉；
        現在只認「綠色已勾選」，其他一律點，再用下方「另存新檔(N)」的數字核對。"""
        G.sleep(0.6)
        seen = 0
        ok = True

        def visible_pass(it):
            nonlocal seen, ok
            lr = self.lrect()
            bar = self.select_bar()
            limit = min(lr.bottom, bar[0].rectangle().top if bar else lr.bottom) - 12
            clipped = it.rectangle().top < lr.top + 60
            tiles = []
            for _ in range(4):
                tiles = self.album_tiles(it)
                if len(tiles) >= 2:
                    break
                G.sleep(0.4)
            seen = max(seen, len(tiles))
            for x0, y0, x1, y1 in tiles:
                if clipped and y0 <= lr.top + 61:
                    continue                      # 上緣被切掉，看不到勾選圈；往上捲過就處理過了
                cx, cy = x1 - 21, y0 + 22
                if cy > limit or looks_selected(cx, cy):
                    continue
                n = self.selected_count()
                now = self._toggle(cx, cy, n)
                if now < n:                       # 其實原本就勾著，再點一次勾回來
                    now = self._toggle(cx, cy, now)
                    ok = ok and now >= n
                elif now == n:
                    ok = False

        def refresh(it):
            try:
                return self.find_wrapper(*self.album_ref) or it
            except Aborted:
                raise
            except Exception:
                return it

        def bottom():
            bar = self.select_bar()
            return min(self.lrect().bottom, bar[0].rectangle().top if bar else 99999)

        # 進入多選模式時畫面會捲動；張數多的相簿可能比畫面高，所以從最上面一路勾到最下面
        for _ in range(15):
            if it.rectangle().top >= self.lrect().top + 60:
                break
            self._scroll(1)
            it = refresh(it)
        visible_pass(it)
        for _ in range(15):
            if it.rectangle().bottom <= bottom():
                break
            before = it.rectangle().top
            self._scroll(-1)
            it = refresh(it)
            visible_pass(it)
            if it.rectangle().top == before:
                break
        n = self.selected_count()
        return n, ok and n >= max(expected, seen)

    def exit_select_mode(self):
        bar = self.select_bar()
        if bar and bar[1] is not None:
            click_center(bar[1])
            G.sleep(0.5)

    # ---------------- 已經下載過：用「開啟資料夾」找到 LINE 存放的位置

    def locate_downloaded(self, opener):
        """點「開啟資料夾」，從檔案總管讀出被選取的檔案路徑，再把新開的檔案總管關掉"""
        import pythoncom
        import win32com.client
        pythoncom.CoInitialize()
        shell = win32com.client.Dispatch("Shell.Application")

        def wins():
            out = {}
            for w in shell.Windows():
                try:
                    out[w.HWND] = w
                except Exception:
                    pass
            return out

        before = set(wins())
        click_center(opener)
        found = None
        for _ in range(24):
            G.sleep(0.25)
            for h, w in wins().items():
                if h in before:
                    continue
                try:
                    sel = [i.Path for i in w.Document.SelectedItems()]
                except Exception:
                    sel = []
                if sel:
                    found = (w, sel[0])
                    break
            if found:
                break
        if not found:
            for h, w in wins().items():
                if h not in before:
                    try:
                        w.Quit()  # 開了資料夾但沒有選取檔案（原檔已不在）
                    except Exception:
                        pass
            # 可能沿用了已經開著的檔案總管視窗
            for h, w in wins().items():
                try:
                    sel = [i.Path for i in w.Document.SelectedItems()]
                    if len(sel) == 1:
                        self.log("  沿用已開著的檔案總管視窗:", sel[0])
                        return sel[0]
                except Exception:
                    pass
            self.log("  開啟資料夾後讀不到檔案位置")
            return None
        w, path = found
        hw = None
        try:
            hw = w.HWND
            w.Quit()
        except Exception:
            pass
        import ctypes
        for _ in range(12):  # 等檔案總管真的關掉
            if not hw or not ctypes.windll.user32.IsWindowVisible(hw):
                break
            time.sleep(0.25)
        try:
            self.win.set_focus()
        except Exception:
            pass
        return path

    # ---------------- 存檔對話框

    def _debug_shot(self, tag):
        if self.debug_dir:
            try:
                ImageGrab.grab(all_screens=True).save(
                    os.path.join(self.debug_dir, f"{tag}_{int(time.time())}.png"))
            except Exception:
                pass

    @staticmethod
    def _dialog_parts(dlg):
        """回傳 (檔名欄位, 是否為選資料夾對話框, 確定按鈕)"""
        edit = None
        folder_mode = False
        ok_btn = None
        try:
            ds = dlg.descendants()
        except Exception:
            return None, False, None
        for d in ds:
            try:
                ct = d.element_info.control_type
                nm = d.element_info.name or ""
                aid = d.element_info.automation_id or ""
                if ct == "Edit" and edit is None and (
                        aid in ("1001", "1152") or "檔案名稱" in nm or "File name" in nm):
                    edit = d
                if ct == "Button":
                    if "選擇資料夾" in nm or "Select Folder" in nm:
                        folder_mode = True
                        ok_btn = d
                    elif ok_btn is None and (nm.startswith("存檔") or nm.startswith("儲存")
                                             or nm.startswith("Save")):
                        ok_btn = d
            except Exception:
                pass
        if edit is None:
            # 「檔名」下拉框裡的編輯欄（aid 1148）
            for d in ds:
                try:
                    if d.element_info.control_type == "ComboBox" and d.element_info.automation_id == "1148":
                        for e in d.descendants(control_type="Edit"):
                            edit = e
                            break
                except Exception:
                    pass
                if edit is not None:
                    break
        if edit is None and folder_mode:
            for d in ds:
                try:
                    if d.element_info.control_type == "Edit" and "搜尋" not in (d.element_info.name or ""):
                        edit = d
                        break
                except Exception:
                    pass
        return edit, folder_mode, ok_btn

    def save_via_dialog(self, trigger, target_dir, prefix):
        self.extra = []
        before = _dialog_handles()
        trigger()
        try:
            return self._save_via_dialog(before, target_dir, prefix)
        finally:
            self.exit_select_mode()

    def _save_via_dialog(self, before, target_dir, prefix):
        dlg = None
        bar_clicked = False
        for _ in range(80):
            G.sleep(0.25)
            dlg = find_save_dialog(exclude=before)
            if dlg:
                break
            if not bar_clicked:
                bar = self.select_bar()
                if bar:
                    close_menus()
                    if self.album_item is not None:
                        self.album_picked, self.album_all = self.select_album_rest(*self.album_item)
                        G.sleep(0.4)
                        if close_viewers():
                            self.log("  不小心打開看圖視窗，已關閉")
                        bar = self.select_bar() or bar
                        self.log(f"  相簿：勾選了 {self.album_picked} 張" + ("" if self.album_all else "（可能不完整）"))
                    self.log("  進入多選模式，按下方「%s」" % bar[0].element_info.name)
                    click_center(bar[0])
                    bar_clicked = True
        if not dlg:
            self.log("  沒等到存檔對話框；LINE 目前的視窗:", line_windows_desc())
            self._debug_shot("nodialog")
            close_menus()
            return None
        edit, folder_mode, ok_btn = None, False, None
        for _ in range(16):
            G.sleep(0.25)
            d2 = find_save_dialog(exclude=before)
            if d2 is not None:
                dlg = d2
            edit, folder_mode, ok_btn = self._dialog_parts(dlg)
            if edit is not None:
                break
        os.makedirs(target_dir, exist_ok=True)
        if folder_mode:
            return self._save_folder_mode(dlg, edit, ok_btn, target_dir, prefix)
        if edit is None:
            return self._save_keyboard(dlg, target_dir, prefix, ok_btn)
        try:
            default = edit.get_value()
        except Exception:
            default = edit.window_text()
        default = safe_name(default or "file")
        existing = os.listdir(target_dir)
        path = unique_path(fit_path(target_dir, safe_name(prefix + default, 180)))
        edit.set_edit_text(path)
        G.sleep(0.3)
        keyboard.send_keys("{ENTER}")
        path = self._wait_saved(path)
        if path:
            self.saved_count = 1
            dup = same_file_in(target_dir, path, existing)
            if dup:
                os.remove(path)
                self.log("  和已存的檔案相同，不重複保存:", dup)
                path = os.path.join(target_dir, dup)
        return path

    def _wait_saved(self, path):
        for _ in range(60):
            G.sleep(0.25)
            if os.path.exists(path) and find_save_dialog() is None:
                break
        if not os.path.exists(path):
            self.log("  存檔後沒看到檔案")
            d = find_save_dialog()
            if d:
                cancel_dialog(d)
            return None
        wait_stable(path)
        return path

    def _save_keyboard(self, dlg, target_dir, prefix, ok_btn):
        """UI 樹讀不到檔名欄位時：確認是存檔對話框，再用 Alt+N 跳到檔名欄位輸入完整路徑"""
        try:
            kids = [f"{d.element_info.control_type}:{(d.element_info.name or '')[:20]}:{d.element_info.automation_id}"
                    for d in dlg.descendants()[:60]]
        except Exception as ex:
            kids = [str(ex)]
        self.log("  找不到檔名欄位。對話框:", repr(dlg.window_text()), dlg.element_info.class_name, kids)
        self._debug_shot("dialog")
        if dlg.window_text() != SAVE_AS or ok_btn is None:
            self.log("  不確定是存檔對話框，取消")
            cancel_dialog(dlg)
            return None
        try:
            dlg.set_focus()
        except Exception:
            pass
        G.sleep(0.3)
        name = safe_name(prefix + "LINE_" + datetime.datetime.now().strftime("%H%M%S"), 120)
        path = unique_path(fit_path(target_dir, name))
        keyboard.send_keys("%n")
        G.sleep(0.2)
        keyboard.send_keys("^a")
        keyboard.send_keys(escape_keys(path), with_spaces=True)
        G.sleep(0.3)
        keyboard.send_keys("{ENTER}")
        # 沒輸入副檔名時 Windows 會自己加上對話框預設的副檔名
        for _ in range(60):
            G.sleep(0.25)
            got = [f for f in os.listdir(target_dir) if f.startswith(os.path.basename(path))]
            if got and find_save_dialog() is None:
                p = os.path.join(target_dir, got[0])
                wait_stable(p)
                self.log("  用鍵盤輸入路徑存檔成功")
                return p
        d = find_save_dialog()
        if d:
            cancel_dialog(d)
        self.log("  鍵盤方式也失敗")
        return None

    def _save_folder_mode(self, dlg, edit, ok_btn, target_dir, prefix):
        """LINE 有時只讓你選資料夾：選好目標資料夾，再把新出現的檔案改成我們的命名"""
        self.log("  對話框是「選擇資料夾」模式")
        if edit is None or ok_btn is None:
            self.log("  找不到資料夾欄位或按鈕，取消")
            self._debug_shot("folderdlg")
            cancel_dialog(dlg)
            return None
        existing = set(os.listdir(target_dir))
        edit.set_edit_text(target_dir)
        G.sleep(0.3)
        try:
            ok_btn.invoke()
        except Exception:
            ok_btn.click_input()
            G.after_ui_click()
        def fresh():
            return sorted(f for f in os.listdir(target_dir)
                          if f not in existing and not f.endswith((".tmp", ".crdownload", ".part")))
        got = []
        for _ in range(80):
            G.sleep(0.25)
            got = fresh()
            if got and find_save_dialog() is None:
                break
        if not got:
            self.log("  選資料夾後沒看到新檔案")
            d = find_save_dialog()
            if d:
                cancel_dialog(d)
            return None
        # 相簿會一次存好幾個檔案：等到數量不再增加
        stable = 0
        while stable < 6:
            G.sleep(0.25)
            g2 = fresh()
            stable = stable + 1 if g2 == got else 0
            got = g2
        finals = []
        self.saved_count = len(got)
        for f in got:
            src = os.path.join(target_dir, f)
            wait_stable(src)
            dup = same_file_in(target_dir, src, existing)
            if dup:
                os.remove(src)
                self.log("  和已存的檔案相同，不重複保存:", dup)
                continue
            final = unique_path(fit_path(target_dir, safe_name(prefix + f, 180)))
            os.replace(src, final)
            finals.append(final)
        if not finals:
            return None
        if len(finals) > 1:
            self.log(f"  一次存了 {len(finals)} 個檔案（相簿）")
        self.extra = finals[1:]
        return finals[0]

    # ---------------- 訊息下方的連結

    def link_groups(self, it, debug_path=None):
        """讀訊息下方那行灰色連結（儲存 | 另存新檔 | 分享），回傳每組文字的中心座標"""
        import numpy as np
        r = it.rectangle()
        lr = self.lrect()
        top = max(r.top, r.bottom - 110, lr.top)
        bottom = min(r.bottom + 4, lr.bottom)
        if bottom - top < 15:
            return []
        img = ImageGrab.grab(bbox=(r.left, top, r.right, bottom), all_screens=True).convert("RGB")
        a = np.asarray(img).astype(int)
        lum = a.mean(axis=2)
        bg = np.median(lum)
        sat = a.max(axis=2) - a.min(axis=2)
        diff = (np.abs(lum - bg) > 35) & (sat < 30)
        diff[-6:, :] = False
        # 氣泡所在的列（大面積跟背景不同）不算
        bubble_rows = (np.abs(lum - bg) > 12).mean(axis=1) > 0.25
        ink = diff.copy()
        ink[bubble_rows, :] = False
        rows = np.where(ink.any(axis=1))[0]
        if len(rows) == 0:
            return []
        # 取最下面一段連續的文字列
        end = rows[-1]
        start = end
        while start - 1 >= 0 and ink[start - 1].any():
            start -= 1
        if end - start < 6:
            return []
        band = ink[start:end + 1]
        cols = band.any(axis=0)
        clusters = []
        c0 = None
        for i, c in enumerate(cols):
            if c and c0 is None:
                c0 = i
            if not c and c0 is not None:
                clusters.append((c0, i - 1))
                c0 = None
        if c0 is not None:
            clusters.append((c0, len(cols) - 1))
        groups = []
        cur = []
        for (x0, x1) in clusters:
            is_sep = (x1 - x0) <= 3
            if is_sep or (cur and x0 - cur[-1][1] > 22):
                if cur:
                    groups.append(cur)
                cur = [] if is_sep else [(x0, x1)]
            else:
                cur.append((x0, x1))
        if cur:
            groups.append(cur)
        cy = top + (start + end) // 2
        res = [(r.left + (g[0][0] + g[-1][1]) // 2, cy, g[-1][1] - g[0][0]) for g in groups]
        if debug_path:
            try:
                img.save(debug_path)
            except Exception:
                pass
        return res

    def reveal(self, seq, t, it):
        """讓整則訊息（尤其是照片上緣）都在畫面裡，不被最上面的日期標籤蓋住"""
        for _ in range(6):
            r, lr = it.rectangle(), self.lrect()
            if r.height() > lr.height() - 220:
                return it
            if r.top < lr.top + 70:
                self._scroll(1)
            elif r.bottom > lr.bottom - 10:
                self._scroll(-1)
            else:
                return it
            it = self.find_wrapper(seq, t) or it
        return it

    def find_wrapper(self, seq, t, hint=None):
        snap = self.snapshot()
        o = self._align(seq, [n for n, _ in snap], t if hint is None else hint)
        if o is None or not (o <= t < o + len(snap)):
            return None
        return snap[t - o][1]

    def ensure_bottom_visible(self, seq, t):
        """讓訊息下方的連結列露出來，並避開右下角的「↓」按鈕"""
        it = self.bring_into_view(seq, t)
        last_bottom = None
        for _ in range(15):
            if it is None:
                return None
            r = it.rectangle()
            lr = self.lrect()
            if r.bottom <= lr.bottom - 150:
                return it
            if last_bottom is not None and r.bottom == last_bottom:
                return it  # 已經到最底，捲不動了（這時也不會有「↓」按鈕）
            last_bottom = r.bottom
            self._scroll(-1)
            it = self.find_wrapper(seq, t)
        return it

    @staticmethod
    def pick_saveas_link(groups):
        """在連結組裡找「儲存 | 另存新檔 | 分享」的排列，回傳中間那組；找不到回傳 None"""
        best = None
        for i in range(len(groups) - 2):
            g0, g1, g2 = groups[i], groups[i + 1], groups[i + 2]
            if (g2[0] - g0[0] < 320 and g1[2] > g0[2] * 1.4 and g1[2] > g2[2] * 1.4
                    and abs(g0[1] - g2[1]) <= 3):
                best = g1
        return best

    def save_by_link(self, seq, t, target_dir, prefix):
        it = self.ensure_bottom_visible(seq, t)
        if it is None:
            return None, []
        dbg = os.path.join(self.debug_dir, f"links_{t}.png") if self.debug_dir else None
        groups = self.link_groups(it, dbg)
        g = self.pick_saveas_link(groups)
        if g is None:
            return None, groups
        x, y, _w = g

        def click_link():
            G.move(x - 5, y)
            G.sleep(0.2)
            G.move(x, y)
            G.sleep(0.2)
            G.click(x, y)

        return self.save_via_dialog(click_link, target_dir, prefix), groups

    def save_via_viewer(self, x, y, target_dir, prefix):
        """點圖片打開 LINE 看圖視窗，在看圖視窗按 Ctrl+S 另存（已下載過、原檔又不見時用）"""
        import ctypes
        self.exit_select_mode()
        close_viewers()
        G.move(x - 4, y)
        G.sleep(0.2)
        G.click(x, y)
        viewer = None
        from pywinauto import Desktop as _D
        for _ in range(24):
            G.sleep(0.25)
            for w in _D(backend="uia").windows():
                try:
                    if w.process_id() in viewer_pids() and w.is_visible() \
                            and w.element_info.class_name == "MediaViewerWindow":
                        viewer = w
                        break
                except Exception:
                    pass
            if viewer:
                break
        if viewer is None:
            self.log("  看圖視窗沒有打開")
            return None
        G.sleep(1.0)

        def press_save():
            viewer.set_focus()
            G.sleep(0.4)
            pid = ctypes.c_ulong()
            ctypes.windll.user32.GetWindowThreadProcessId(ctypes.windll.user32.GetForegroundWindow(), ctypes.byref(pid))
            if pid.value not in viewer_pids():
                self.log("  看圖視窗不在最上層，不按 Ctrl+S")
                return
            keyboard.send_keys("^s")

        try:
            path = self.save_via_dialog(press_save, target_dir, prefix)
        finally:
            close_viewers()
            try:
                self.win.set_focus()
            except Exception:
                pass
        if path:
            self.log("  從看圖視窗另存成功")
        return path

    def _copy_located(self, src, fname, target_dir, prefix):
        os.makedirs(target_dir, exist_ok=True)
        self.line_srcs.append(src)          # LINE 自己留在電腦的那份，上傳雲端成功後可以刪
        dup = same_file_in(target_dir, src, os.listdir(target_dir))
        if dup:
            self.log("  已經在備份資料夾裡:", dup)
            return os.path.join(target_dir, dup)
        base = re.sub(r"^\d{4}-\d{2}-\d{2}_\d{4}_", "", os.path.basename(src))  # 舊版測試存的檔名已經有日期
        dst = unique_path(fit_path(target_dir, safe_name(prefix + (fname or base), 180)))
        shutil.copy2(src, dst)
        self.log("  已下載過，從 LINE 存放的位置複製:", src)
        return dst

    def save_album(self, it, tiles, fname, target_dir, prefix):
        """相簿：一張一張右鍵。已下載過的用「開啟資料夾」複製；遇到可以另存的，就進多選模式把全部一起勾起來存。
        回傳 (檔案, 原因)；沒有全部存到時，就算有檔案也會有原因"""
        total = len(tiles)
        self.log(f"  相簿，共 {total} 張")
        r, lr = it.rectangle(), self.lrect()
        whole = r.top >= lr.top + 50 and r.bottom <= lr.bottom + 10
        got, good = [], 0
        for (x0, y0, x1, y1) in tiles:
            pt = ((x0 + x1) // 2, (y0 + y1) // 2)
            names, btn, opener = self.open_menu(it, points=[pt])
            if btn is not None:
                self.album_item = (it, total)
                self.album_picked, self.album_all, self.saved_count = 0, False, 0
                path = self.save_via_dialog(lambda: click_center(btn), target_dir, prefix)
                self.album_item = None
                if path or self.saved_count:
                    got += ([path] if path else []) + self.extra
                    if self.album_all and self.saved_count >= self.album_picked:
                        return got, ""
                    return got, f"相簿沒有全部存到（勾到 {self.album_picked} 張，存了 {self.saved_count} 張）"
                continue
            if opener is not None:
                src = self.locate_downloaded(opener)
                if src and os.path.isfile(src):
                    p = self._copy_located(src, "", target_dir, prefix)
                else:
                    close_menus()
                    p = self.save_via_viewer(pt[0], pt[1], target_dir, prefix)
                if p:
                    good += 1
                    if p not in got:
                        got.append(p)
                continue
            close_menus()
        if close_viewers():
            self.log("  不小心打開看圖視窗，已關閉")
        if good >= total and whole:
            return got, ""
        return got, (f"相簿沒有全部存到（{good}/{total}）" if got else "相簿存檔失敗")

    def save_item(self, seq, t, kind, fname, date, target_dir, prefix, download_dir, debug_dir=None):
        """回傳 (存好的路徑列表，失敗是空列表, 失敗原因)"""
        self.debug_dir = debug_dir
        self.line_srcs = []
        it = self.bring_into_view(seq, t)
        if it is None:
            return [], "無法捲到這則訊息"
        self.album_item = None
        if kind == "照片":
            it = self.reveal(seq, t, it)
            tiles = self.album_tiles(it)
            if len(tiles) >= 2:
                self.album_ref = (seq, t)
                return self.save_album(it, tiles, fname, target_dir, prefix)
        names, btn, opener = self.open_menu(it)
        if btn is None and opener is not None:
            src = self.locate_downloaded(opener)
            if src and os.path.isfile(src):
                return [self._copy_located(src, fname, target_dir, prefix)], ""
            close_menus()
            if kind in ("照片", "影片"):
                tiles = self.album_tiles(it)
                if tiles:
                    x0, y0, x1, y1 = tiles[0]
                    p = self.save_via_viewer((x0 + x1) // 2, (y0 + y1) // 2, target_dir, prefix)
                    if p:
                        return [p], ""
                it = self.bring_into_view(seq, t) or it
            names, btn, opener = self.open_menu(it)
        if not names and btn is None and opener is None:
            # 選單完全沒打開（常發生在剛捲完、畫面還在動的時候）：捲一下再試一次
            self._scroll(-1)
            G.sleep(0.6)
            it = self.bring_into_view(seq, t) or it
            names, btn, opener = self.open_menu(it)
            if btn is None and opener is not None:
                src = self.locate_downloaded(opener)
                if src and os.path.isfile(src):
                    return [self._copy_located(src, fname, target_dir, prefix)], ""
                close_menus()
        if btn is not None:
            def click_menu_item():
                r = btn.rectangle()
                x, y = (r.left + r.right) // 2, (r.top + r.bottom) // 2
                G.move(x - 8, y)
                G.sleep(0.25)
                G.move(x, y)
                G.sleep(0.25)
                G.click(x, y)
                G.sleep(1.5)
                if context_menus() and find_save_dialog() is None:
                    # 選單還開著＝點擊沒生效，改用無障礙介面直接觸發
                    try:
                        btn.invoke()
                    except Exception:
                        pass

            path = self.save_via_dialog(click_menu_item, target_dir, prefix)
            if path:
                return [path] + self.extra, ""
            self.log("  右鍵另存失敗，改用下方連結")
        else:
            close_menus()
            self.log("  右鍵選單:", names or "(沒開到)")
        path, groups = self.save_by_link(seq, t, target_dir, prefix)
        if path:
            return [path] + self.extra, ""
        self.log("  下方連結組數:", len(groups))
        # 已經下載過（只剩「開啟資料夾 | 分享」）：有檔名就從下載資料夾複製
        if fname and download_dir:
            src = os.path.join(download_dir, fname)
            if os.path.exists(src) and _mtime_ok(src, date):
                os.makedirs(target_dir, exist_ok=True)
                dst = unique_path(fit_path(target_dir, safe_name(prefix + fname, 180)))
                shutil.copy2(src, dst)
                self.line_srcs.append(src)
                self.log("  已下載過，從下載資料夾複製")
                return [dst], ""
            if os.path.exists(src):
                self.log("  下載資料夾有同名檔，但修改時間早於訊息日期，可能是別的檔案，不複製")
        if len(groups) == 2:
            return [], "之前已下載過，但找不到檔案位置"
        return [], "存檔失敗"


def _mtime_ok(path, date):
    """下載資料夾裡的同名檔，修改日期不應早於訊息日期（前一天的容許誤差）"""
    if not date:
        return True
    try:
        md = datetime.date.fromtimestamp(os.path.getmtime(path))
        d = datetime.date.fromisoformat(date)
        return md >= d - datetime.timedelta(days=1)
    except Exception:
        return True


def line_owns_point(x, y):
    import ctypes
    import ctypes.wintypes
    u = ctypes.windll.user32
    h = u.WindowFromPoint(ctypes.wintypes.POINT(int(x), int(y)))
    h = u.GetAncestor(h, 2) if h else h  # GA_ROOT
    pid = ctypes.c_ulong()
    u.GetWindowThreadProcessId(h, ctypes.byref(pid))
    return pid.value in line_pids()


def looks_selected(cx, cy):
    """多選模式下這張是不是已經勾選（LINE 的綠色圓圈加白色勾）"""
    import numpy as np
    a = np.asarray(ImageGrab.grab(bbox=(cx - 9, cy - 9, cx + 10, cy + 10), all_screens=True).convert("RGB")).astype(int)
    return green_circle(a)


def green_circle(a):
    r, g, b = a[..., 0], a[..., 1], a[..., 2]
    green = (g > 140) & (r < 90) & (b < 110)
    white = (r > 200) & (g > 200) & (b > 200)
    return green.mean() > 0.45 and white.mean() > 0.04


def file_hash(path):
    import hashlib
    h = hashlib.sha1()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


IMAGE_EXTS = (".jpg", ".jpeg", ".png", ".webp", ".gif", ".bmp")


def same_image(a, b):
    """同一張照片從不同管道存下來，中繼資料可能差幾個位元組：比對尺寸和縮圖像素"""
    try:
        from PIL import Image, ImageChops
        with Image.open(a) as ia, Image.open(b) as ib:
            if ia.size != ib.size:
                return False
            ta = ia.convert("RGB").resize((64, 64))
            tb = ib.convert("RGB").resize((64, 64))
        diff = ImageChops.difference(ta, tb)
        return max(hi for lo, hi in diff.getextrema()) <= 8
    except Exception:
        return False


def same_file_in(folder, path, names):
    """folder 裡（只看 names 這些檔）有沒有跟 path 內容一樣的檔案"""
    sz = os.path.getsize(path)
    is_img = path.lower().endswith(IMAGE_EXTS)
    hv = None
    for n in names:
        p = os.path.join(folder, n)
        try:
            if not os.path.isfile(p) or os.path.samefile(p, path):
                continue
            psz = os.path.getsize(p)
            if psz == sz:
                hv = hv or file_hash(path)
                if file_hash(p) == hv:
                    return n
            if is_img and p.lower().endswith(IMAGE_EXTS) and abs(psz - sz) <= max(4096, sz * 0.02) \
                    and same_image(p, path):
                return n
        except OSError:
            pass
    return None


def close_viewers():
    """誤點到圖片會開出 LINE 的看圖視窗，把它關掉"""
    from pywinauto import Desktop as _D
    n = 0
    for w in _D(backend="uia").windows():
        try:
            if psutil.Process(w.process_id()).name().lower() == "linemediaplayer.exe" and w.is_visible():
                w.close()
                n += 1
        except Exception:
            pass
    return n


def click_center(w):
    r = w.rectangle()
    x, y = (r.left + r.right) // 2, (r.top + r.bottom) // 2
    G.move(x - 6, y)
    G.sleep(0.2)
    G.move(x, y)
    G.sleep(0.2)
    G.click(x, y)


def escape_keys(s):
    return "".join("{%s}" % c if c in "+^%~(){}[]" else c for c in s)


def close_menus():
    for _ in range(3):
        if not context_menus():
            return
        keyboard.send_keys("{ESC}")
        time.sleep(0.3)


def cancel_dialog(dlg):
    try:
        for b in dlg.descendants(control_type="Button"):
            t = b.window_text() or ""
            if t.startswith("取消") or t.startswith("Cancel"):
                b.click_input()
                G.after_ui_click()
                return
    except Exception:
        pass


def unique_path(path):
    base, ext = os.path.splitext(path)
    n = 2
    while os.path.exists(path):
        path = f"{base}_{n}{ext}"
        n += 1
    return path


def wait_stable(path):
    last = -1
    for _ in range(40):
        try:
            sz = os.path.getsize(path)
        except OSError:
            sz = -1
        if sz == last and sz > 0:
            return
        last = sz
        time.sleep(0.25)


# ---------------------------------------------------------------- 紀錄

class State:
    """
    done:   已存過的訊息  key -> {path, at}
    failed: 失敗紀錄      key -> {count, reason, last}；失敗太多次就不再重試
    chats:  每個聊天室    name -> {last_date, last_run}
    """

    def __init__(self, path):
        self.path = path
        try:
            with open(path, encoding="utf-8") as f:
                self.d = json.load(f)
        except Exception:
            self.d = {}
        for k in ("done", "failed", "chats"):
            self.d.setdefault(k, {})

    @staticmethod
    def key(chat, date, name):
        return f"{chat}|{date}|{name}"

    def has(self, k):
        e = self.d["done"].get(k)
        return e is not None and not e.get("partial")      # 相簿只存到一部分的，下次要再試

    def add(self, k, path):
        old = self.d["done"].get(k) or {}
        e = self.d["done"][k] = {"path": path, "at": datetime.datetime.now().isoformat(timespec="seconds")}
        if old.get("partial"):                             # 補存相簿：上次已存、已上傳的紀錄要留著
            for f in ("cloud", "md5"):
                if old.get(f):
                    e[f] = old[f]
            e["more"] = [x for x in [old.get("path")] + list(old.get("more") or []) if x and x != path]
        self.d["failed"].pop(k, None)

    def set_path(self, k, path):
        if k in self.d["done"]:
            self.d["done"][k]["path"] = path

    def replace_path(self, k, old, new):
        e = self.d["done"].get(k)
        if not e:
            return
        if e.get("path") == old:
            e["path"] = new
        e["more"] = [new if x == old else x for x in e.get("more") or []]

    def uploaded_md5(self, k):
        return set(((self.d["done"].get(k) or {}).get("md5") or {}).values())

    def fail(self, k, reason):
        f = self.d["failed"].setdefault(k, {"count": 0})
        f["count"] += 1
        f["reason"] = reason
        f["last"] = datetime.datetime.now().isoformat(timespec="seconds")

    def gave_up(self, k, max_attempts):
        return self.d["failed"].get(k, {}).get("count", 0) >= max_attempts

    def chat(self, name):
        return self.d["chats"].setdefault(name, {})

    def save(self):
        os.makedirs(os.path.dirname(self.path), exist_ok=True)
        tmp = self.path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(self.d, f, ensure_ascii=False, indent=1)
        os.replace(tmp, self.path)
