#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""生成松果灵宠首页图标 icon.png（参考 MaixApp 常见 64x64 图标尺寸，放大绘制后抗锯齿缩小）。"""
from __future__ import annotations

import math
from pathlib import Path
from PIL import Image, ImageDraw


def draw_icon(out_path: Path):
    S = 4
    W = 64 * S
    img = Image.new("RGBA", (W, W), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)

    # 圆角深林绿背景
    d.rounded_rectangle([1 * S, 1 * S, 63 * S, 63 * S], radius=14 * S, fill=(22, 38, 42, 255), outline=(96, 206, 136, 255), width=2 * S)

    cx, cy = 32 * S, 34 * S
    # 嫩芽茎与叶
    d.line([(cx, cy - 20 * S), (cx, cy - 28 * S)], fill=(92, 210, 136, 255), width=3 * S)
    d.ellipse([cx - 14 * S, cy - 32 * S, cx - 1 * S, cy - 23 * S], fill=(92, 210, 136, 255))
    d.ellipse([cx + 1 * S, cy - 33 * S, cx + 14 * S, cy - 24 * S], fill=(112, 222, 198, 255))

    # 松果主体椭圆
    rx, ry = 18 * S, 21 * S
    d.ellipse([cx - rx, cy - ry, cx + rx, cy + ry], fill=(224, 144, 68, 255), outline=(150, 82, 34, 255), width=2 * S)
    for row in (-8, 2, 12):
        yy = cy + row * S
        for ox in (-12, 0, 12):
            xx = cx + (ox + (4 if row == 2 else 0)) * S
            d.arc([xx - 5 * S, yy - 4 * S, xx + 5 * S, yy + 4 * S], start=0, end=180, fill=(150, 82, 34, 255), width=2 * S)

    # 奶油脸蛋
    d.ellipse([cx - 13 * S, cy - 13 * S, cx + 13 * S, cy + 7 * S], fill=(255, 238, 202, 255))
    # 腮红
    d.ellipse([cx - 12 * S, cy - 3 * S, cx - 6 * S, cy + 2 * S], fill=(248, 134, 152, 255))
    d.ellipse([cx + 6 * S, cy - 3 * S, cx + 12 * S, cy + 2 * S], fill=(248, 134, 152, 255))
    # 眼睛
    for sx in (-1, 1):
        ex = cx + sx * 6 * S
        ey = cy - 5 * S
        d.ellipse([ex - 3 * S, ey - 3 * S, ex + 3 * S, ey + 3 * S], fill=(36, 28, 32, 255))
        d.ellipse([ex - 2 * S, ey - 2 * S, ex - 1 * S, ey - 1 * S], fill=(255, 255, 255, 255))
    # 微笑
    d.arc([cx - 4 * S, cy - 3 * S, cx + 4 * S, cy + 4 * S], start=10, end=170, fill=(36, 28, 32, 255), width=2 * S)

    # 小星星点缀
    sx, sy = 50 * S, 12 * S
    d.line([(sx - 4 * S, sy), (sx + 4 * S, sy)], fill=(255, 214, 92, 255), width=2 * S)
    d.line([(sx, sy - 4 * S), (sx, sy + 4 * S)], fill=(255, 214, 92, 255), width=2 * S)

    small = img.resize((64, 64), Image.Resampling.LANCZOS).convert("RGB")
    out_path.parent.mkdir(parents=True, exist_ok=True)
    small.save(out_path, format="PNG")
    print(f"wrote {out_path} ({small.width}x{small.height})")


if __name__ == "__main__":
    draw_icon(Path(__file__).resolve().parent.parent / "app" / "icon.png")
