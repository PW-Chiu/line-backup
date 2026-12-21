# -*- coding: utf-8 -*-
"""不需要 LINE 的離線測試：python tests_offline.py"""
import os, sys, tempfile, unittest
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from line_core import (parse_item, parse_date, parse_time, normalize_title, parse_chat_entry,
                       Chat, State, fit_path, safe_name, escape_keys)
import namer


class T(unittest.TestCase):
    def test_item(self):
        self.assertEqual(parse_item("檔案, a.pptx, 下午 1:23"), ("檔案", "a.pptx", "1323"))
        self.assertEqual(parse_item("照片, 下午 10:16"), ("照片", "", "2216"))
        self.assertEqual(parse_item("照片, 上午 12:05"), ("照片", "", "0005"))
        self.assertEqual(parse_item("照片, 螢幕擷取畫面 2026-12-18 063947.png, 下午 1:11"),
                         ("照片", "螢幕擷取畫面 2026-12-18 063947.png", "1311"))
        self.assertEqual(parse_item("檔案, a, b.pdf, 上午 9:01"), ("檔案", "a, b.pdf", "0901"))
        self.assertEqual(parse_item("王小明, 照片, 下午 1:23"), ("照片", "", "1323"))
        self.assertEqual(parse_item("File, a.pdf, 1:23 PM"), ("檔案", "a.pdf", "1323"))
        self.assertIsNone(parse_item("老師好！我最近做了一個 AI2 的 MCP, 下午 12:51"))
        self.assertIsNone(parse_item("2026年12月18日"))

    def test_date(self):
        self.assertEqual(parse_date("2026年12月18日"), "2026-12-18")
        self.assertEqual(parse_date("2026年1月3日(六)"), "2026-01-03")
        self.assertEqual(parse_date("2026/12/18"), "2026-12-18")
        self.assertEqual(parse_date("Dec 18, 2026"), "2026-12-18")
        self.assertIsNone(parse_date("2026年12月18日 我們去吃飯, 下午 1:00"))
        self.assertEqual(parse_time("x, 9:05 AM"), "0905")
        self.assertEqual(parse_time("x, 21:05"), "2105")

    def test_titles(self):
        self.assertEqual(normalize_title("高雄仲恒群(19)"), "高雄仲恒群")
        self.assertEqual(normalize_title("Keep筆記"), "Keep筆記")
        self.assertEqual(parse_chat_entry("高雄仲恒群, 19人, 67, OK, 2026年12月18日"),
                         {"name": "高雄仲恒群", "kind": "群組"})
        self.assertEqual(parse_chat_entry("夜風本鋪-GK聊天討論群, 1,932, 208, X傳送了圖片, 2026年12月18日")["kind"], "社群")
        self.assertEqual(parse_chat_entry("LINE錢包, 5, LINE Pay 付款, 2026")["kind"], "其他")
        self.assertEqual(parse_chat_entry("Keep筆記, 檔案已傳送, 2026年12月18日")["name"], "Keep筆記")

    def test_merge_align(self):
        seq = list("abcdefghij")
        self.assertEqual(Chat._merge(list("fghij"), list("cdefg")), list("cdefghij"))
        self.assertEqual(Chat._align(seq, list("defg"), 0), 3)
        self.assertEqual(Chat._align(seq, list("XYabc"), 0), -2)      # 畫面上方超出已掃描範圍
        self.assertEqual(Chat._align(seq, list("hijKL"), 0), 7)       # 下方有新訊息
        self.assertIsNone(Chat._align(seq, list("XYZ"), 0))
        rep = list("abab" "cab")
        self.assertEqual(Chat._align(rep, list("ab"), 4), 5)          # 重複時選最接近 hint

    def test_media_in(self):
        seq = ["2026年12月4日", "照片, 下午 10:16", "2026年12月18日", "文字, 下午 1:00",
               "檔案, a.pdf, 下午 1:09", "照片, 下午 1:11"]
        m = Chat.media_in(seq)
        self.assertEqual([(x[0], x[1], x[4]) for x in m],
                         [(1, "照片", "2026-12-04"), (4, "檔案", "2026-12-18"), (5, "照片", "2026-12-18")])
        self.assertEqual(Chat.oldest_date(seq), "2026-12-04")

    def test_state(self):
        d = tempfile.mkdtemp()
        s = State(os.path.join(d, "x", "state.json"))
        k = State.key("c", "2026-12-18", "照片, 下午 1:11")
        s.fail(k, "x"); s.fail(k, "x")
        self.assertFalse(s.gave_up(k, 3)); s.fail(k, "x"); self.assertTrue(s.gave_up(k, 3))
        s.add(k, "p"); self.assertTrue(s.has(k)); self.assertFalse(s.gave_up(k, 3))
        s.chat("c")["last_date"] = "2026-12-18"; s.save()
        s2 = State(os.path.join(d, "x", "state.json"))
        self.assertEqual(s2.chat("c")["last_date"], "2026-12-18")

    def test_paths(self):
        p = fit_path("C:\\" + "d" * 200, "x" * 100 + ".pdf")
        self.assertLessEqual(len(p), 241); self.assertTrue(p.endswith(".pdf"))
        self.assertEqual(safe_name('a/b:c?.txt'), "a_b_c_.txt")
        self.assertEqual(escape_keys("C:\\a (1)+b.txt"), "C:\\a {(}1{)}{+}b.txt")
        self.assertEqual(namer.clean("發票 全聯。\n其他"), "發票_全聯")


class AlbumTests(unittest.TestCase):
    """相簿：勾選狀態辨識、沒存完整的要能再補"""

    def test_green_circle(self):
        import numpy as np
        from line_core import green_circle
        dark = np.full((19, 19, 3), 25)                 # 很暗的照片上，未勾選的半透明圈也很暗
        dark[8:10, 4:15] = 110
        green = np.zeros((19, 19, 3), int)
        green[...] = (0, 185, 0)
        green[8:10, 4:15] = 255
        self.assertFalse(green_circle(dark))
        self.assertTrue(green_circle(green))

    def test_partial_album_is_retried(self):
        import os
        import tempfile
        from line_core import State
        s = State(os.path.join(tempfile.gettempdir(), "no_such_state.json"))
        s.add("k", "a.jpg")
        self.assertTrue(s.has("k"))
        s.d["done"]["k"].update(partial=True, path="", cloud=["/x/a.jpg"], md5={"/x/a.jpg": "m1"})
        self.assertFalse(s.has("k"))
        self.assertEqual(s.uploaded_md5("k"), {"m1"})
        s.add("k", "b.jpg")
        self.assertTrue(s.has("k"))
        self.assertEqual(s.d["done"]["k"]["cloud"], ["/x/a.jpg"])


if __name__ == "__main__":
    unittest.main(verbosity=1)
