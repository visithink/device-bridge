#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""生成松果灵宠（PineaPet）美化版高清抗锯齿美术素材。

在电脑端用 Pillow 以 3 倍超采样绘制、LANCZOS 降采样抗锯齿，预合成为不依赖运行期 alpha 的 RGB 图片：
  - app/assets/s_<form>_<face>_<pose>.jpg : 356×204 左舞台栖息场景精灵图（4形态 × 8表情 × 2呼吸帧）
  - app/assets/bg.jpg                    : 640×480 全局深海军蓝微渐变氛围底图
  - app/assets/badge.png                 : 36×36 顶栏松果小徽章（底色与 panel 一致，直接平贴无锯齿）
  - app/icon.png                         : 64×64 首页应用图标

运行：python -B pineapet/tools/make_assets.py
"""
from __future__ import annotations

import math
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
# 舞台背景（不含角色，含柔和径向光晕、光斑、脚下能量环与接触阴影）
# ---------------------------------------------------------------------------
def make_scene_bg(form: int) -> Image.Image:
    th = STAGE_THEMES[form]
    w, h = SCENE_W * S, SCENE_H * S
    img = Image.new("RGBA", (w, h), (14, 23, 38, 255))
    # 径向氛围渐变（中心偏下）
    bg_layer = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    glow_big = soft_glow((SCENE_W, SCENE_H), SCENE_W * 0.5, SCENE_H * 0.56, 150, 105, th["glow"], 36, 26)
    bg_layer.alpha_composite(glow_big)
    tint_glow = soft_glow((SCENE_W, SCENE_H), SCENE_W * 0.5, SCENE_H * 0.52, 110, 86, th["tint"], 180, 30)
    bg_layer.alpha_composite(tint_glow)
    img.alpha_composite(bg_layer)

    d = ImageDraw.Draw(img)
    # 远景虚化小光斑（轻柔森林萤火感）
    dots = [
        (38, 44, 7, 26), (74, 28, 4, 18), (312, 38, 6, 22), (330, 84, 4, 18),
        (26, 138, 5, 20), (326, 152, 8, 20), (92, 168, 3, 22), (284, 160, 3, 20),
        (52, 96, 3, 16), (304, 122, 3, 18),
    ]
    dot_layer = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    dd = ImageDraw.Draw(dot_layer)
    for dx, dy, r, a in dots:
        dd.ellipse(_b((dx - r, dy - r, dx + r, dy + r)), fill=tuple(th["glow"]) + (a,))
    img.alpha_composite(dot_layer.filter(ImageFilter.GaussianBlur(1.6 * S)))

    # 脚下发光圆台环与柔和接触阴影
    floor_y = 190
    ring_lay = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    rd = ImageDraw.Draw(ring_lay)
    rd.ellipse(_b((72, floor_y - 19, 284, floor_y + 19)), outline=tuple(th["ring"]) + (64,), width=2 * S)
    rd.ellipse(_b((96, floor_y - 12, 260, floor_y + 12)), outline=tuple(th["ring"]) + (34,), width=1 * S)
    img.alpha_composite(ring_lay.filter(ImageFilter.GaussianBlur(0.8 * S)))

    shadow = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    sd = ImageDraw.Draw(shadow)
    sd.ellipse(_b((118, floor_y - 9, 238, floor_y + 9)), fill=(4, 8, 16, 170))
    img.alpha_composite(shadow.filter(ImageFilter.GaussianBlur(5 * S)))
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

    # 2. 64 张舞台精灵场景图（预合成 RGB JPEG）
    total_bytes = 0
    count = 0
    for form in (1, 2, 3, 4):
        bg = make_scene_bg(form)
        # 缓存透明角色层（同 form 下表情/pose 组合各画一次）
        chars = {}
        for face in FACES:
            for pose in (0, 1):
                key = (face, pose)
                chars[key] = draw_character(form, face, pose)
        for face in FACES:
            for pose in (0, 1):
                scene = bg.copy()
                layer = chars[(face, pose)]
                scene.alpha_composite(layer)
                # 关键：LANCZOS 降采样回目标视口尺寸 356×204（3倍超采样抗锯齿在此生效）
                scene = scene.convert("RGB").resize((SCENE_W, SCENE_H), Image.Resampling.LANCZOS)
                out_path = ASSETS_DIR / f"s_{form}_{face}_{pose}.jpg"
                scene.save(out_path, quality=88, subsampling=2, optimize=True)
                total_bytes += out_path.stat().st_size
                count += 1

    # 3. 角色插画预览拼图（4 形态 × 8 表情，取 pose=0）
    cell_w, cell_h = SCENE_W * 2 // 5, SCENE_H * 2 // 5
    sheet = Image.new("RGB", (cell_w * len(FACES), cell_h * 4), (10, 17, 30))
    for r, form in enumerate((1, 2, 3, 4)):
        for c, face in enumerate(FACES):
            im = Image.open(ASSETS_DIR / f"s_{form}_{face}_0.jpg").resize((cell_w, cell_h), Image.Resampling.LANCZOS)
            sheet.paste(im, (c * cell_w, r * cell_h))
    sheet.save(PREVIEW_DIR / "new_pet_sprites_sheet.jpg", quality=92)

    return {"scene_count": count, "scene_total_bytes": total_bytes,
            "sheet": str(PREVIEW_DIR / "new_pet_sprites_sheet.jpg")}


if __name__ == "__main__":
    info = generate_all()
    print(f"Generated {info['scene_count']} scene sprites, total {info['scene_total_bytes']} bytes ({info['scene_total_bytes']/1024/1024:.2f} MB)")
    print(f"Contact sheet: {info['sheet']}")
