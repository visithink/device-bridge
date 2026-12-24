#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""生成松果灵宠（PineaPet）美化版高清抗锯齿美术素材。

在电脑端用 Pillow 以 3 倍超采样绘制、LANCZOS 降采样抗锯齿，预合成为不依赖运行期 alpha 的 RGB 图片：
  - app/assets/s_<theme>_<form>_<face>_<pose>.jpg : 356×204 舞台精灵图（16 主题 × 4 形态 × 9 表情 × 2 呼吸帧，从 612×340 全舞台母图裁切）
  - app/assets/stage_<theme>_<form>.jpg          : 612×340 陪伴页全舞台背景（春夏秋冬 × 晨昼暮夜 16 主题，圆角与描边烘焙进图）
  - app/assets/bg.jpg                            : 640×480 全局深海军蓝微渐变氛围底图
  - app/assets/badge.png                 : 36×36 顶栏松果小徽章（底色与 panel 一致，直接平贴无锯齿）
  - app/icon.png                         : 64×64 首页应用图标

运行：python -B pineapet/tools/make_assets.py
"""
from __future__ import annotations

import math
import random
from pathlib import Path
from PIL import Image, ImageChops, ImageDraw, ImageFilter

ROOT = Path(__file__).resolve().parents[1]
APP_DIR = ROOT / "app"
ASSETS_DIR = APP_DIR / "assets"
PREVIEW_DIR = ROOT / "tools" / "previews"

S = 3  # 超采样倍数

SCENE_W, SCENE_H = 356, 204
PANEL_RGB = (19, 31, 48)      # 与 main.py PALETTE_RGB["panel"] 一致

STAGE_THEMES = {
    1: {"glow": (251, 191, 36), "tint": (54, 38, 30), "ring": (251, 191, 36), "name": "sprout"},
    2: {"glow": (45, 212, 191), "tint": (24, 52, 62), "ring": (45, 212, 191), "name": "sprite"},
    3: {"glow": (167, 139, 250), "tint": (42, 34, 74), "ring": (167, 139, 250), "name": "guardian"},
    4: {"glow": (255, 214, 92), "tint": (66, 48, 26), "ring": (255, 214, 92), "name": "sage"},
}

FACES = ("happy", "calm", "excited", "hungry", "tired", "sleepy", "miss", "blink", "listening")


# ---------------------------------------------------------------------------
# 基础缩放绘图工具
# ---------------------------------------------------------------------------
def _b(box, s=S):
    return tuple(int(round(v * s)) for v in box)


def _pts(pts, s=S):
    return [(int(round(x * s)), int(round(y * s))) for x, y in pts]


def oval(d, cx, cy, rx, ry, fill, outline=None, width=1):
    d.ellipse(_b((cx - rx, cy - ry, cx + rx, cy + ry)), fill=fill,
              outline=outline, width=max(1, int(width * S)) if outline else 1)


def rrect(d, x, y, w, h, r, fill, outline=None, width=1):
    d.rounded_rectangle(_b((x, y, x + w, y + h)), radius=int(r * S), fill=fill,
                        outline=outline, width=max(1, int(width * S)) if outline else 1)


def poly(d, pts, fill, outline=None, width=1):
    p = _pts(pts)
    d.polygon(p, fill=fill)
    if outline:
        d.line(p + [p[0]], fill=outline, width=max(1, int(width * S)), joint="curve")


def line(d, pts, fill, width=2):
    d.line(_pts(pts), fill=fill, width=max(1, int(width * S)), joint="curve")


def arc(d, cx, cy, rx, ry, start, end, fill, width=2):
    d.arc(_b((cx - rx, cy - ry, cx + rx, cy + ry)), start=start, end=end,
          fill=fill, width=max(1, int(width * S)))


def grad_oval_img(rx, ry, c_top, c_bot, outline=None, ow=2):
    """生成一张带上下线性渐变的椭圆 RGBA 图层（3x 超采样），可直接 alpha 粘贴。"""
    W, H = int((2 * rx + 2 * ow + 4) * S), int((2 * ry + 2 * ow + 4) * S)
    gx0, gy0 = ow + 2, ow + 2
    cx, cy = W // 2, H // 2
    mask = Image.new("L", (W, H), 0)
    md = ImageDraw.Draw(mask)
    md.ellipse((int(gx0 * S), int(gy0 * S), int((gx0 + 2 * rx) * S), int((gy0 + 2 * ry) * S)), fill=255)

    grad = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    gd = ImageDraw.Draw(grad)
    for yy in range(H):
        t = max(0.0, min(1.0, (yy - gy0 * S) / max(1, 2 * ry * S)))
        col = tuple(int(c_top[i] + (c_bot[i] - c_top[i]) * t) for i in range(3)) + (255,)
        gd.line([(0, yy), (W, yy)], fill=col)
    grad.putalpha(mask)

    out = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    out.alpha_composite(grad)
    if outline is not None:
        od = ImageDraw.Draw(out)
        od.ellipse((int(gx0 * S), int(gy0 * S), int((gx0 + 2 * rx) * S), int((gy0 + 2 * ry) * S)),
                   outline=outline + (255,) if len(outline) == 3 else outline, width=max(1, int(ow * S)))
    return out, (cx, cy)


def paste_layer(dst, layer, cx, cy, alpha=255):
    x = int(round(cx * S - layer.width / 2))
    y = int(round(cy * S - layer.height / 2))
    if alpha != 255:
        layer = layer.copy()
        r, g, b, a = layer.split()
        a = a.point(lambda v: int(v * alpha / 255))
        layer = Image.merge("RGBA", (r, g, b, a))
    dst.alpha_composite(layer, (x, y))


def soft_glow(size_wh, cx, cy, rx, ry, color, alpha, blur):
    w, h = int(size_wh[0] * S), int(size_wh[1] * S)
    lay = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    d = ImageDraw.Draw(lay)
    d.ellipse(_b((cx - rx, cy - ry, cx + rx, cy + ry)), fill=tuple(color) + (alpha,))
    return lay.filter(ImageFilter.GaussianBlur(blur * S))


# ---------------------------------------------------------------------------
# 3.5.1 全舞台背景（612×340，铺满陪伴页整块舞台，不再只在精灵 356×204 小视口里铺底）
# 画面：夜晚松果森林空地——星空 / 弯月 / 远山 / 松林剪影 / 左右大松树与暖灯 /
#       顶部串灯 / 苔藓草地 / 蘑菇野花 / 松果篮 / 木路牌 / 萤火虫，中央留给宠物光环。
# 精灵图 s_*.jpg 与舞台底图 stage_<form>.jpg 从同一张 3x 超采样母图裁切，位置像素对齐，
# 运行期只需两次不透明 JPEG 绘制（无 alpha 依赖），接缝不可见。
# ---------------------------------------------------------------------------
STAGE_W, STAGE_H = 612, 340
SCENE_OX, SCENE_OY = 128, 30      # 精灵视口在舞台内的左上角（== main.py 142-14, 76-46）
STAGE_BG_RGB = (10, 17, 30)       # 圆角外露出色 == main.py PALETTE_RGB["bg"]
STAGE_BORDER_RGB = (43, 67, 92)   # 圆角描边 == main.py PALETTE_RGB["border"]
STAGE_RADIUS = 14


def _quad_pts(p0, p1, p2, n=28):
    out = []
    for i in range(n + 1):
        t = i / float(n)
        a, b, c = (1 - t) * (1 - t), 2 * t * (1 - t), t * t
        out.append((a * p0[0] + b * p1[0] + c * p2[0], a * p0[1] + b * p1[1] + c * p2[1]))
    return out


def _bough(d, cx, cy, rx, ry, c_dark, c_mid, c_hi):
    """松枝团：三层椭圆叠出受光体积。"""
    oval(d, cx, cy, rx, ry, c_dark)
    oval(d, cx - rx * 0.08, cy - ry * 0.18, rx * 0.84, ry * 0.74, c_mid)
    oval(d, cx - rx * 0.18, cy - ry * 0.32, rx * 0.52, ry * 0.42, c_hi)


def _pine_sil(d, x, base_y, h, w, col):
    """远景松树剪影：三层三角 + 细树干。"""
    for t0, t1, wf in ((0.02, 0.46, 0.58), (0.30, 0.74, 0.82), (0.56, 1.0, 1.0)):
        yt = base_y - h + t0 * h
        yb = base_y - h + t1 * h
        half = w * wf * 0.5
        poly(d, [(x, yt), (x - half, yb), (x + half, yb)], col)
    line(d, [(x, base_y - h * 0.18), (x, base_y + 2)], col, width=1.4)


def _ground_edge(x):
    """草地土丘上缘的 y 坐标（中心 204，两侧渐低到约 246）。"""
    dx = (x - STAGE_W * 0.5) / 370.0
    dx = max(-0.98, min(0.98, dx))
    return 300.0 - 96.0 * math.sqrt(1.0 - dx * dx)


SEASONS = ("spring", "summer", "autumn", "winter")
DAYPARTS = ("morning", "day", "dusk", "night")
STAGE_THEME_KEYS = tuple(f"{s}_{d}" for s in SEASONS for d in DAYPARTS)

# 季节基础色（按白天自然光设计，再随时段整体调色）
SEASON_BASE = {
    "spring": {
        "far_hill": (104, 138, 118), "far_pine": (56, 106, 82),
        "near_hill": (72, 120, 84), "near_pine": (40, 92, 64),
        "bough": ((24, 78, 50), (40, 108, 68), (66, 140, 86)),
        "grass": ((68, 136, 82), (84, 156, 94), (102, 174, 102), (124, 192, 112)),
        "path": (132, 172, 110), "tuft": (54, 124, 74),
        "caps": "blossom", "flower": True, "snow": False, "leaves": False, "fireflies": 4,
    },
    "summer": {
        "far_hill": (72, 124, 116), "far_pine": (34, 86, 70),
        "near_hill": (44, 104, 78), "near_pine": (24, 74, 54),
        "bough": ((14, 58, 44), (24, 82, 58), (42, 108, 72)),
        "grass": ((44, 112, 72), (58, 132, 82), (74, 152, 90), (94, 172, 98)),
        "path": (104, 146, 86), "tuft": (34, 96, 62),
        "caps": "lush", "flower": True, "snow": False, "leaves": False, "fireflies": 10,
    },
    "autumn": {
        "far_hill": (116, 102, 104), "far_pine": (104, 76, 54),
        "near_hill": (106, 86, 62), "near_pine": (82, 60, 42),
        "bough": ((92, 52, 30), (128, 74, 36), (166, 102, 44)),
        "grass": ((112, 96, 48), (132, 114, 54), (152, 132, 62), (176, 150, 72)),
        "path": (146, 124, 72), "tuft": (98, 82, 42),
        "caps": "autumn", "flower": False, "snow": False, "leaves": True, "fireflies": 3,
    },
    "winter": {
        "far_hill": (142, 170, 200), "far_pine": (34, 62, 76),
        "near_hill": (160, 184, 208), "near_pine": (24, 48, 62),
        "bough": ((18, 46, 50), (30, 68, 66), (48, 92, 84)),
        "grass": ((198, 214, 232), (218, 230, 244), (236, 244, 252), (248, 252, 255)),
        "path": (224, 234, 246), "tuft": (166, 190, 212),
        "caps": "snow", "flower": False, "snow": True, "leaves": False, "fireflies": 0,
    },
}


def _mix(a, b, t):
    return tuple(int(round(a[i] + (b[i] - a[i]) * t)) for i in range(3))


def _dp_adj(col, daypart, kind="normal"):
    """把白天自然色按时段调成晨光 / 白天 / 晚霞 / 夜晚。"""
    if daypart == "morning":
        t = {"far": 0.32, "snow": 0.08}.get(kind, 0.16)
        return _mix(col, (252, 250, 248), t)
    if daypart == "day":
        return col
    if daypart == "dusk":
        t = {"far": 0.18, "snow": 0.16}.get(kind, 0.26)
        return _mix(col, (64, 42, 62), t)
    # night
    t = {"far": 0.52, "snow": 0.34}.get(kind, 0.58)
    return _mix(col, (10, 20, 34), t)


def _sky_stops(season, daypart):
    if daypart == "night":
        return ((0, (9, 18, 36)), (108, (13, 27, 49)), (204, (21, 43, 64)),
                (246, (17, 34, 48)), (340, (12, 24, 36)))
    if daypart == "dusk":
        return ((0, (40, 36, 86)), (108, (104, 62, 112)), (204, (210, 114, 102)),
                (246, (246, 168, 112)), (340, (116, 94, 90)))
    if daypart == "morning":
        base = [(0, (114, 166, 214)), (108, (174, 212, 238)), (204, (242, 247, 248)),
                (246, (226, 240, 240)), (340, (206, 228, 226))]
        horizon = {
            "spring": ((253, 236, 240), (248, 230, 236), (234, 218, 222)),
            "summer": ((252, 246, 228), (244, 238, 216), (228, 226, 204)),
            "autumn": ((252, 240, 216), (244, 224, 194), (228, 210, 182)),
            "winter": ((250, 252, 253), (238, 246, 248), (220, 236, 240)),
        }[season]
        base[2] = (204, horizon[0])
        base[3] = (246, horizon[1])
        base[4] = (340, horizon[2])
        return tuple(base)
    # day
    base = [(0, (66, 146, 218)), (108, (122, 190, 236)), (204, (192, 226, 246)),
            (246, (204, 232, 236)), (340, (188, 222, 220))]
    horizon = {
        "spring": ((208, 232, 244), (214, 238, 240), (198, 226, 222)),
        "summer": ((184, 224, 246), (196, 234, 240), (180, 224, 220)),
        "autumn": ((236, 226, 198), (232, 220, 190), (214, 202, 174)),
        "winter": ((214, 234, 248), (218, 238, 242), (200, 226, 232)),
    }[season]
    base[2] = (204, horizon[0])
    base[3] = (246, horizon[1])
    base[4] = (340, horizon[2])
    return tuple(base)


def make_scene_bg(form: int, season: str = "winter", daypart: str = "night") -> Image.Image:
    """生成一张 612×340 全舞台场景（3× 超采样）：
    四季（春樱/夏萤/秋叶/冬雪）× 四时段（晨/昼/暮/夜），中央留给宠物形态主题光环。"""
    season = season if season in SEASONS else "winter"
    daypart = daypart if daypart in DAYPARTS else "night"
    base = SEASON_BASE[season]
    th = STAGE_THEMES[form]
    W, H = STAGE_W * S, STAGE_H * S
    img = Image.new("RGBA", (W, H), (10, 20, 38, 255))
    d = ImageDraw.Draw(img)
    rng = random.Random(202612 + SEASONS.index(season) * 17 + DAYPARTS.index(daypart) * 7 + form)

    bright = daypart in ("morning", "day")
    is_night = daypart == "night"
    is_dusk = daypart == "dusk"

    # 1) 天空纵向渐变
    stops = _sky_stops(season, daypart)
    for y in range(H):
        yy = y / float(S)
        col = stops[-1][1] + (255,)
        for i in range(len(stops) - 1):
            y0, c0 = stops[i]
            y1, c1 = stops[i + 1]
            if y0 <= yy <= y1:
                t = (yy - y0) / float(y1 - y0)
                col = tuple(int(c0[k] + (c1[k] - c0[k]) * t) for k in range(3)) + (255,)
                break
        d.line([(0, y), (W, y)], fill=col)

    # 2) 大气光
    if is_night:
        img.alpha_composite(soft_glow((STAGE_W, STAGE_H), 438, 62, 150, 92, (56, 189, 248), 24, 34))
        lamp_glow = 22 if season != "winter" else 18
        img.alpha_composite(soft_glow((STAGE_W, STAGE_H), 84, 118, 112, 118, (251, 191, 36), lamp_glow, 34))
        img.alpha_composite(soft_glow((STAGE_W, STAGE_H), 306, 206, 270, 40, (72, 152, 162), 22, 20))
    elif is_dusk:
        img.alpha_composite(soft_glow((STAGE_W, STAGE_H), 466, 164, 170, 90, (255, 148, 92), 74, 34))
        img.alpha_composite(soft_glow((STAGE_W, STAGE_H), 84, 118, 104, 112, (251, 191, 36), 18, 34))
        img.alpha_composite(soft_glow((STAGE_W, STAGE_H), 306, 206, 270, 44, (255, 170, 130), 30, 22))
    elif daypart == "morning":
        img.alpha_composite(soft_glow((STAGE_W, STAGE_H), 462, 78, 140, 86, (255, 224, 170), 54, 34))
        img.alpha_composite(soft_glow((STAGE_W, STAGE_H), 306, 206, 280, 44, (255, 250, 240), 40, 22))
    else:
        img.alpha_composite(soft_glow((STAGE_W, STAGE_H), 470, 58, 150, 90, (255, 244, 196), 58, 34))
        img.alpha_composite(soft_glow((STAGE_W, STAGE_H), 306, 206, 280, 44, (230, 246, 255), 32, 22))

    # 3) 星空 / 弯月（夜晚）；晚霞余晖（黄昏）；太阳与云（晨/昼）
    if is_night:
        star_lay = Image.new("RGBA", (W, H), (0, 0, 0, 0))
        sd = ImageDraw.Draw(star_lay)
        star_n = 78 if season in ("winter", "summer") else (60 if season == "spring" else 48)
        for _ in range(star_n):
            xs = rng.uniform(6, STAGE_W - 6)
            ys = rng.uniform(4, 190)
            if 205 < xs < 405 and 64 < ys < 205:
                continue
            r = rng.uniform(0.5, 1.35)
            a = rng.randint(70, 170)
            col = rng.choice(((255, 244, 214), (200, 230, 255), (255, 214, 130), (190, 240, 230)))
            sd.ellipse(_b((xs - r, ys - r, xs + r, ys + r)), fill=col + (a,))
        img.alpha_composite(star_lay)
        for sx_, sy_, sr, sc in ((398, 34, 3.4, 120), (472, 88, 2.6, 110), (500, 44, 2.4, 100),
                                 (146, 52, 2.8, 105), (176, 34, 2.2, 90)):
            draw_sparkle4(d, sx_, sy_, sr, (255, 236, 206, sc))
        img.alpha_composite(soft_glow((STAGE_W, STAGE_H), 438, 58, 40, 40, (255, 224, 150), 64, 15))
        moon = Image.new("RGBA", (W, H), (0, 0, 0, 0))
        md = ImageDraw.Draw(moon)
        md.ellipse(_b((438 - 15, 58 - 15, 438 + 15, 58 + 15)), fill=(255, 240, 196, 255))
        md.ellipse(_b((438 - 5, 58 - 21, 438 + 27, 58 + 11)), fill=(0, 0, 0, 0))
        img.alpha_composite(moon.filter(ImageFilter.GaussianBlur(0.3 * S)))
    elif is_dusk:
        # 低垂夕阳 + 晚霞云带
        img.alpha_composite(soft_glow((STAGE_W, STAGE_H), 468, 168, 92, 92, (255, 190, 110), 100, 24))
        sd_lay = Image.new("RGBA", (W, H), (0, 0, 0, 0))
        sdd = ImageDraw.Draw(sd_lay)
        sdd.ellipse(_b((468 - 24, 168 - 24, 468 + 24, 168 + 24)), fill=(255, 214, 138, 255))
        sdd.ellipse(_b((468 - 17, 168 - 19, 468 + 19, 168 + 15)), fill=(255, 244, 206, 255))
        img.alpha_composite(sd_lay.filter(ImageFilter.GaussianBlur(0.8 * S)))
        cloud_lay = Image.new("RGBA", (W, H), (0, 0, 0, 0))
        cld = ImageDraw.Draw(cloud_lay)
        for cx, cy, sc in ((132, 126, 1.1), (340, 148, 0.95), (516, 102, 0.85), (232, 84, 0.7)):
            for ox, oy, rx, ry in ((-22, 4, 20, 9), (0, 0, 26, 12), (24, 5, 18, 8), (4, 8, 32, 8)):
                cld.ellipse(_b((cx + ox * sc - rx * sc, cy + oy * sc - ry * sc,
                                cx + ox * sc + rx * sc, cy + oy * sc + ry * sc)), fill=(255, 196, 168, 140))
        img.alpha_composite(cloud_lay.filter(ImageFilter.GaussianBlur(4.0 * S)))
    else:
        # 晨/昼：太阳 + 软云
        sx0, sy0, sr0 = (462, 78, 17) if daypart == "morning" else (470, 58, 20)
        sun_col = (255, 244, 214) if daypart == "morning" else (255, 250, 218)
        img.alpha_composite(soft_glow((STAGE_W, STAGE_H), sx0, sy0, 62, 62, (255, 220, 140), 90 if daypart == "morning" else 76, 22))
        sun_lay = Image.new("RGBA", (W, H), (0, 0, 0, 0))
        sud = ImageDraw.Draw(sun_lay)
        sud.ellipse(_b((sx0 - sr0, sy0 - sr0, sx0 + sr0, sy0 + sr0)), fill=sun_col + (255,))
        sud.ellipse(_b((sx0 - sr0 - 5, sy0 - sr0 - 5, sx0 + sr0 + 5, sy0 + sr0 + 5)),
                    outline=(255, 236, 180, 110), width=2 * S)
        img.alpha_composite(sun_lay.filter(ImageFilter.GaussianBlur(0.7 * S)))
        cloud_lay = Image.new("RGBA", (W, H), (0, 0, 0, 0))
        cld = ImageDraw.Draw(cloud_lay)
        specs = ((122, 88, 1.05), (296, 126, 0.85), (524, 114, 0.9), (72, 148, 0.65)) if daypart == "morning" \
            else ((112, 80, 1.1), (278, 116, 0.9), (430, 98, 0.8), (558, 136, 0.75))
        ca = 170 if daypart == "morning" else 195
        for cx, cy, sc in specs:
            for ox, oy, rx, ry in ((-22, 4, 20, 10), (0, 0, 26, 13), (24, 5, 18, 9), (4, 8, 32, 9)):
                cld.ellipse(_b((cx + ox * sc - rx * sc, cy + oy * sc - ry * sc,
                                cx + ox * sc + rx * sc, cy + oy * sc + ry * sc)), fill=(255, 255, 255, ca))
        img.alpha_composite(cloud_lay.filter(ImageFilter.GaussianBlur(4.0 * S)))

    # 4) 远山 / 远松林 / 近山 / 第二排松林
    far_hill = _dp_adj(base["far_hill"], daypart, "far")
    far_pine = _dp_adj(base["far_pine"], daypart, "far")
    near_hill = _dp_adj(base["near_hill"], daypart, "far")
    near_pine = _dp_adj(base["near_pine"], daypart, "far")
    poly(d, [(0, 214), (0, 194), (60, 176), (140, 190), (232, 170), (326, 186), (416, 168),
             (500, 182), (562, 174), (612, 188), (612, 232), (0, 232)], far_hill + (255,))
    far_specs = [(10, 22), (34, 30), (58, 24), (84, 34), (112, 26), (140, 32), (176, 22),
                 (212, 28), (248, 20), (290, 26), (330, 22), (372, 28), (410, 20), (446, 30),
                 (482, 24), (514, 32), (546, 24), (578, 30), (602, 22)]
    for i, (px_, ph_) in enumerate(far_specs):
        _pine_sil(d, px_, 204.0 + 4.0 * math.sin(i * 1.3), ph_, ph_ * 0.62, far_pine + (255,))
    poly(d, [(0, 234), (0, 212), (86, 200), (178, 214), (268, 198), (356, 214), (448, 200),
             (540, 214), (612, 204), (612, 244), (0, 244)], near_hill + (255,))
    for i, (px_, ph_) in enumerate(((24, 30), (64, 38), (104, 30), (150, 34), (196, 26), (430, 28),
                                    (470, 36), (512, 30), (552, 36), (592, 28))):
        _pine_sil(d, px_, 224.0, ph_, ph_ * 0.66, near_pine + (255,))

    # 5) 草地/雪地土丘（按季节主色 + 中心提亮 + 浅色小径）
    g0, g1, g2, g3 = (_dp_adj(c, daypart, "snow" if base["snow"] else "normal") for c in base["grass"])
    path_col = _dp_adj(base["path"], daypart, "snow" if base["snow"] else "normal")
    poly(d, [(0, 246)] + [(x, _ground_edge(x)) for x in range(0, STAGE_W + 1, 6)]
         + [(STAGE_W, 246), (STAGE_W, 340), (0, 340)], g0 + (255,))
    oval(d, 306, 292, 300, 72, g1 + (255,))
    oval(d, 306, 280, 236, 56, g2 + (255,))
    oval(d, 306, 266, 168, 38, g3 + (255,))
    oval(d, 306, 258, 104, 15, path_col + (255,))

    # 6) 左右大松树（树干 + 分团松枝 + 季节装饰：雪帽/花簇/秋叶）
    bd, bm, bh = (_dp_adj(c, daypart, "normal") for c in base["bough"])
    snow_cols = (_dp_adj((246, 250, 255), daypart, "snow"), _dp_adj((214, 228, 244), daypart, "snow")) \
        if base["snow"] else None
    caps = base["caps"]

    def bough(cx, cy, rx, ry):
        _bough(d, cx, cy, rx, ry, bd + (255,), bm + (255,), bh + (255,))
        if caps == "snow" and snow_cols:
            shi, smid = snow_cols
            oval(d, cx - rx * 0.02, cy - ry * 0.46, rx * 0.70, ry * 0.30, shi + (240,))
            oval(d, cx + rx * 0.20, cy - ry * 0.26, rx * 0.42, ry * 0.23, smid + (235,))
            oval(d, cx - rx * 0.34, cy - ry * 0.32, rx * 0.28, ry * 0.17, shi + (235,))
        elif caps == "blossom":
            for _ in range(3):
                bx = cx + rng.uniform(-rx * 0.62, rx * 0.62)
                by = cy + rng.uniform(-ry * 0.52, ry * 0.12)
                br = rng.uniform(2.6, 4.2)
                fc = rng.choice(((255, 198, 216), (255, 170, 198), (255, 226, 236), (252, 238, 228)))
                oval(d, bx, by, br, br * 0.82, fc + (255,), outline=(236, 152, 184, 255), width=0.5)
        elif caps == "autumn":
            for _ in range(3):
                bx = cx + rng.uniform(-rx * 0.58, rx * 0.58)
                by = cy + rng.uniform(-ry * 0.42, ry * 0.22)
                fc = rng.choice(((236, 166, 72), (214, 112, 52), (250, 204, 96), (190, 82, 44)))
                oval(d, bx, by, 2.8, 1.8, fc + (255,))
        elif caps == "lush":
            for _ in range(2):
                bx = cx + rng.uniform(-rx * 0.45, rx * 0.45)
                by = cy + rng.uniform(-ry * 0.35, ry * 0.1)
                oval(d, bx, by, 2.2, 3.0, (96, 158, 102, 220))

    trunk_dark = _dp_adj((45, 33, 28), daypart, "normal")
    trunk_hi = _dp_adj((67, 47, 36), daypart, "normal")
    poly(d, [(50, 146), (71, 146), (79, 248), (88, 340), (44, 340), (52, 250), (42, 178)], trunk_dark + (255,))
    poly(d, [(58, 146), (69, 146), (76, 248), (83, 332), (66, 332), (62, 250), (54, 190)], trunk_hi + (255,))
    oval(d, 58, 206, 4.5, 6.5, _dp_adj((28, 20, 18), daypart) + (255,))
    oval(d, 63, 246, 3.2, 5.0, _dp_adj((28, 20, 18), daypart) + (255,))
    poly(d, [(582, 150), (602, 150), (607, 250), (598, 340), (560, 340), (571, 250), (576, 190)], trunk_dark + (255,))
    poly(d, [(583, 150), (591, 150), (585, 250), (578, 332), (566, 332), (574, 250), (578, 196)], trunk_hi + (255,))
    oval(d, 586, 214, 4.2, 6.2, _dp_adj((27, 19, 17), daypart) + (255,))

    left_boughs = ((26, 46, 34, 24), (66, 30, 40, 26), (102, 50, 32, 22),
                   (18, 88, 38, 25), (58, 78, 40, 24), (98, 96, 32, 22),
                   (24, 132, 34, 23), (64, 126, 36, 22), (96, 146, 26, 20),
                   (14, 176, 30, 22), (48, 176, 32, 20),
                   (6, 218, 26, 20), (40, 222, 24, 18))
    for cx, cy, rx, ry in left_boughs:
        bough(cx, cy, rx, ry)
    right_boughs = ((588, 46, 34, 24), (558, 68, 30, 22), (606, 94, 28, 22),
                    (570, 108, 32, 22), (602, 136, 26, 21), (580, 160, 30, 21),
                    (604, 188, 26, 20), (578, 208, 24, 18))
    for cx, cy, rx, ry in right_boughs:
        bough(cx, cy, rx, ry)
    for cx, cy, sr in ((70, 66, 3.0), (20, 104, 2.4), (88, 118, 2.2),
                       (562, 132, 2.6), (594, 96, 2.2), (582, 182, 2.2)):
        if not bright:
            draw_sparkle4(d, cx, cy, sr, (255, 224, 150, 235))
        elif season in ("spring", "summer"):
            draw_sparkle4(d, cx, cy, sr * 0.8, (255, 252, 236, 200))
    for cx, cy in ((34, 152), (106, 168), (112, 106)):
        if caps == "blossom":
            oval(d, cx, cy, 4.6, 4.6, rng.choice(((255, 190, 212), (255, 220, 232))), outline=(230, 140, 174), width=0.6)
            oval(d, cx, cy, 1.8, 1.8, (255, 226, 130))
        elif caps == "autumn":
            oval(d, cx, cy, 4.6, 3.2, (214, 118, 54), outline=(142, 72, 34), width=0.6)
        else:
            oval(d, cx, cy, 4.2, 6.0, (168, 104, 54), outline=(92, 54, 30), width=0.8)
            oval(d, cx - 0.8, cy - 1.2, 2.2, 3.0, (226, 156, 88))
            if caps == "snow" and snow_cols:
                oval(d, cx, cy - 4.4, 5.2, 2.2, snow_cols[0] + (245,))

    # 7) 顶部串灯（夜晚/黄昏亮灯，白天保留小彩灯但减弱灯晕）
    pts = _quad_pts((120, 3), (286, 66), (452, 2), 28)
    line(d, pts, _dp_adj((34, 50, 68), daypart) + (255,), width=1.3)
    bulb_halo = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    bulb_core = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    hd, cd = ImageDraw.Draw(bulb_halo), ImageDraw.Draw(bulb_core)
    bulb_cols = ((255, 206, 110), (128, 236, 210), (255, 244, 214), (255, 176, 96))
    halo_a = 86 if (is_night or is_dusk) else 34
    for i, t in enumerate((0.09, 0.21, 0.33, 0.45, 0.57, 0.69, 0.81, 0.93)):
        bx = (1 - t) * (1 - t) * 120 + 2 * t * (1 - t) * 286 + t * t * 452
        by = (1 - t) * (1 - t) * 3 + 2 * t * (1 - t) * 66 + t * t * 2
        col = bulb_cols[i % len(bulb_cols)]
        hd.ellipse(_b((bx - 7, by + 2 - 7, bx + 7, by + 2 + 7)), fill=col + (halo_a,))
        rrect(cd, bx - 2.2, by - 1.6, 4.4, 3.4, 1.2, (58, 68, 86, 255))
        cd.ellipse(_b((bx - 2.6, by + 0.6, bx + 2.6, by + 5.8)), fill=col + (255,))
    img.alpha_composite(bulb_halo.filter(ImageFilter.GaussianBlur(4.5 * S)))
    img.alpha_composite(bulb_core)

    # 8) 左侧挂灯
    line(d, [(96, 58), (100, 84)], _dp_adj((36, 42, 52), daypart) + (255,), width=1.5)
    if not bright:
        img.alpha_composite(soft_glow((STAGE_W, STAGE_H), 100, 102, 42, 42, (255, 196, 96), 96, 14))
    rrect(d, 92, 79, 16, 8, 3, (118, 76, 34, 255))
    line(d, [(100, 77), (100, 71)], (50, 40, 32, 255), width=1.4)
    rrect(d, 88, 86, 24, 30, 8, (255, 196, 100, 255) if not bright else (222, 184, 120, 255),
          outline=(122, 78, 34, 255), width=1.4)
    line(d, [(90, 92), (110, 92)], (176, 118, 52, 255), width=1.0)
    line(d, [(90, 110), (110, 110)], (176, 118, 52, 255), width=1.0)
    oval(d, 100, 101, 5, 8, (255, 240, 184, 255) if not bright else (246, 228, 186, 255))
    oval(d, 99, 99, 2, 4, (255, 252, 232, 255))
    if caps == "snow" and snow_cols:
        rrect(d, 90, 75, 20, 5, 2.5, snow_cols[0] + (245,))

    # 9) 左下松果篮 / 右下木路牌（季节装饰与积雪）
    rrect(d, 76, 244, 42, 26, 9, (118, 80, 46, 255), outline=(72, 46, 28, 255), width=1.3)
    for yy in (251, 258, 265):
        line(d, [(80, yy), (114, yy)], (86, 56, 34, 255), width=1.0)
    for xx in (88, 100, 112):
        line(d, [(xx, 246), (xx, 268)], (90, 60, 36, 255), width=1.0)
    rrect(d, 72, 239, 50, 8, 4, (150, 104, 60, 255), outline=(72, 46, 28, 255), width=1.2)
    oval(d, 90, 234, 7, 9, (190, 118, 56, 255), outline=(108, 62, 32, 255), width=0.8)
    oval(d, 89, 232, 4, 5, (244, 176, 96, 255))
    oval(d, 105, 235, 6, 8, (170, 102, 48, 255), outline=(108, 62, 32, 255), width=0.8)
    oval(d, 104, 233, 3.5, 4.5, (238, 166, 88, 255))
    if caps == "snow" and snow_cols:
        rrect(d, 72, 234, 50, 7, 3.5, snow_cols[0] + (245,))
    elif caps == "blossom":
        for bx, by, fc in ((82, 231, (255, 190, 212)), (108, 226, (255, 224, 234)), (98, 224, (255, 206, 222))):
            oval(d, bx, by, 4.0, 3.4, fc + (255,), outline=(232, 150, 182, 255), width=0.5)
            oval(d, bx, by, 1.5, 1.3, (255, 226, 130, 255))
    elif caps == "autumn":
        oval(d, 90, 232, 7, 5, (226, 142, 60), outline=(124, 68, 32), width=0.7)
        oval(d, 105, 233, 6, 4.4, (212, 108, 50), outline=(116, 60, 30), width=0.7)
    rrect(d, 504, 232, 8, 62, 3, (88, 58, 36, 255), outline=(52, 34, 22, 255), width=1.0)
    rrect(d, 478, 222, 58, 24, 6, (122, 82, 48, 255), outline=(64, 40, 24, 255), width=1.4)
    rrect(d, 482, 225, 50, 18, 4, (140, 96, 56, 255))
    oval(d, 498, 234, 4.2, 5.4, (240, 170, 88, 255))
    oval(d, 497, 232.5, 2.4, 3, (255, 214, 140, 255))
    poly(d, [(510, 230), (520, 234), (510, 238)], (248, 214, 140, 255))
    if caps == "snow" and snow_cols:
        rrect(d, 478, 217, 58, 7, 3.5, snow_cols[0] + (245,))
        oval(d, 540, 224, 6, 3, snow_cols[1] + (240,))
    elif caps == "blossom":
        oval(d, 530, 224, 4.0, 3.4, (255, 198, 216, 255), outline=(232, 144, 178, 255), width=0.5)

    # 10) 草地边缘草丛 / 野花 / 落叶 / 积雪 / 蘑菇 / 卵石
    tuft_col = _dp_adj(base["tuft"], daypart, "snow" if base["snow"] else "normal") + (255,)
    tuft_alt = _mix(tuft_col[:3], (255, 255, 255), 0.12) + (255,)
    for i, x in enumerate(range(10, STAGE_W - 6, 16)):
        if 200 < x < 412:
            continue
        ey = _ground_edge(x) + 3.5
        hgt = 5.0 + (i % 3) * 1.6
        col = tuft_col if i % 2 == 0 else tuft_alt
        line(d, [(x, ey), (x - 1.6, ey - hgt)], col, width=1.3)
        line(d, [(x + 1.5, ey), (x + 2.2, ey - hgt * 0.8)], col, width=1.2)
        line(d, [(x + 3.0, ey), (x + 5.0, ey - hgt * 0.55)], col, width=1.1)

    if base["flower"]:
        flower_palette = ((255, 214, 140), (244, 146, 176), (255, 244, 220), (255, 170, 198), (186, 230, 255))
        for j, x in enumerate(range(168, 452, 22)):
            ey = _ground_edge(x) + 9
            line(d, [(x, ey), (x, ey - 7)], tuft_col, width=1.2)
            fc = flower_palette[(j + (1 if season == "spring" else 0)) % len(flower_palette)]
            for ox, oy in ((0, -8.6), (-2.8, -6.2), (2.8, -6.2), (-1.6, -10.4), (1.6, -10.4)):
                oval(d, x + ox, ey + oy, 1.6, 1.5, fc + (255,))
            oval(d, x, ey - 8.0, 1.4, 1.4, (255, 190, 84, 255))
    elif base["leaves"]:
        for _ in range(34):
            lx = rng.uniform(12, STAGE_W - 12)
            ly = rng.uniform(_ground_edge(lx) + 8, 322)
            if 230 < lx < 382 and 210 < ly < 296:
                continue
            col = rng.choice(((226, 142, 60), (204, 96, 44), (246, 190, 86), (170, 72, 36)))
            oval(d, lx, ly, rng.uniform(2.0, 3.6), rng.uniform(1.1, 1.8), col + (235,))
    elif base["snow"]:
        # 雪地：柔和雪堆 + 雪面高光
        for cx, cy, rx, ry in ((130, 272, 46, 7), (496, 268, 44, 7), (206, 252, 28, 5),
                               (410, 250, 28, 5), (318, 268, 42, 6)):
            oval(d, cx, cy, rx, ry, g3 + (220,))
            oval(d, cx - rx * 0.15, cy - ry * 0.25, rx * 0.6, ry * 0.45, (255, 255, 255, 185))

    def _mushroom(cx, base_y, sc, cap):
        rrect(d, cx - 2.6 * sc, base_y - 9 * sc, 5.2 * sc, 10 * sc, 2.4 * sc, (232, 216, 188, 255))
        oval(d, cx, base_y - 10 * sc, 9 * sc, 6.5 * sc, cap + (255,))
        oval(d, cx - 3.2 * sc, base_y - 12 * sc, 1.7 * sc, 1.2 * sc, (255, 238, 214, 255))
        oval(d, cx + 2.4 * sc, base_y - 11 * sc, 1.4 * sc, 1.0 * sc, (255, 238, 214, 255))
        oval(d, cx + 0.2 * sc, base_y - 8 * sc, 1.3 * sc, 1.0 * sc, (255, 238, 214, 255))
        if caps == "snow" and snow_cols:
            oval(d, cx - 1.5 * sc, base_y - 14.2 * sc, 5.8 * sc, 2.0 * sc, snow_cols[0] + (245,))

    _mushroom(152, 258, 1.0, (236, 112, 82))
    _mushroom(168, 262, 0.72, (244, 156, 84))
    _mushroom(464, 258, 0.95, (236, 112, 82))
    _mushroom(448, 263, 0.68, (244, 156, 84))
    pebble = _dp_adj((66, 82, 82), daypart, "snow" if base["snow"] else "normal")
    pebble_hi = _dp_adj((104, 122, 112), daypart, "snow" if base["snow"] else "normal")
    for cx, cy, rx, ry in ((126, 262, 6, 3), (486, 262, 7, 3), (200, 266, 5, 2.5), (424, 266, 5, 2.5)):
        oval(d, cx, cy, rx, ry, pebble + (255,))
        oval(d, cx - rx * 0.2, cy - ry * 0.25, rx * 0.5, ry * 0.4, pebble_hi + (255,))

    # 11) 中央光环（形态主题色）+ 脚下能量环 + 接触阴影（白天减弱暗底，避免亮景发脏）
    img.alpha_composite(soft_glow((STAGE_W, STAGE_H), 306, 148, 136, 104, th["glow"],
                                 22 if bright else 38, 30))
    if bright:
        img.alpha_composite(soft_glow((STAGE_W, STAGE_H), 306, 156, 112, 86, (255, 255, 255), 30, 30))
    else:
        img.alpha_composite(soft_glow((STAGE_W, STAGE_H), 306, 156, 108, 86, th["tint"],
                                     100 if is_dusk else 132, 30))
    floor_y = SCENE_OY + 190   # 220：与精灵脚底对齐
    ring_lay = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    rd = ImageDraw.Draw(ring_lay)
    ring_a = 130 if bright else 80
    rd.ellipse(_b((306 - 106, floor_y - 19, 306 + 106, floor_y + 19)),
               outline=tuple(th["ring"]) + (ring_a,), width=2 * S)
    rd.ellipse(_b((306 - 86, floor_y - 12, 306 + 86, floor_y + 12)),
               outline=tuple(th["ring"]) + (ring_a // 2,), width=1 * S)
    img.alpha_composite(ring_lay.filter(ImageFilter.GaussianBlur(0.8 * S)))
    shadow = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    sd2 = ImageDraw.Draw(shadow)
    sd2.ellipse(_b((306 - 60, floor_y - 9, 306 + 60, floor_y + 9)),
                fill=(4, 8, 16, 90 if bright else 160))
    img.alpha_composite(shadow.filter(ImageFilter.GaussianBlur(5 * S)))

    # 12) 萤火虫（夏夜最多，春夜少量，秋夜零星）
    fly_n = int(base["fireflies"]) if (is_night or is_dusk) else 0
    if fly_n > 0:
        fly_halo = Image.new("RGBA", (W, H), (0, 0, 0, 0))
        fly_core = Image.new("RGBA", (W, H), (0, 0, 0, 0))
        fhd, fcd = ImageDraw.Draw(fly_halo), ImageDraw.Draw(fly_core)
        flies = ((124, 116, 2.8, (255, 206, 120)), (150, 190, 2.2, (128, 236, 210)),
                 (476, 146, 2.8, (255, 206, 120)), (492, 206, 2.2, (128, 236, 210)),
                 (184, 92, 2.0, (255, 240, 190)), (428, 112, 2.0, (255, 206, 120)),
                 (96, 216, 2.0, (128, 236, 210)), (522, 186, 2.2, (255, 206, 120)),
                 (136, 246, 1.8, (255, 240, 190)), (480, 244, 1.8, (128, 236, 210)))
        fa = 64 if is_night else 36
        for fx, fy, fr, fcol in flies[:fly_n]:
            fhd.ellipse(_b((fx - fr * 3.2, fy - fr * 3.2, fx + fr * 3.2, fy + fr * 3.2)), fill=fcol + (fa,))
            fcd.ellipse(_b((fx - fr, fy - fr, fx + fr, fy + fr)), fill=fcol + (230,))
        img.alpha_composite(fly_halo.filter(ImageFilter.GaussianBlur(4.0 * S)))
        img.alpha_composite(fly_core)
    return img


# ---------------------------------------------------------------------------
# 松果精灵角色绘制（画在 356×204 的 3x 透明图层上，带挤压拉伸呼吸与上下浮动）
# ---------------------------------------------------------------------------
def draw_character(form: int, face: str, pose: int) -> Image.Image:
    layer = Image.new("RGBA", (SCENE_W * S, SCENE_H * S), (0, 0, 0, 0))
    d = ImageDraw.Draw(layer)

    # 呼吸动画：pose 1 轻轻上浮 3px 并微拉伸
    bob = -3 if pose == 1 else 0
    sx = 0.98 if pose == 1 else 1.02
    sy = 1.03 if pose == 1 else 0.98
    cheering = face in ("excited", "listening")
    if cheering and pose == 1:
        bob -= 3

    # 形态体型比例：幼年圆润短小，成年修长灵动
    base_scale = {1: 1.04, 2: 1.12, 3: 1.17, 4: 1.20}.get(form, 1.12)
    cx = 178.0
    cy = 124.0 + bob
    rx = 49.0 * base_scale * sx
    ry = 53.0 * base_scale * sy

    outline_col = (104, 56, 26)
    dark_scale = (138, 74, 32)
    scale_top = (242, 166, 90)
    scale_bot = (208, 120, 56)

    # ---------- 背后斗篷（贴合肩膀自然垂落，底部圆润弧摆） ----------
    if form >= 2:
        cape_col_top = (130, 114, 246) if form < 4 else (118, 78, 212)
        cape_col_bot = (92, 76, 196) if form < 4 else (84, 52, 162)
        cape_trim = (232, 222, 255) if form < 4 else (255, 214, 92)
        cape_w = rx * 1.20
        cape_top_y = cy - ry * 0.42
        cape_bot_y = cy + ry * 0.94
        rrect(d, cx - cape_w, cape_top_y, cape_w * 2, cape_bot_y - cape_top_y, 26, cape_col_bot, outline=(58, 42, 132), width=1.8)
        poly(d, [(cx - cape_w * 0.78, cape_top_y + 4), (cx - cape_w * 0.84, cape_bot_y - 8),
                 (cx + cape_w * 0.84, cape_bot_y - 8), (cx + cape_w * 0.78, cape_top_y + 4)], cape_col_top)
        arc(d, cx, cape_bot_y - 30, cape_w * 0.92, 28, 18, 162, cape_trim, width=2.2)

    # ---------- 小手（画在身体后层外侧，圆润带阴影） ----------
    arm_raise = 12 if (cheering or face == "excited") else (-4 if face == "sleepy" else 0)
    for side in (-1, 1):
        ax = cx + side * (rx + 4)
        ay = cy + ry * 0.26 - arm_raise
        # 手臂角度：兴奋时向外扬起
        arm_rx, arm_ry = 10.5, 14.0
        arm_img, _ = grad_oval_img(arm_rx, arm_ry, (236, 154, 80), (184, 98, 40), outline=(96, 50, 24), ow=1.8)
        if side == 1:
            arm_img = arm_img.transpose(Image.Transpose.FLIP_LEFT_RIGHT)
        paste_layer(layer, arm_img, ax, ay)

    # ---------- 小脚丫 ----------
    for side in (-1, 1):
        fx = cx + side * (rx * 0.48)
        fy = cy + ry * 0.92
        foot_img, _ = grad_oval_img(14, 9, (234, 150, 76), (176, 92, 38), outline=(92, 48, 24), ow=1.8)
        paste_layer(layer, foot_img, fx, fy)

    # ---------- 松果主体（渐变底 + 错位重叠鳞片，全部按椭圆裁剪） ----------
    body_img, _ = grad_oval_img(rx, ry, (224, 142, 66), (166, 86, 36), outline=None, ow=0)
    BW, BH = body_img.size
    # 鳞片层（单独画布，画完统一用身体椭圆 mask 裁剪）
    scales = Image.new("RGBA", (BW, BH), (0, 0, 0, 0))
    sd = ImageDraw.Draw(scales)
    sc_rx, sc_ry = 13.5 * base_scale, 12.5 * base_scale
    # 局部坐标（以身体中心为 0,0）
    rows = [-0.74, -0.42, -0.10, 0.22, 0.54, 0.84]
    for r_i, rf in enumerate(rows):
        yy = rf * ry
        row_half = math.sqrt(max(0.05, 1.0 - rf * rf)) * rx
        spacing = 22.0 * base_scale
        n = max(2, int((2 * row_half) / spacing) + 1)
        offset = (spacing * 0.5) if r_i % 2 else 0.0
        for k in range(n):
            xx = -row_half + k * spacing + offset - (n - 1) * spacing * 0.5 + offset * 0
            # 更均匀地铺满
            xx = -((n - 1) * spacing) * 0.5 + k * spacing + (0.0 if r_i % 2 == 0 else spacing * 0.35)
            if abs(xx) > row_half + 4:
                continue
            # 局部 -> 画布像素（相对身体左上 gx0）
            px = BW * 0.5 + xx * S
            py = BH * 0.5 + yy * S
            sr_x, sr_y = sc_rx * S, sc_ry * S
            # 柔和圆润鳞甲：浅金底 + 底部柔和焦糖月牙阴影 + 顶部高光
            sd.ellipse((px - sr_x, py - sr_y, px + sr_x, py + sr_y), fill=tuple(scale_top) + (255,))
            sd.chord((px - sr_x, py - sr_y * 0.35, px + sr_x, py + sr_y * 1.28), start=10, end=170, fill=tuple(scale_bot) + (255,))
            sd.arc((px - sr_x * 0.80, py - sr_y * 0.88, px + sr_x * 0.80, py + sr_y * 0.62),
                   start=200, end=340, fill=(255, 212, 150, 210), width=max(1, int(1.2 * S)))
            sd.arc((px - sr_x, py - sr_y * 0.25, px + sr_x, py + sr_y * 1.05),
                   start=15, end=165, fill=(158, 88, 40, 215), width=max(1, int(1.1 * S)))

    # 身体椭圆 mask
    bmask = Image.new("L", (BW, BH), 0)
    bm = ImageDraw.Draw(bmask)
    mx0 = (BW - 2 * rx * S) / 2
    my0 = (BH - 2 * ry * S) / 2
    bm.ellipse((int(mx0), int(my0), int(mx0 + 2 * rx * S), int(my0 + 2 * ry * S)), fill=255)
    scales.putalpha(ImageChops.multiply(scales.getchannel("A"), bmask))
    body_img.alpha_composite(scales)

    # 3D 体积光：左上柔高光、右下柔暗部
    vol = Image.new("RGBA", (BW, BH), (0, 0, 0, 0))
    vd = ImageDraw.Draw(vol)
    vd.ellipse((int(mx0 + 6 * S), int(my0 + 5 * S), int(mx0 + rx * 0.95 * S), int(my0 + ry * 0.95 * S)),
               fill=(255, 232, 180, 52))
    vol = vol.filter(ImageFilter.GaussianBlur(7 * S))
    vol.putalpha(ImageChops.multiply(vol.getchannel("A"), bmask))
    body_img.alpha_composite(vol)

    shade = Image.new("RGBA", (BW, BH), (0, 0, 0, 0))
    shd = ImageDraw.Draw(shade)
    shd.ellipse((int(mx0 + rx * 0.8 * S), int(my0), int(mx0 + 2 * rx * S), int(my0 + 2 * ry * S)),
                fill=(70, 32, 12, 55))
    shade = shade.filter(ImageFilter.GaussianBlur(8 * S))
    shade.putalpha(ImageChops.multiply(shade.getchannel("A"), bmask))
    body_img.alpha_composite(shade)

    # 外轮廓描边
    bod = ImageDraw.Draw(body_img)
    bod.ellipse((int(mx0), int(my0), int(mx0 + 2 * rx * S), int(my0 + 2 * ry * S)),
                outline=tuple(outline_col) + (255,), width=int(2.0 * S))

    paste_layer(layer, body_img, cx, cy)

    # ---------- 奶油色脸蛋（柔和渐变椭圆） ----------
    face_cx = cx
    face_cy = cy - ry * 0.25
    face_rx = rx * 0.76
    face_ry = ry * 0.54
    face_img, _ = grad_oval_img(face_rx, face_ry, (255, 248, 226), (250, 226, 182), outline=None, ow=0)
    # 脸蛋边缘轻微柔化，融入松果
    face_img = face_img.filter(ImageFilter.GaussianBlur(0.35 * S))
    paste_layer(layer, face_img, face_cx, face_cy)

    d = ImageDraw.Draw(layer)

    # 颈前弧形小项圈 + 下垂金铃铛（顺着脸蛋下缘曲线）
    if form >= 2:
        col_top = (118, 102, 236) if form < 4 else (244, 188, 48)
        col_hi = (196, 186, 255) if form < 4 else (255, 236, 150)
        col_line = (62, 46, 146) if form < 4 else (148, 94, 18)
        arc(d, face_cx, face_cy, face_rx * 1.01, face_ry * 1.02, 24, 156, col_line, width=8.5)
        arc(d, face_cx, face_cy, face_rx * 1.01, face_ry * 1.02, 24, 156, col_top, width=6.0)
        arc(d, face_cx, face_cy, face_rx * 0.98, face_ry * 0.98, 40, 140, col_hi, width=1.5)
        by = face_cy + face_ry * 0.98 + 9.5
        oval(d, cx, by, 6.6, 6.4, (255, 208, 76), outline=(150, 94, 20), width=1.4)
        arc(d, cx, by + 1.6, 5.4, 4.8, 15, 165, (170, 104, 26), width=1.3)
        oval(d, cx - 2.0, by - 2.0, 1.8, 1.5, (255, 252, 220))
        rrect(d, cx - 1.0, by + 1.4, 2.0, 4.4, 1.0, (120, 68, 16))

    # ---------- 腮红（柔焦粉晕） ----------
    blush_col = (250, 126, 152) if face != "miss" else (248, 110, 140)
    blush_alpha = 170 if face in ("excited", "miss", "listening") else 120
    layer.alpha_composite(soft_glow((SCENE_W, SCENE_H), face_cx - face_rx * 0.70, face_cy + face_ry * 0.24, 8.5, 5.2, blush_col, blush_alpha, 2.4))
    layer.alpha_composite(soft_glow((SCENE_W, SCENE_H), face_cx + face_rx * 0.70, face_cy + face_ry * 0.24, 8.5, 5.2, blush_col, blush_alpha, 2.4))
    d = ImageDraw.Draw(layer)

    # ---------- 五官（眼睛 + 嘴巴） ----------
    eye_dx = face_rx * 0.43
    eye_y = face_cy - face_ry * 0.10
    eye_col = (40, 28, 36)
    hi_col = (255, 255, 255)

    def draw_sparkle_eye(ex, ey, rx_e=8.6, ry_e=10.6, watery=False):
        oval(d, ex, ey, rx_e, ry_e, eye_col)
        # 眼底微紫棕色反光
        oval(d, ex, ey + ry_e * 0.34, rx_e * 0.72, ry_e * 0.42, (86, 52, 68))
        # 主高光 & 副高光
        oval(d, ex - rx_e * 0.32, ey - ry_e * 0.36, rx_e * 0.34, ry_e * 0.30, hi_col)
        oval(d, ex + rx_e * 0.34, ey + ry_e * 0.34, rx_e * 0.17, ry_e * 0.15, hi_col)
        if watery:
            arc(d, ex, ey + ry_e * 0.12, rx_e * 0.82, ry_e * 0.80, 25, 155, (176, 224, 255), width=1.4)

    if face in ("excited", "cheer"):
        # 弯弯笑眼 ^ ^（粗圆滑弧）
        for sx in (-1, 1):
            ex = face_cx + sx * eye_dx
            arc(d, ex, eye_y + 4.5, 9.5, 9.0, 200, 340, eye_col, width=3.6)
            oval(d, ex - 8.2, eye_y + 0.8, 1.9, 1.9, eye_col)
            oval(d, ex + 8.2, eye_y + 0.8, 1.9, 1.9, eye_col)
    elif face in ("sleepy", "blink"):
        # 闭眼弯弧 ⌣
        for sx in (-1, 1):
            ex = face_cx + sx * eye_dx
            arc(d, ex, eye_y - 3.0, 9.2, 8.2, 20, 160, eye_col, width=3.0)
            if face == "sleepy":
                # 小睫毛
                line(d, [(ex + sx * 8, eye_y + 2.0), (ex + sx * 10.5, eye_y + 3.2)], eye_col, width=2.0)
    elif face == "tired":
        # 半耷拉眼皮，困困的
        for sx in (-1, 1):
            ex = face_cx + sx * eye_dx
            draw_sparkle_eye(ex, eye_y + 2.0, rx_e=8.6, ry_e=9.4)
            # 眼皮盖住上半部
            rrect(d, ex - 10, eye_y - 10, 20, 9.5, 3, (248, 226, 186))
            line(d, [(ex - 9, eye_y - 0.8), (ex + 9, eye_y - 0.8)], (130, 88, 62), width=2.0)
    elif face == "miss":
        # 委屈水汪汪大眼睛 + 小泪珠
        draw_sparkle_eye(face_cx - eye_dx, eye_y, rx_e=9.6, ry_e=11.6, watery=True)
        draw_sparkle_eye(face_cx + eye_dx, eye_y, rx_e=9.6, ry_e=11.6, watery=True)
        # 外眼角泪光珠
        oval(d, face_cx + eye_dx + 10.5, eye_y + 4.5, 3.0, 4.2, (150, 214, 252), outline=(92, 164, 214), width=1.0)
        oval(d, face_cx + eye_dx + 9.8, eye_y + 3.2, 1.0, 1.4, hi_col)
    else:
        # happy / hungry / listening 大眼睛
        draw_sparkle_eye(face_cx - eye_dx, eye_y)
        draw_sparkle_eye(face_cx + eye_dx, eye_y)

    # 嘴巴
    my = face_cy + face_ry * 0.34
    if face in ("excited", "happy"):
        # 开心张嘴笑（含粉舌头）
        oval(d, face_cx, my + 1.5, 8.2, 7.0 if face == "excited" else 5.6, (126, 44, 52), outline=eye_col, width=1.4)
        rrect(d, face_cx - 7.0, my - 4.6, 14.0, 3.6, 1.6, (255, 248, 226))  # 上沿遮齐
        oval(d, face_cx, my + 5.0, 5.4, 3.4, (250, 122, 142))
        # 嘴角两侧小弧
        line(d, [(face_cx - 10, my - 1), (face_cx - 7.5, my + 0.5)], eye_col, width=1.8)
        line(d, [(face_cx + 7.5, my + 0.5), (face_cx + 10, my - 1)], eye_col, width=1.8)
    elif face in ("calm", "blink"):
        # 温柔小猫嘴 w
        pts1 = [(face_cx - 8, my - 1.5), (face_cx - 5, my + 1.5), (face_cx - 2.2, my - 0.5), (face_cx, my + 0.4)]
        pts2 = [(face_cx, my + 0.4), (face_cx + 2.2, my - 0.5), (face_cx + 5, my + 1.5), (face_cx + 8, my - 1.5)]
        line(d, pts1, eye_col, width=2.0)
        line(d, pts2, eye_col, width=2.0)
    elif face == "hungry":
        # 小小波浪嘴 + 亮晶晶口水滴
        line(d, [(face_cx - 6, my), (face_cx - 2.5, my + 2.2), (face_cx + 1.5, my - 0.6), (face_cx + 5.5, my + 1.8)], eye_col, width=2.0)
        oval(d, face_cx + 11.5, my + 2.5, 2.8, 4.2, (136, 214, 255), outline=(70, 148, 206), width=1.0)
        oval(d, face_cx + 10.6, my + 1.0, 1.0, 1.3, (255, 255, 255))
    elif face == "tired":
        # 困倦小撇嘴
        arc(d, face_cx, my + 2.0, 4.8, 3.6, 195, 345, eye_col, width=2.0)
    elif face == "miss":
        # 委屈小猫微撇嘴
        arc(d, face_cx, my + 2.5, 5.5, 4.0, 195, 345, eye_col, width=2.2)
    elif face == "sleepy":
        # 睡觉小 o 嘴
        oval(d, face_cx, my + 1.5, 3.6, 3.8, (146, 66, 72), outline=eye_col, width=1.5)
    elif face == "listening":
        # 专注聆听小圆嘴
        oval(d, face_cx, my + 1.2, 4.8, 5.0, (146, 66, 72), outline=eye_col, width=1.6)
        oval(d, face_cx, my + 3.0, 2.6, 2.0, (240, 118, 138))

    # ---------- 头顶嫩芽（所有形态都有的标志性小苗） ----------
    spr_x = cx
    spr_base_y = cy - ry + 2
    line(d, [(spr_x, spr_base_y), (spr_x - 1, spr_base_y - 12)], (52, 168, 104), width=4.0)
    # 左右叶子（渐变椭圆旋转近似：用多边形柔和椭圆）
    for side, col_t, col_b in ((-1, (96, 222, 130), (46, 178, 96)), (1, (112, 232, 176), (45, 190, 150))):
        leaf = Image.new("RGBA", (26 * S, 16 * S), (0, 0, 0, 0))
        ld = ImageDraw.Draw(leaf)
        ld.ellipse((1 * S, 1 * S, 25 * S, 15 * S), fill=tuple(col_t) + (255,), outline=(34, 128, 74, 255), width=1 * S)
        ld.pieslice((1 * S, 5 * S, 25 * S, 21 * S), 0, 180, fill=tuple(col_b) + (255,))
        ld.arc((3 * S, 2 * S, 23 * S, 12 * S), 195, 335, fill=(200, 255, 214, 220), width=1 * S)
        leaf = leaf.rotate(-24 if side == -1 else 26, resample=Image.Resampling.BICUBIC, expand=True)
        paste_layer(layer, leaf, spr_x + side * 9.0, spr_base_y - 13)

    # ---------- 高阶形态头饰 ----------
    if form == 3:
        # 星芒金角（左右对称弧形角）
        for side in (-1, 1):
            hx = cx + side * (rx * 0.66)
            hy = cy - ry * 0.80
            pts = [
                (hx - side * 7, hy + 6),
                (hx + side * 7, hy - 10),
                (hx + side * 13, hy - 26),
                (hx + side * 4, hy - 14),
                (hx - side * 3, hy + 8),
            ]
            poly(d, pts, (255, 212, 84), outline=(166, 108, 22), width=1.6)
            poly(d, [pts[0], pts[2], (hx, hy - 4)], (255, 244, 186))
        # 头顶悬浮金环光环
        halo_y = cy - ry - 15
        arc(d, cx, halo_y, 30, 8.5, 0, 360, (255, 206, 64), width=4.0)
        arc(d, cx, halo_y - 0.8, 30, 8.5, 190, 350, (255, 246, 190), width=1.8)
        # 小星星点缀
        for stx, sty, sr in ((cx - 42, halo_y - 6, 4.5), (cx + 44, halo_y - 10, 4.0)):
            draw_sparkle4(d, stx, sty, sr, (255, 236, 150))

    if form == 4:
        # 璀璨金冠 + 宝石
        cw_top = cy - ry - 15
        cw, ch = 52, 24
        crown_pts = [
            (cx - cw / 2, cw_top + ch),
            (cx - cw / 2 - 2, cw_top + 4),
            (cx - cw * 0.24, cw_top + 13),
            (cx, cw_top - 3),
            (cx + cw * 0.24, cw_top + 13),
            (cx + cw / 2 + 2, cw_top + 4),
            (cx + cw / 2, cw_top + ch),
        ]
        poly(d, crown_pts, (255, 204, 62), outline=(152, 96, 18), width=2.0)
        rrect(d, cx - cw / 2 - 1, cw_top + ch - 6, cw + 2, 7, 2, (242, 178, 36), outline=(152, 96, 18), width=1.4)
        # 冠顶宝珠
        for px_g, py_g in ((cx - cw / 2 - 2, cw_top + 3), (cx, cw_top - 4), (cx + cw / 2 + 2, cw_top + 3)):
            oval(d, px_g, py_g, 3.4, 3.4, (255, 232, 130), outline=(152, 96, 18), width=1.0)
        # 红宝石与青绿宝石镶嵌
        poly(d, [(cx, cw_top + 6), (cx + 4.5, cw_top + 12), (cx, cw_top + 18), (cx - 4.5, cw_top + 12)], (244, 86, 110), outline=(140, 32, 52), width=1.0)
        oval(d, cx - 16, cw_top + 12, 2.8, 2.8, (64, 220, 190), outline=(22, 120, 104), width=1.0)
        oval(d, cx + 16, cw_top + 12, 2.8, 2.8, (64, 220, 190), outline=(22, 120, 104), width=1.0)
        # 周围星光
        for stx, sty, sr in ((cx - 46, cw_top + 2, 5), (cx + 48, cw_top + 6, 5.5), (cx - 38, cw_top - 14, 3.8), (cx + 36, cw_top - 16, 4.2)):
            draw_sparkle4(d, stx, sty, sr, (255, 232, 140))

    # 睡觉 Zzz
    if face == "sleepy":
        for i, (zx, zy, sz) in enumerate(((cx + rx * 0.86, cy - ry * 0.55, 7), (cx + rx * 0.98, cy - ry * 0.78, 9))):
            col = (112, 222, 198)
            w = 2.0 + i * 0.4
            line(d, [(zx - sz * 0.5, zy - sz * 0.5), (zx + sz * 0.5, zy - sz * 0.5)], col, width=w)
            line(d, [(zx + sz * 0.5, zy - sz * 0.5), (zx - sz * 0.5, zy + sz * 0.5)], col, width=w)
            line(d, [(zx - sz * 0.5, zy + sz * 0.5), (zx + sz * 0.5, zy + sz * 0.5)], col, width=w)

    # 聆听声波小弧（listening 时两侧声波符号）
    if face == "listening":
        for side in (-1, 1):
            bx = cx + side * (rx + 18)
            by = cy - ry * 0.25
            arc(d, bx - side * 8, by, 12, 16, 295 if side == 1 else 110, 65 if side == 1 else 245, (45, 212, 191), width=3.0)
            arc(d, bx - side * 4, by, 18, 24, 300 if side == 1 else 105, 60 if side == 1 else 255, (52, 211, 153), width=2.4)

    return layer


def draw_sparkle4(d, cx, cy, r, color):
    pts = [
        (cx, cy - r), (cx + r * 0.26, cy - r * 0.26),
        (cx + r, cy), (cx + r * 0.26, cy + r * 0.26),
        (cx, cy + r), (cx - r * 0.26, cy + r * 0.26),
        (cx - r, cy), (cx - r * 0.26, cy - r * 0.26),
    ]
    poly(d, pts, color)


# ---------------------------------------------------------------------------
# 全局背景 / 顶栏徽章 / 图标
# ---------------------------------------------------------------------------
def make_global_bg() -> Image.Image:
    w, h = 640, 480
    base = Image.new("RGB", (w, h), (10, 17, 30))
    px = base.load()
    top_c, bot_c = (12, 21, 37), (8, 14, 25)
    for y in range(h):
        t = y / float(h - 1)
        col = tuple(int(top_c[i] + (bot_c[i] - top_c[i]) * t) for i in range(3))
        for x in range(0, w, 2):
            # 轻微横向光感
            px[x, y] = col
            if x + 1 < w:
                px[x + 1, y] = col
    lay = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    d = ImageDraw.Draw(lay)
    d.ellipse((440, -120, 780, 150), fill=(45, 212, 191, 22))
    d.ellipse((-120, 150, 260, 460), fill=(251, 191, 36, 14))
    lay = lay.filter(ImageFilter.GaussianBlur(45))
    out = base.convert("RGBA")
    out.alpha_composite(lay)
    return out.convert("RGB")


def make_badge() -> Image.Image:
    # 36×36 顶栏徽章，底色与 PALETTE_RGB["panel"] 完全一致，平贴无透明需求
    S2 = 4
    W = 36 * S2
    img = Image.new("RGBA", (W, W), PANEL_RGB + (255,))
    d = ImageDraw.Draw(img)
    d.rounded_rectangle((1 * S2, 1 * S2, 35 * S2, 35 * S2), radius=10 * S2,
                        fill=(28, 44, 66, 255), outline=(43, 67, 92, 255), width=S2)
    cx, cy = 18 * S2, 20 * S2
    # 嫩芽
    d.line([(cx, cy - 8 * S2), (cx, cy - 13 * S2)], fill=(52, 211, 153, 255), width=2 * S2)
    d.ellipse((cx - 7 * S2, cy - 15 * S2, cx - 1 * S2, cy - 11 * S2), fill=(52, 211, 153, 255))
    d.ellipse((cx + 1 * S2, cy - 15 * S2, cx + 7 * S2, cy - 11 * S2), fill=(45, 212, 191, 255))
    # 小松果身体
    d.ellipse((cx - 9 * S2, cy - 9 * S2, cx + 9 * S2, cy + 10 * S2), fill=(230, 148, 70, 255), outline=(108, 58, 28, 255), width=S2)
    # 小脸蛋
    d.ellipse((cx - 6.5 * S2, cy - 5.5 * S2, cx + 6.5 * S2, cy + 3.5 * S2), fill=(255, 244, 214, 255))
    for sx in (-1, 1):
        ex = cx + sx * 3.2 * S2
        ey = cy - 2.2 * S2
        d.ellipse((ex - 1.5 * S2, ey - 1.8 * S2, ex + 1.5 * S2, ey + 1.8 * S2), fill=(40, 28, 36, 255))
        d.ellipse((ex - 1.0 * S2, ey - 1.2 * S2, ex - 0.2 * S2, ey - 0.4 * S2), fill=(255, 255, 255, 255))
    d.arc((cx - 2.2 * S2, cy - 0.6 * S2, cx + 2.2 * S2, cy + 2.0 * S2), 15, 165, fill=(40, 28, 36, 255), width=S2)
    return img.resize((36, 36), Image.Resampling.LANCZOS).convert("RGB")


def make_app_icon() -> Image.Image:
    # 64×64 应用图标（4倍超采样，深海军蓝圆角底 + 松果精灵头像）
    S2 = 4
    W = 64 * S2
    img = Image.new("RGBA", (W, W), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    # 圆角深底带青绿边
    d.rounded_rectangle((1 * S2, 1 * S2, 63 * S2, 63 * S2), radius=15 * S2,
                        fill=(19, 31, 48, 255), outline=(45, 212, 191, 255), width=int(1.6 * S2))
    # 内部柔和暖光
    glow = Image.new("RGBA", (W, W), (0, 0, 0, 0))
    gd = ImageDraw.Draw(glow)
    gd.ellipse((8 * S2, 12 * S2, 56 * S2, 60 * S2), fill=(251, 191, 36, 38))
    glow = glow.filter(ImageFilter.GaussianBlur(6 * S2))
    img.alpha_composite(glow)
    d = ImageDraw.Draw(img)
    cx, cy = 32 * S2, 36 * S2
    # 嫩芽
    d.line([(cx, cy - 18 * S2), (cx, cy - 26 * S2)], fill=(52, 211, 153, 255), width=int(2.5 * S2))
    d.ellipse((cx - 12 * S2, cy - 30 * S2, cx - 1 * S2, cy - 23 * S2), fill=(74, 222, 128, 255), outline=(30, 120, 66, 255), width=S2)
    d.ellipse((cx + 1 * S2, cy - 30 * S2, cx + 12 * S2, cy - 23 * S2), fill=(45, 212, 191, 255), outline=(22, 120, 104, 255), width=S2)
    # 身体渐变椭圆
    body = Image.new("RGBA", (W, W), (0, 0, 0, 0))
    bd = ImageDraw.Draw(body)
    for yy in range(16 * S2, 58 * S2):
        t = (yy - 16 * S2) / float(42 * S2)
        col = (int(242 + (204 - 242) * t), int(164 + (112 - 164) * t), int(86 + (48 - 86) * t), 255)
        bd.line([(0, yy), (W, yy)], fill=col)
    m = Image.new("L", (W, W), 0)
    md = ImageDraw.Draw(m)
    md.ellipse((14 * S2, 16 * S2, 50 * S2, 58 * S2), fill=255)
    body.putalpha(m)
    img.alpha_composite(body)
    d = ImageDraw.Draw(img)
    d.ellipse((14 * S2, 16 * S2, 50 * S2, 58 * S2), outline=(102, 54, 24, 255), width=int(1.8 * S2))
    # 鳞片纹理（两侧小弧）
    for ry_s in (39, 49):
        for ox in (-12, 12):
            xx = (32 + ox) * S2
            d.arc((xx - 5 * S2, (ry_s - 3) * S2, xx + 5 * S2, (ry_s + 4) * S2), 0, 180, fill=(140, 74, 32, 255), width=int(1.2 * S2))
    # 奶油脸蛋
    d.ellipse((20 * S2, 22 * S2, 44 * S2, 42 * S2), fill=(255, 244, 214, 255))
    # 腮红
    for sx in (-1, 1):
        bx = cx + sx * 8.5 * S2
        d.ellipse((bx - 3 * S2, 32 * S2, bx + 3 * S2, 36 * S2), fill=(250, 150, 172, 190))
    # 大眼睛
    for sx in (-1, 1):
        ex = cx + sx * 5.6 * S2
        ey = 30.5 * S2
        d.ellipse((ex - 3.4 * S2, ey - 4 * S2, ex + 3.4 * S2, ey + 4 * S2), fill=(40, 28, 36, 255))
        d.ellipse((ex - 2.2 * S2, ey - 2.6 * S2, ex - 0.2 * S2, ey - 0.6 * S2), fill=(255, 255, 255, 255))
        d.ellipse((ex + 1.2 * S2, ey + 1.2 * S2, ex + 2.2 * S2, ey + 2.2 * S2), fill=(255, 255, 255, 255))
    # 微笑
    d.arc((cx - 3.2 * S2, 34.5 * S2, cx + 3.2 * S2, 38.5 * S2), 15, 165, fill=(40, 28, 36, 255), width=int(1.5 * S2))
    # 右上角小琥珀星芒
    draw_sparkle4(d, 52 * S2, 13 * S2, 4.5 * S2, (251, 191, 36, 255))
    return img.resize((64, 64), Image.Resampling.LANCZOS)


# ---------------------------------------------------------------------------
# 主入口
# ---------------------------------------------------------------------------
def generate_all() -> dict:
    ASSETS_DIR.mkdir(parents=True, exist_ok=True)
    PREVIEW_DIR.mkdir(parents=True, exist_ok=True)

    # 1. 全局底图 / 徽章 / 图标
    make_global_bg().save(ASSETS_DIR / "bg.jpg", quality=90, subsampling=0)
    make_badge().save(ASSETS_DIR / "badge.png")
    icon = make_app_icon()
    icon.convert("RGB").save(APP_DIR / "icon.png")

    # 2. 16 主题 × 4 形态全舞台背景（612×340，圆角+描边烘焙）+ 配套精灵图（从同一张 3x 母图裁切，像素对齐）
    #    先清掉旧单主题素材，避免安装包夹带过期图片
    for old in list(ASSETS_DIR.glob("stage_*.jpg")) + list(ASSETS_DIR.glob("s_*.jpg")):
        old.unlink()
    total_bytes = 0
    count = 0
    stage_count = 0
    crop_box = (SCENE_OX * S, SCENE_OY * S, (SCENE_OX + SCENE_W) * S, (SCENE_OY + SCENE_H) * S)
    for form in (1, 2, 3, 4):
        # 透明角色层与背景无关：同一形态只画一次，供 16 个主题复用（省 15 倍绘制时间）
        chars = {}
        for face in FACES:
            for pose in (0, 1):
                chars[(face, pose)] = draw_character(form, face, pose)
        for theme in STAGE_THEME_KEYS:
            season, daypart = theme.split("_", 1)
            bg = make_scene_bg(form, season, daypart)
            # 舞台底图：3x 画圆角描边 → 圆角外置透明 → LANCZOS 降采样 → 贴到页面底色上（烘焙圆角，运行期免 alpha）
            stage_rgba = bg.copy()
            sdr = ImageDraw.Draw(stage_rgba)
            sdr.rounded_rectangle((0, 0, STAGE_W * S - 1, STAGE_H * S - 1), radius=STAGE_RADIUS * S,
                                  outline=STAGE_BORDER_RGB + (255,), width=S)
            mask = Image.new("L", (STAGE_W * S, STAGE_H * S), 0)
            ImageDraw.Draw(mask).rounded_rectangle((0, 0, STAGE_W * S - 1, STAGE_H * S - 1),
                                                   radius=STAGE_RADIUS * S, fill=255)
            stage_rgba.putalpha(mask)
            stage_small = stage_rgba.resize((STAGE_W, STAGE_H), Image.Resampling.LANCZOS)
            stage_out = Image.new("RGB", (STAGE_W, STAGE_H), STAGE_BG_RGB)
            stage_out.paste(stage_small, (0, 0), stage_small)
            st_path = ASSETS_DIR / f"stage_{theme}_{form}.jpg"
            stage_out.save(st_path, quality=88, subsampling=1, optimize=True)
            total_bytes += st_path.stat().st_size
            stage_count += 1
            for face in FACES:
                for pose in (0, 1):
                    scene = bg.copy()
                    scene.alpha_composite(chars[(face, pose)], (SCENE_OX * S, SCENE_OY * S))
                    # 只裁精灵视口区域，与 stage_<theme>_<form>.jpg 的同一位置像素对齐
                    scene = scene.crop(crop_box).convert("RGB").resize((SCENE_W, SCENE_H), Image.Resampling.LANCZOS)
                    out_path = ASSETS_DIR / f"s_{theme}_{form}_{face}_{pose}.jpg"
                    scene.save(out_path, quality=86, subsampling=2, optimize=True)
                    total_bytes += out_path.stat().st_size
                    count += 1

    # 3. 角色插画预览拼图（4 形态 × 9 表情，取默认主题 winter_day 的 pose=0）
    cell_w, cell_h = SCENE_W * 2 // 5, SCENE_H * 2 // 5
    sheet = Image.new("RGB", (cell_w * len(FACES), cell_h * 4), (10, 17, 30))
    for r, form in enumerate((1, 2, 3, 4)):
        for c, face in enumerate(FACES):
            im = Image.open(ASSETS_DIR / f"s_winter_day_{form}_{face}_0.jpg").resize((cell_w, cell_h), Image.Resampling.LANCZOS)
            sheet.paste(im, (c * cell_w, r * cell_h))
    sheet.save(PREVIEW_DIR / "new_pet_sprites_sheet.jpg", quality=92)

    return {"scene_count": count, "stage_count": stage_count, "theme_count": len(STAGE_THEME_KEYS),
            "scene_total_bytes": total_bytes,
            "sheet": str(PREVIEW_DIR / "new_pet_sprites_sheet.jpg")}


if __name__ == "__main__":
    info = generate_all()
    print(f"Generated {info['theme_count']} themes, {info['stage_count']} stage backgrounds, {info['scene_count']} scene sprites, "
          f"total {info['scene_total_bytes']} bytes ({info['scene_total_bytes']/1024/1024:.2f} MB)")
    print(f"Contact sheet: {info['sheet']}")
