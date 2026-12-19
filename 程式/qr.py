# -*- coding: utf-8 -*-
"""最小的 QR Code 產生器（位元組模式、錯誤更正 M、版本 1～10），輸出 SVG。給設定頁面的「加一支手機」用。"""

# 版本 1～10、等級 M：(每塊錯誤更正碼數, [(塊數, 每塊資料碼數), ...])
EC_M = {
    1: (10, [(1, 16)]), 2: (16, [(1, 28)]), 3: (26, [(1, 44)]), 4: (18, [(2, 32)]), 5: (24, [(2, 43)]),
    6: (16, [(4, 27)]), 7: (18, [(4, 31)]), 8: (22, [(2, 38), (2, 39)]), 9: (22, [(3, 36), (2, 37)]),
    10: (26, [(4, 43), (1, 44)]),
}
ALIGN = {1: [], 2: [6, 18], 3: [6, 22], 4: [6, 26], 5: [6, 30], 6: [6, 34], 7: [6, 22, 38], 8: [6, 24, 42],
         9: [6, 26, 46], 10: [6, 28, 50]}

# GF(256) 運算
EXP, LOG = [0] * 512, [0] * 256
_x = 1
for _i in range(255):
    EXP[_i] = _x
    LOG[_x] = _i
    _x <<= 1
    if _x & 0x100:
        _x ^= 0x11D
for _i in range(255, 512):
    EXP[_i] = EXP[_i - 255]


def gmul(a, b):
    return 0 if a == 0 or b == 0 else EXP[LOG[a] + LOG[b]]


def rs_ec(data, n):
    gen = [1]
    for i in range(n):
        gen = [a ^ b for a, b in zip(gen + [0], [0] + [gmul(g, EXP[i]) for g in gen])]
    rem = list(data) + [0] * n
    for i in range(len(data)):
        c = rem[i]
        if c:
            for j in range(1, len(gen)):
                rem[i + j] ^= gmul(gen[j], c)
    return rem[len(data):]


def bch(value, poly, bits):
    v = value << (poly.bit_length() - 1)
    while v.bit_length() >= poly.bit_length():
        v ^= poly << (v.bit_length() - poly.bit_length())
    return (value << (poly.bit_length() - 1)) | v


def format_bits(mask):            # 等級 M 的指標是 00
    return bch((0b00 << 3) | mask, 0b10100110111, 10) ^ 0b101010000010010


def version_bits(ver):
    return bch(ver, 0b1111100100101, 12)


