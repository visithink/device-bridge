"""纯 Python 二维码生成（QR Model 2，Byte 模式，ECC M，版本 1-10）。

只依赖标准库，供板端 AI 配对页把一次性地址渲染成屏幕上的二维码。
"""
from __future__ import annotations

from typing import Any

# 版本 -> (每块纠错码字数, 组1块数, 组1数据字数, 组2块数, 组2数据字数)，纠错等级 M
_ECC_M: dict[int, tuple[int, int, int, int, int]] = {
    1: (10, 1, 16, 0, 0),
    2: (16, 1, 28, 0, 0),
    3: (26, 1, 44, 0, 0),
    4: (18, 2, 32, 0, 0),
    5: (24, 2, 43, 0, 0),
    6: (16, 4, 27, 0, 0),
    7: (18, 4, 31, 0, 0),
    8: (22, 2, 38, 2, 39),
    9: (22, 3, 36, 2, 37),
    10: (26, 4, 43, 1, 44),
}

_ALIGN: dict[int, list[int]] = {
    1: [],
    2: [6, 18],
    3: [6, 22],
    4: [6, 26],
    5: [6, 30],
    6: [6, 34],
    7: [6, 22, 38],
    8: [6, 24, 42],
    9: [6, 26, 46],
    10: [6, 28, 50],
}

# GF(256) 表，本原多项式 0x11D
_GF_EXP = [0] * 512
_GF_LOG = [0] * 256
_x = 1
for _i in range(255):
    _GF_EXP[_i] = _x
    _GF_LOG[_x] = _i
    _x <<= 1
    if _x & 0x100:
        _x ^= 0x11D
for _i in range(255, 512):
    _GF_EXP[_i] = _GF_EXP[_i - 255]


def _gf_mul(a: int, b: int) -> int:
    if a == 0 or b == 0:
        return 0
    return _GF_EXP[_GF_LOG[a] + _GF_LOG[b]]


def _rs_generator(degree: int) -> list[int]:
    g = [1]
    root = 1
    for _ in range(degree):
        nxt = [0] * (len(g) + 1)
        for j, c in enumerate(g):
            nxt[j] ^= c
            nxt[j + 1] ^= _gf_mul(c, root)
        g = nxt
        root = _gf_mul(root, 2)
    return g


def _rs_remainder(data: list[int], degree: int) -> list[int]:
    gen = _rs_generator(degree)
    rem = list(data) + [0] * degree
    for i in range(len(data)):
        factor = rem[i]
        if factor:
            for j in range(1, len(gen)):
                rem[i + j] ^= _gf_mul(gen[j], factor)
    return rem[len(data):]


def _byte_capacity(version: int) -> int:
    _, b1, d1, b2, d2 = _ECC_M[version]
    data_cw = b1 * d1 + b2 * d2
    count_bits = 8 if version <= 9 else 16
    return (data_cw * 8 - 4 - count_bits) // 8


def _pick_version(nbytes: int) -> int:
    for v in sorted(_ECC_M):
        if nbytes <= _byte_capacity(v):
            return v
    raise ValueError("二维码内容过长")


def _data_codewords(payload: bytes, version: int) -> list[int]:
    _, b1, d1, b2, d2 = _ECC_M[version]
    capacity = b1 * d1 + b2 * d2
    bits: list[int] = []

    def push(value: int, nbits: int) -> None:
        for k in range(nbits - 1, -1, -1):
            bits.append((value >> k) & 1)

    push(0b0100, 4)  # Byte mode
    push(len(payload), 8 if version <= 9 else 16)
    for b in payload:
        push(b, 8)
    cap_bits = capacity * 8
    term = min(4, cap_bits - len(bits))
    push(0, term)
    while len(bits) % 8:
        bits.append(0)
    out: list[int] = []
    for i in range(0, len(bits), 8):
        v = 0
        for b in bits[i:i + 8]:
            v = (v << 1) | b
        out.append(v)
    pad = [0xEC, 0x11]
    k = 0
    while len(out) < capacity:
        out.append(pad[k & 1])
        k += 1
    return out


