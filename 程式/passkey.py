# -*- coding: utf-8 -*-
"""手機配對與 Face ID 解鎖（WebAuthn 通行金鑰），以及配對過的手機清單 data/phones.json。

流程：
  1. 電腦的設定頁面按「加一支手機」→ new_pair_code() 產生一次性配對碼（5 分鐘、用一次就作廢），做成 QR Code。
  2. 手機掃碼 → 看檔 App 用配對碼換一個註冊挑戰 → 手機用 Face ID 建立通行金鑰 → finish_register() 驗證後存公鑰。
  3. 之後每次打開看檔 App → 解鎖挑戰 → 手機用 Face ID 簽名 → verify_assertion() 用存的公鑰驗證 → 發一個短效的解鎖碼。
私鑰只在手機（iCloud 鑰匙圈）裡，電腦只存公鑰；別人拿到網址也沒有私鑰，簽不出來。

同一個 Apple ID 的 iPhone、iPad 會透過 iCloud 鑰匙圈共用通行金鑰，光靠通行金鑰分不出是哪台。
所以配對時每台裝置再產生一把「裝置鑰匙」，只存在那台裝置的瀏覽器裡（不會同步），電腦只存它的雜湊；
解鎖要通行金鑰簽名＋這台的裝置鑰匙都對，才算是這台裝置。
"""
import base64
import hashlib
import json
import os
import secrets
import struct
import threading
import time

from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec, padding, rsa

HERE = os.path.dirname(os.path.abspath(__file__))
PHONES = os.path.join(HERE, "data", "phones.json")
LOCK = threading.Lock()
PAIR_SECONDS = 300


def b64u(b):
    return base64.urlsafe_b64encode(b).decode("ascii").rstrip("=")


def unb64u(s):
    s = str(s)
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


def sha(b):
    return hashlib.sha256(b).digest()


# ---------------------------------------------------------------- 資料檔（設定頁面和看檔 App 是兩個程式，都讀寫這個檔）
def load():
    try:
        with open(PHONES, encoding="utf-8") as f:
            d = json.load(f)
    except (OSError, ValueError):
        d = {}
    d.setdefault("phones", [])
    d.setdefault("pairs", {})
    now = time.time()
    d["pairs"] = {k: v for k, v in d["pairs"].items() if v > now}
    return d


def save(d):
    os.makedirs(os.path.dirname(PHONES), exist_ok=True)
    tmp = PHONES + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(d, f, ensure_ascii=False, indent=1)
    os.replace(tmp, PHONES)


CODE_CHARS = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"    # 沒有 0/O、1/I，手打也不會看錯


def norm_code(code):
    return "".join(ch for ch in str(code or "").upper() if ch in CODE_CHARS)


def new_pair_code():
    """10 碼（約 50 位元），5 分鐘、用一次就作廢、同時只有一組；看檔 App 那邊另外限制猜錯次數"""
    code = "".join(secrets.choice(CODE_CHARS) for _ in range(10))
    with LOCK:
        d = load()
        d["pairs"] = {sha(code.encode()).hex(): time.time() + PAIR_SECONDS}   # 同時只有一組有效
        save(d)
    return code


def use_pair_code(code):
    """配對碼對了就作廢它（只能用一次）"""
    h = sha(norm_code(code).encode()).hex()
    with LOCK:
        d = load()
        ok = h in d["pairs"]
        if ok:
            d["pairs"].pop(h)
            save(d)
    return ok


def phones():
    return load()["phones"]


def remove_phone(pid):
    with LOCK:
        d = load()
        n = len(d["phones"])
        d["phones"] = [p for p in d["phones"] if p["id"] != pid]
        save(d)
    return len(d["phones"]) < n


def touch(pid):
    with LOCK:
        d = load()
        for p in d["phones"]:
            if p["id"] == pid:
                p["last"] = time.strftime("%Y-%m-%dT%H:%M:%S")
        save(d)


# ---------------------------------------------------------------- CBOR（只解 WebAuthn 會用到的部分）
def cbor(b, i=0):
    ib = b[i]
    major, info = ib >> 5, ib & 31
    i += 1
    if info < 24:
        val = info
    elif info == 24:
        val, i = b[i], i + 1
    elif info == 25:
        val, i = struct.unpack(">H", b[i:i + 2])[0], i + 2
    elif info == 26:
        val, i = struct.unpack(">I", b[i:i + 4])[0], i + 4
    elif info == 27:
        val, i = struct.unpack(">Q", b[i:i + 8])[0], i + 8
    else:
        raise ValueError("不支援的 CBOR")
    if major == 0:
        return val, i
    if major == 1:
        return -1 - val, i
    if major in (2, 3):
        s = b[i:i + val]
        return (s if major == 2 else s.decode("utf-8")), i + val
    if major == 4:
        out = []
        for _ in range(val):
            x, i = cbor(b, i)
            out.append(x)
        return out, i
    if major == 5:
        out = {}
        for _ in range(val):
            k, i = cbor(b, i)
            v, i = cbor(b, i)
            out[k] = v
        return out, i
    if major == 7:
        return {20: False, 21: True, 22: None}.get(info), i
    raise ValueError("不支援的 CBOR")