def encode(text):
    data = text.encode("utf-8")
    for ver in range(1, 11):
        ecn, groups = EC_M[ver]
        cap = sum(n * k for n, k in groups)
        cnt_bits = 8 if ver < 10 else 16
        if 4 + cnt_bits + 8 * len(data) <= cap * 8:
            break
    else:
        raise ValueError("內容太長，QR Code 放不下")
    bits = [0, 1, 0, 0] + [(len(data) >> i) & 1 for i in range(cnt_bits - 1, -1, -1)]
    for b in data:
        bits += [(b >> i) & 1 for i in range(7, -1, -1)]
    bits += [0] * min(4, cap * 8 - len(bits))
    bits += [0] * (-len(bits) % 8)
    words = [int("".join(map(str, bits[i:i + 8])), 2) for i in range(0, len(bits), 8)]
    pad = [0xEC, 0x11]
    while len(words) < cap:
        words.append(pad[(len(words) - len(bits) // 8) % 2])
    blocks, pos = [], 0
    for n, k in groups:
        for _ in range(n):
            blocks.append(words[pos:pos + k])
            pos += k
    ecs = [rs_ec(b, ecn) for b in blocks]
    final = []
    for i in range(max(len(b) for b in blocks)):
        final += [b[i] for b in blocks if i < len(b)]
    for i in range(ecn):
        final += [e[i] for e in ecs]
    return ver, final


def matrix(text):
    ver, words = encode(text)
    size = 17 + 4 * ver
    m = [[None] * size for _ in range(size)]

    def finder(r, c):
        for dr in range(-1, 8):
            for dc in range(-1, 8):
                rr, cc = r + dr, c + dc
                if 0 <= rr < size and 0 <= cc < size:
                    on = (0 <= dr <= 6 and dc in (0, 6)) or (0 <= dc <= 6 and dr in (0, 6)) or (2 <= dr <= 4 and 2 <= dc <= 4)
                    m[rr][cc] = 1 if on else 0
    finder(0, 0)
    finder(0, size - 7)
    finder(size - 7, 0)
    for i in range(8, size - 8):                           # 時序線
        m[6][i] = m[i][6] = 1 if i % 2 == 0 else 0
    pts = ALIGN[ver]
    last = len(pts) - 1
    for ia, r in enumerate(pts):
        for ib, c in enumerate(pts):
            if (ia, ib) in ((0, 0), (0, last), (last, 0)):      # 跟三個大方塊重疊的不畫
                continue
            for dr in range(-2, 3):
                for dc in range(-2, 3):
                    m[r + dr][c + dc] = 1 if max(abs(dr), abs(dc)) != 1 else 0
    m[size - 8][8] = 1                                     # 固定的黑點
    reserved = set()
    for i in range(9):
        reserved.add((8, i))
        reserved.add((i, 8))
    for i in range(8):
        reserved.add((8, size - 1 - i))
        reserved.add((size - 1 - i, 8))
    if ver >= 7:
        for i in range(6):
            for j in range(3):
                reserved.add((i, size - 11 + j))
                reserved.add((size - 11 + j, i))
    data_bits = []
    for w in words:
        data_bits += [(w >> i) & 1 for i in range(7, -1, -1)]
    cells, up, c = [], True, size - 1
    while c > 0:
        if c == 6:
            c -= 1
        rows = range(size - 1, -1, -1) if up else range(size)
        for r in rows:
            for cc in (c, c - 1):
                if m[r][cc] is None and (r, cc) not in reserved:
                    cells.append((r, cc))
        up = not up
        c -= 2
    masks = [lambda r, c: (r + c) % 2 == 0, lambda r, c: r % 2 == 0, lambda r, c: c % 3 == 0,
             lambda r, c: (r + c) % 3 == 0, lambda r, c: (r // 2 + c // 3) % 2 == 0,
             lambda r, c: (r * c) % 2 + (r * c) % 3 == 0, lambda r, c: ((r * c) % 2 + (r * c) % 3) % 2 == 0,
             lambda r, c: ((r + c) % 2 + (r * c) % 3) % 2 == 0]
    best = None
    for k, fn in enumerate(masks):
        g = [row[:] for row in m]
        for i, (r, cc) in enumerate(cells):
            b = data_bits[i] if i < len(data_bits) else 0
            g[r][cc] = b ^ (1 if fn(r, cc) else 0)
        place_format(g, size, format_bits(k), ver)
        score = penalty(g, size)
        if best is None or score < best[0]:
            best = (score, g)
    return best[1]


def place_format(g, size, f, ver):
    """位置照 ISO 18004（同 Nayuki 的實作）；g[列][行]，第 0 位是最低位"""
    bit = lambda i: (f >> i) & 1
    for i in range(6):
        g[i][8] = bit(i)
    g[7][8] = bit(6)
    g[8][8] = bit(7)
    g[8][7] = bit(8)
    for i in range(9, 15):
        g[8][14 - i] = bit(i)
    for i in range(8):
        g[8][size - 1 - i] = bit(i)
    for i in range(8, 15):
        g[size - 15 + i][8] = bit(i)
    g[size - 8][8] = 1
    if ver >= 7:
        v = version_bits(ver)
        for i in range(18):
            b = (v >> i) & 1
            g[i // 3][size - 11 + i % 3] = b
            g[size - 11 + i % 3][i // 3] = b


def penalty(g, size):
    s = 0
    for lines in (g, list(zip(*g))):
        for row in lines:
            run, prev = 0, None
            for v in row:
                if v == prev:
                    run += 1
                else:
                    if run >= 5:
                        s += run - 2
                    run, prev = 1, v
            if run >= 5:
                s += run - 2
            txt = "".join(map(str, row))
            s += 40 * (txt.count("10111010000") + txt.count("00001011101"))
    for r in range(size - 1):
        for c in range(size - 1):
            if g[r][c] == g[r][c + 1] == g[r + 1][c] == g[r + 1][c + 1]:
                s += 3
    dark = sum(map(sum, g))
    s += abs(dark * 100 // (size * size) - 50) // 5 * 10
    return s


def svg(text, px=6, quiet=4):
    g = matrix(text)
    n = len(g)
    w = (n + 2 * quiet) * px
    rects = "".join(f'<rect x="{(c + quiet) * px}" y="{(r + quiet) * px}" width="{px}" height="{px}"/>'
                    for r in range(n) for c in range(n) if g[r][c])
    return (f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {w} {w}" width="{w}" height="{w}" shape-rendering="crispEdges">'
            f'<rect width="{w}" height="{w}" fill="#fff"/><g fill="#000">{rects}</g></svg>')
