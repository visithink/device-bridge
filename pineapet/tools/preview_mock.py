#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""用 Pillow 模拟 MaixPy 的 image 模块，供本机预览和 UI 单元测试复用真实 render(canvas)。"""
from __future__ import annotations

import math
from PIL import Image, ImageDraw, ImageFont


class MockColor:
    @staticmethod
    def from_rgb(r, g, b):
        return (int(r), int(g), int(b))


class MockImageObj:
    def __init__(self, w=640, h=480, mode="RGB", pil_img=None):
        self._img = pil_img or Image.new(mode, (int(w), int(h)), (20, 28, 34))
        self._draw = ImageDraw.Draw(self._img)

    def width(self):
        return self._img.width

    def height(self):
        return self._img.height

    def resize(self, w, h):
        return MockImageObj(pil_img=self._img.resize((int(w), int(h)), Image.Resampling.NEAREST))

    @staticmethod
    def _pts_circle(x, y, r):
        return [int(x - r), int(y - r), int(x + r), int(y + r)]

    def draw_rect(self, x, y, w, h, color, thickness=1):
        x, y, w, h = int(x), int(y), int(w), int(h)
        if w <= 0 or h <= 0:
            return
        if thickness == -1:
            self._draw.rectangle([x, y, x + w - 1, y + h - 1], fill=color)
        else:
            for i in range(max(1, int(thickness))):
                self._draw.rectangle([x + i, y + i, x + w - 1 - i, y + h - 1 - i], outline=color)

    def draw_circle(self, cx, cy, r, color, thickness=1):
        box = self._pts_circle(cx, cy, r)
        if thickness == -1:
            self._draw.ellipse(box, fill=color)
        else:
            self._draw.ellipse(box, outline=color, width=max(1, int(thickness)))

    def draw_line(self, x1, y1, x2, y2, color, thickness=1):
        self._draw.line([int(x1), int(y1), int(x2), int(y2)], fill=color, width=max(1, int(thickness)))

    def draw_image(self, x, y, img):
        other = img._img if isinstance(img, MockImageObj) else img
        self._img.paste(other, (int(x), int(y)))

    def draw_string(self, x, y, text, color, font=None, wrap=False):
        fnt = font_for_name(font)
        self._draw.text((int(x), int(y)), str(text), fill=color, font=fnt)

    def string_size(self, text, font=None):
        fnt = font_for_name(font)
        bbox = fnt.getbbox(str(text))
        w = bbox[2] - bbox[0]
        # MaixPy SourceHanSans 标点较紧凑，模拟略缩 0.95 使预览接近真机
        return (int(w * 0.94) + 2, int((bbox[3] - bbox[1]) * 1.1) + 4)

    def save(self, path):
        self._img.save(path)


_FONT_PATHS = [
    r"C:\Windows\Fonts\msyh.ttc",
    r"C:\Windows\Fonts\simhei.ttf",
    "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
]
_FONT_CACHE = {}
_NAME_SIZE = {"pet24": 24, "pet20": 20, "pet18": 18, "pet16": 16, "pet14": 14, "pet12": 12}


def font_for_name(name):
    size = _NAME_SIZE.get(str(name or ""), 14)
    if size not in _FONT_CACHE:
        chosen = None
        for p in _FONT_PATHS:
            try:
                chosen = ImageFont.truetype(p, size)
                break
            except Exception:
                continue
        _FONT_CACHE[size] = chosen or ImageFont.load_default()
    return _FONT_CACHE[size]


class MockImageModule:
    IS_MOCK = True
    Color = MockColor
    Format = type("Fmt", (), {"FMT_RGB888": "RGB", "FMT_BGR888": "BGR"})

    @staticmethod
    def Image(w, h, fmt="RGB"):
        return MockImageObj(w, h)

    @staticmethod
    def load_font(name, path, size=16):
        _FONT_CACHE[int(size)] = None  # reset by size key mapping below
        key = next((k for k, v in _NAME_SIZE.items() if v == int(size)), None)
        if key:
            _FONT_CACHE[int(size)] = None
        # 重新按 Windows 字体加载
        for p in _FONT_PATHS:
            try:
                _FONT_CACHE[int(size)] = ImageFont.truetype(p, int(size))
                return _FONT_CACHE[int(size)]
            except Exception:
                continue
        return None

    @staticmethod
    def string_size(text, font=None):
        fnt = font_for_name(font)
        bbox = fnt.getbbox(str(text))
        return (int((bbox[2] - bbox[0]) * 0.94) + 2, bbox[3] - bbox[1])

    @staticmethod
    def load(path):
        try:
            return MockImageObj(pil_img=Image.open(path).convert("RGB"))
        except Exception:
            return None