def _interleave(data: list[int], version: int) -> list[int]:
    ecc_len, b1, d1, b2, d2 = _ECC_M[version]
    blocks: list[tuple[list[int], list[int]]] = []
    pos = 0
    for count, size in ((b1, d1), (b2, d2)):
        for _ in range(count):
            chunk = data[pos:pos + size]
            pos += size
            blocks.append((chunk, _rs_remainder(chunk, ecc_len)))
    result: list[int] = []
    max_data = max(len(b[0]) for b in blocks)
    for i in range(max_data):
        for chunk, _ in blocks:
            if i < len(chunk):
                result.append(chunk[i])
    for i in range(ecc_len):
        for _, ecc in blocks:
            result.append(ecc[i])
    return result


def _format_bits(mask: int) -> int:
    # ECC M 的 2 位等级码为 00
    data = (0b00 << 3) | (mask & 0x7)
    rem = data
    for _ in range(10):
        rem = (rem << 1) ^ ((rem >> 9) * 0x537)
    return ((data << 10) | rem) ^ 0x5412


def _version_bits(version: int) -> int:
    rem = version
    for _ in range(12):
        rem = (rem << 1) ^ ((rem >> 11) * 0x1F25)
    return (version << 12) | rem


def _mask_bit(mask: int, r: int, c: int) -> bool:
    if mask == 0:
        return (r + c) % 2 == 0
    if mask == 1:
        return r % 2 == 0
    if mask == 2:
        return c % 3 == 0
    if mask == 3:
        return (r + c) % 3 == 0
    if mask == 4:
        return (r // 2 + c // 3) % 2 == 0
    if mask == 5:
        return (r * c) % 2 + (r * c) % 3 == 0
    if mask == 6:
        return ((r * c) % 2 + (r * c) % 3) % 2 == 0
    return ((r + c) % 2 + (r * c) % 3) % 2 == 0


def _build(version: int, codewords: list[int], mask: int) -> tuple[list[list[int]], list[list[bool]]]:
    size = 17 + 4 * version
    mat = [[0] * size for _ in range(size)]
    func = [[False] * size for _ in range(size)]

    def put(r: int, c: int, v: int, mark: bool = True) -> None:
        if 0 <= r < size and 0 <= c < size:
            mat[r][c] = 1 if v else 0
            if mark:
                func[r][c] = True

    def put_finder(top: int, left: int) -> None:
        for dr in range(-1, 8):
            for dc in range(-1, 8):
                r, c = top + dr, left + dc
                if not (0 <= r < size and 0 <= c < size):
                    continue
                inside = 0 <= dr <= 6 and 0 <= dc <= 6
                dark = inside and (dr in (0, 6) or dc in (0, 6) or (2 <= dr <= 4 and 2 <= dc <= 4))
                put(r, c, 1 if dark else 0)

    put_finder(0, 0)
    put_finder(0, size - 7)
    put_finder(size - 7, 0)

    # 定时图案
    for i in range(8, size - 8):
        if not func[6][i]:
            put(6, i, 1 if i % 2 == 0 else 0)
        if not func[i][6]:
            put(i, 6, 1 if i % 2 == 0 else 0)

    # 对齐图案
    aligns = _ALIGN[version]
    last = len(aligns) - 1
    for i, row_c in enumerate(aligns):
        for j, col_c in enumerate(aligns):
            if (i == 0 and j == 0) or (i == 0 and j == last) or (i == last and j == 0):
                continue
            for dr in range(-2, 3):
                for dc in range(-2, 3):
                    dist = max(abs(dr), abs(dc))
                    put(row_c + dr, col_c + dc, 1 if dist != 1 else 0)

    # 预留格式信息区域 + 固定暗模块
    for i in range(9):
        if i != 6:
            put(8, i, 0)
            put(i, 8, 0)
    for i in range(8):
        put(8, size - 1 - i, 0)
    for i in range(8):
        put(size - 1 - i, 8, 0)
    put(size - 8, 8, 1)

    # 版本信息（v7+）
    if version >= 7:
        bits = _version_bits(version)
        for i in range(18):
            bit = (bits >> i) & 1
            a = size - 11 + i % 3
            b = i // 3
            put(a, b, bit)
            put(b, a, bit)

    # 数据位按 Z 字形填入，同时应用掩码
    full_bits = len(codewords) * 8
    idx = 0
    for base_right in range(size - 1, 0, -2):
        right = base_right - 1 if base_right <= 6 else base_right
        upward = ((right + 1) & 2) == 0
        for vert in range(size):
            r = size - 1 - vert if upward else vert
            for j in range(2):
                c = right - j
                if func[r][c]:
                    continue
                if idx < full_bits:
                    bit = (codewords[idx >> 3] >> (7 - (idx & 7))) & 1
                    idx += 1
                else:
                    bit = 0
                if _mask_bit(mask, r, c):
                    bit ^= 1
                mat[r][c] = bit

    # 写入格式信息（两份）与暗模块
    fbits = _format_bits(mask)
    for i in range(6):
        put(i, 8, (fbits >> i) & 1, mark=False)
    put(7, 8, (fbits >> 6) & 1, mark=False)
    put(8, 8, (fbits >> 7) & 1, mark=False)
    put(8, 7, (fbits >> 8) & 1, mark=False)
    for i in range(9, 15):
        put(8, 14 - i, (fbits >> i) & 1, mark=False)
    for i in range(8):
        put(8, size - 1 - i, (fbits >> i) & 1, mark=False)
    for i in range(8, 15):
        put(size - 15 + i, 8, (fbits >> i) & 1, mark=False)
    put(size - 8, 8, 1, mark=False)
    return mat, func


def _penalty(mat: list[list[int]]) -> int:
    n = len(mat)
    score = 0
    # 规则1：同色连续 >=5
    for line in list(mat) + [[mat[r][c] for r in range(n)] for c in range(n)]:
        run = 1
        for i in range(1, n):
            if line[i] == line[i - 1]:
                run += 1
            else:
                if run >= 5:
                    score += 3 + (run - 5)
                run = 1
        if run >= 5:
            score += 3 + (run - 5)
    # 规则2：2x2 同色方块
    for r in range(n - 1):
        for c in range(n - 1):
            v = mat[r][c]
            if v == mat[r][c + 1] == mat[r + 1][c] == mat[r + 1][c + 1]:
                score += 3
    # 规则3：类定位符图案
    pat_a = [1, 0, 1, 1, 1, 0, 1, 0, 0, 0, 0]
    pat_b = [0, 0, 0, 0, 1, 0, 1, 1, 1, 0, 1]
    lines: list[list[int]] = []
    for r in range(n):
        lines.append(mat[r])
        lines.append([mat[i][r] for i in range(n)])
    for line in lines:
        for i in range(n - 10):
            seg = line[i:i + 11]
            if seg == pat_a or seg == pat_b:
                score += 40
    # 规则4：黑白比例
    dark = sum(sum(row) for row in mat)
    total = n * n
    k = abs(dark * 100 // total - 50) // 5
    score += k * 10
    return score


def make_qr(text: str, *, mask: int | None = None) -> dict[str, Any]:
    """生成 ECC M 二维码矩阵。返回 {version, size, rows(0/1 字符串), mask}。"""
    payload = str(text).encode("utf-8")
    version = _pick_version(len(payload))
    data = _data_codewords(payload, version)
    codewords = _interleave(data, version)
    if mask is not None:
        m = int(mask) & 7
        mat, _ = _build(version, codewords, m)
        chosen, best = m, mat
    else:
        best = None
        chosen = 0
        best_score = 1 << 30
        for m in range(8):
            mat, _ = _build(version, codewords, m)
            sc = _penalty(mat)
            if sc < best_score:
                best_score, best, chosen = sc, mat, m
    assert best is not None
    size = len(best)
    rows = ["".join("1" if v else "0" for v in row) for row in best]
    return {"version": version, "size": size, "rows": rows, "mask": chosen}


def encode_text(text: str) -> list[str]:
    """兼容便捷接口：返回二维码 0/1 行字符串列表。"""
    return list(make_qr(text)["rows"])