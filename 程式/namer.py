# -*- coding: utf-8 -*-
"""照片交給 Gemini 看內容，改名成「日期_時間_內容描述.jpg」"""
import base64
import io
import json
import os
import re
import time
import urllib.error
import urllib.request

from PIL import Image

PHOTO_EXTS = {".jpg", ".jpeg", ".png", ".webp", ".gif", ".bmp", ".heic"}
PROMPT = ("用繁體中文（台灣用語）寫一個 4 到 12 個字的檔名，描述這張圖片的內容，方便日後搜尋。"
          "如果是收據、發票、單據，寫出種類和店名，例如「發票_全聯」；如果是截圖，寫出是什麼畫面。"
          "只回傳檔名本身，不要副檔名、不要標點符號、不要解釋。")
MIN_INTERVAL = 6.5  # 免費版每分鐘次數有限


def _image_b64(path):
    with Image.open(path) as im:
        im = im.convert("RGB")
        im.thumbnail((1024, 1024))
        buf = io.BytesIO()
        im.save(buf, "JPEG", quality=85)
    return base64.b64encode(buf.getvalue()).decode()


def clean(desc):
    desc = (desc or "").strip().splitlines()[0] if desc else ""
    desc = re.sub(r'[\\/:*?"<>|\r\n\t。，、．.,!！?？「」『』\s]+', "_", desc).strip("_")
    return desc[:30]


def _post(url, api_key, body, timeout):
    req = urllib.request.Request(url, data=json.dumps(body).encode("utf-8"),
                                 headers={"Content-Type": "application/json", "x-goog-api-key": api_key})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8"))


def describe(path, api_key, model, timeout=120):
    body = {
        "contents": [{"parts": [
            {"text": PROMPT},
            {"inline_data": {"mime_type": "image/jpeg", "data": _image_b64(path)}},
        ]}],
        # 取檔名不需要「思考」，關到最低才不會慢到逾時
        "generationConfig": {"temperature": 0.2, "maxOutputTokens": 200,
                             "thinkingConfig": {"thinkingLevel": "minimal"}},
    }
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
    try:
        res = _post(url, api_key, body, timeout)
    except urllib.error.HTTPError as ex:
        if ex.code != 400:
            raise
        body["generationConfig"].pop("thinkingConfig")        # 這個模型不吃這個設定，拿掉再試
        res = _post(url, api_key, body, timeout)
    parts = res["candidates"][0]["content"]["parts"]
    return clean("".join(p.get("text", "") for p in parts if not p.get("thought")))


def pick_model(api_key):
    """問 Google 這把金鑰能用哪些模型，挑最新的 Flash（Google 會淘汰舊型號，寫死會 404）"""
    req = urllib.request.Request("https://generativelanguage.googleapis.com/v1beta/models?pageSize=1000",
                                 headers={"x-goog-api-key": api_key})
    with urllib.request.urlopen(req, timeout=30) as r:
        models = json.loads(r.read().decode("utf-8")).get("models", [])
    names = [m["name"].split("/", 1)[1] for m in models
             if "generateContent" in m.get("supportedGenerationMethods", [])]
    ok = [n for n in names if re.fullmatch(r"gemini-\d+(\.\d+)?-flash(-latest)?", n)]
    if not ok:
        ok = [n for n in names if n.startswith("gemini") and "flash" in n and "lite" not in n
              and not re.search(r"preview|exp|image|tts|audio|live|thinking", n)]
    if not ok:
        raise RuntimeError("這把金鑰找不到能用的 Gemini Flash 模型：" + ", ".join(names[:15]))

    def ver(n):
        m = re.search(r"gemini-(\d+)(?:\.(\d+))?", n)
        return (int(m.group(1)), int(m.group(2) or 0), "latest" not in n) if m else (0, 0, False)
    return max(ok, key=ver)


def candidate_models(api_key):
    """先最新的 Flash，再最新的 Flash-Lite（比較快）"""
    first = pick_model(api_key)
    req = urllib.request.Request("https://generativelanguage.googleapis.com/v1beta/models?pageSize=1000",
                                 headers={"x-goog-api-key": api_key})
    with urllib.request.urlopen(req, timeout=30) as r:
        names = [m["name"].split("/", 1)[1] for m in json.loads(r.read().decode("utf-8")).get("models", [])
                 if "generateContent" in m.get("supportedGenerationMethods", [])]
    lite = sorted((n for n in names if re.fullmatch(r"gemini-\d+(\.\d+)?-flash-lite", n)),
                  key=lambda n: [int(x) for x in re.findall(r"\d+", n)], reverse=True)
    return [first] + lite[:1]


def save_model(model):
    import config
    with open(config.CONFIG_PATH, encoding="utf-8-sig") as f:
        raw = json.load(f)
    raw["gemini_model"] = model
    config.save(raw)


class Namer:
    def __init__(self, cfg, log):
        self.key = (cfg.get("gemini_api_key") or "").strip()
        self.model = cfg.get("gemini_model") or "gemini-2.5-flash"
        self.enabled = bool(cfg.get("rename_photos")) and bool(self.key)
        self.log = log
        self._last = 0

    def rename(self, path, prefix):
        """回傳新路徑；失敗回傳原路徑"""
        if not self.enabled or os.path.splitext(path)[1].lower() not in PHOTO_EXTS:
            return path
        wait = MIN_INTERVAL - (time.time() - self._last)
        if wait > 0:
            time.sleep(wait)
        self._last = time.time()
        try:
            desc = describe(path, self.key, self.model)
        except urllib.error.HTTPError as ex:
            self.log("  Gemini 錯誤:", ex.code, ex.read()[:200])
            if ex.code == 404:                  # 模型被 Google 淘汰了，換最新的再試一次
                try:
                    self.model = pick_model(self.key)
                    save_model(self.model)
                    self.log("  Gemini 模型換成", self.model)
                    desc = describe(path, self.key, self.model)
                except Exception as ex2:
                    self.log("  換模型也失敗:", ex2)
                    self.enabled = False
                    return path
            else:
                if ex.code in (400, 401, 403):
                    self.enabled = False  # 金鑰或模型有問題，這次不再嘗試
                return path
        except Exception as ex:
            self.log("  Gemini 錯誤:", ex)
            return path
        if not desc:
            return path
        folder = os.path.dirname(path)
        ext = os.path.splitext(path)[1].lower()
        new = os.path.join(folder, f"{prefix}{desc}{ext}")
        base, e = os.path.splitext(new)
        n = 2
        while os.path.exists(new):
            new = f"{base}_{n}{e}"
            n += 1
        try:
            os.replace(path, new)
        except OSError as ex:
            self.log("  改名失敗:", ex)
            return path
        return new