def parse_auth_data(ad):
    if len(ad) < 37:
        raise ValueError("認證資料太短")
    rp_hash, flags, count = ad[:32], ad[32], struct.unpack(">I", ad[33:37])[0]
    out = {"rp_hash": rp_hash, "up": bool(flags & 1), "uv": bool(flags & 4), "count": count}
    if flags & 0x40:                                     # 有附上新的通行金鑰
        cid_len = struct.unpack(">H", ad[53:55])[0]
        out["cred_id"] = ad[55:55 + cid_len]
        out["cose"], _ = cbor(ad, 55 + cid_len)
    return out


def check_client(client_json, typ, challenge, origin):
    c = json.loads(client_json.decode("utf-8"))
    if c.get("type") != typ:
        raise ValueError("類型不對")
    if not secrets.compare_digest(str(c.get("challenge", "")), b64u(challenge)):
        raise ValueError("挑戰不對")
    if c.get("origin") != origin:
        raise ValueError("來源網址不對")
    if c.get("crossOrigin"):
        raise ValueError("不接受跨網站")


def finish_register(rp_id, origin, challenge, client_b64, att_b64, name, device_key):
    dk = unb64u(device_key or "")
    if len(dk) != 32:
        raise ValueError("裝置鑰匙不對，請重新配對")
    client = unb64u(client_b64)
    check_client(client, "webauthn.create", challenge, origin)
    att, _ = cbor(unb64u(att_b64))
    ad = parse_auth_data(att["authData"])
    if ad["rp_hash"] != sha(rp_id.encode()):
        raise ValueError("網址不對")
    if not ad["up"] or not ad["uv"]:
        raise ValueError("沒有通過手機的身分確認（Face ID、指紋或手機密碼）")
    cose = ad.get("cose") or {}
    alg = cose.get(3)
    if alg == -7 and cose.get(1) == 2 and cose.get(-1) == 1:
        pub = {"alg": -7, "x": b64u(cose[-2]), "y": b64u(cose[-3])}
    elif alg == -257 and cose.get(1) == 3:
        pub = {"alg": -257, "n": b64u(cose[-1]), "e": b64u(cose[-2])}
    else:
        raise ValueError("不支援這種通行金鑰")
    phone = {"id": secrets.token_hex(8), "cred": b64u(ad["cred_id"]), "pub": pub,
             "dev": sha(dk).hex(), "name": str(name or "手機")[:40], "added": time.strftime("%Y-%m-%dT%H:%M:%S"), "last": ""}
    with LOCK:
        d = load()
        d["phones"] = [p for p in d["phones"] if p["cred"] != phone["cred"]] + [phone]
        save(d)
    return phone


def _verify(pub, sig, data):
    if pub["alg"] == -7:
        x, y = int.from_bytes(unb64u(pub["x"]), "big"), int.from_bytes(unb64u(pub["y"]), "big")
        key = ec.EllipticCurvePublicNumbers(x, y, ec.SECP256R1()).public_key()
        key.verify(sig, data, ec.ECDSA(hashes.SHA256()))
    else:
        n, e = int.from_bytes(unb64u(pub["n"]), "big"), int.from_bytes(unb64u(pub["e"]), "big")
        rsa.RSAPublicNumbers(e, n).public_key().verify(sig, data, padding.PKCS1v15(), hashes.SHA256())


def verify_assertion(rp_id, origin, challenge, cred_b64, client_b64, ad_b64, sig_b64, device_key):
    """回傳通過驗證的那台裝置；不通過就丟錯"""
    phone = next((p for p in phones() if secrets.compare_digest(p["cred"], str(cred_b64))), None)
    try:
        dk = unb64u(device_key or "")
    except ValueError:
        dk = b""
    if not phone or not phone.get("dev") or not secrets.compare_digest(phone["dev"], sha(dk).hex()):
        raise ValueError("NOT_PAIRED")           # 沒配對、被取消配對、或拿別台的通行金鑰：都要這台自己配對
    client = unb64u(client_b64)
    check_client(client, "webauthn.get", challenge, origin)
    ad_raw = unb64u(ad_b64)
    ad = parse_auth_data(ad_raw)
    if ad["rp_hash"] != sha(rp_id.encode()):
        raise ValueError("網址不對")
    if not ad["up"] or not ad["uv"]:
        raise ValueError("沒有通過手機的身分確認（Face ID、指紋或手機密碼）")
    try:
        _verify(phone["pub"], unb64u(sig_b64), ad_raw + sha(client))
    except Exception:
        raise ValueError("簽名不對")
    return phone
