#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""在电脑上渲染 DeviceBridge 2.0 多个真实界面状态，输出预览图，供小屏 UX 视觉验收。

用法：python -B tools/render_preview.py [输出目录，默认 tools/previews]
"""
from __future__ import annotations

import contextlib
import importlib.util
import sys
import time
import types
from pathlib import Path
from PIL import Image, ImageDraw

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent


def _find_mock():
    for cand in (ROOT / "pineapet" / "tools", ROOT.parent / "pineapet" / "tools"):
        if (cand / "preview_mock.py").is_file():
            return cand
    raise SystemExit("未找到 pineapet/tools/preview_mock.py（单仓或开发包布局均可）")


MOCK_DIR = _find_mock()
if str(MOCK_DIR) not in sys.path:
    sys.path.insert(0, str(MOCK_DIR))
import preview_mock  # noqa: E402


def load_app():
    for name in ("maix", "maix.app", "maix.audio", "maix.display", "maix.image", "maix.touchscreen", "maix.sensevoice"):
        sys.modules.setdefault(name, types.ModuleType(name))
    maix = sys.modules["maix"]
    for sub in ("app", "audio", "display", "image", "touchscreen", "sensevoice"):
        setattr(maix, sub, sys.modules[f"maix.{sub}"])
    sys.modules["maix.app"].get_sys_config_kv = lambda *a, **k: "0"
    sys.modules["maix.app"].set_sys_config_kv = lambda *a, **k: None
    sys.modules["maix.app"].need_exit = lambda: False
    spec = importlib.util.spec_from_file_location("dbridge_app_main_preview", ROOT / "app" / "main.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def make_sample_photo(path: Path):
    img = Image.new("RGB", (320, 240), (44, 68, 62))
    d = ImageDraw.Draw(img)
    for y in range(240):
        d.line([(0, y), (320, y)], fill=(26 + y // 5, 52 + y // 4, 66 + y // 6))
    d.ellipse([110, 70, 210, 180], fill=(220, 144, 68), outline=(140, 76, 34), width=4)
    d.ellipse([125, 85, 195, 145], fill=(255, 238, 202))
    d.ellipse([140, 104, 152, 116], fill=(30, 24, 30))
    d.ellipse([168, 104, 180, 116], fill=(30, 24, 30))
    d.arc([150, 115, 170, 130], 10, 170, fill=(30, 24, 30), width=2)
    img.save(path, format="JPEG", quality=85)


def build_states(out_dir: Path):
    app_mod = load_app()
    app_mod.image = preview_mock.MockImageModule
    app_mod._PALETTE = None
    app_mod.load_fonts()

    sample = out_dir / "db_sample_photo.jpg"
    make_sample_photo(sample)

    cases = []

    def base_ui():
        ui = app_mod.BridgeApp()
        ui.agent_ok = True
        ui.agent_info = {"device_id": "a"}
        ui.mode = "hub"
        ui.hub_online = True
        ui.peer_online = True
        ui.device_id = "a"
        ui.peer_id = "b"
        ui.voice.state = "ready"
        ui.message_title = "准备就绪"
        ui.message_body = "点右侧按钮，或按住麦克风说：“拍张照片”"
        return ui

    # 1. 常态：语音就绪 + 三灯全绿 + 无画面
    cases.append(("1_idle", base_ui()))

    # 2. 拍照完成：预览 + 结果卡
    ui2 = base_ui()
    ui2.preview_path = sample
    ui2.preview_caption = "对端 b · 320×240"
    ui2.message_title = "对端 b 拍照完成"
    ui2.message_body = "已收到对端画面：320×240，约 18 KB，耗时 420 ms。"
    ui2.led_on = True
    cases.append(("2_capture_led_on", ui2))

    # 3. AI 互聊进行中（禁用态）
    ui3 = base_ui()
    ui3.busy_kind = "call"
    ui3.busy_label = "正在测试连通"
    ui3.busy_since = time.monotonic() - 1.2
    ui3.voice_text = "帮我对端拍张照片"
    ui3.peer_online = None
    cases.append(("3_busy", ui3))

    # 4. 录音中
    ui4 = base_ui()
    ui4.recording = True
    ui4.record_started = time.monotonic() - 2.3
    ui4.voice_text = "问对端AI：你好呀"
    cases.append(("4_recording", ui4))

    imgs = []
    for name, u in cases:
        canvas = preview_mock.MockImageObj(640, 480)
        u.render(canvas)
        p = out_dir / f"db_preview_{name}.png"
        canvas.save(p)
        imgs.append((name, Image.open(p)))
        print("rendered", p)

    cols = 2
    rows = (len(imgs) + 1) // 2
    sheet = Image.new("RGB", (cols * 650 + 10, rows * 510 + 10), (12, 18, 24))
    sd = ImageDraw.Draw(sheet)
    for idx, (name, im) in enumerate(imgs):
        r, c = divmod(idx, cols)
        x, y = 10 + c * 650, 10 + r * 510
        sheet.paste(im, (x, y))
        sd.text((x + 8, y + 484), name, fill=(200, 220, 210))
    sheet_path = out_dir / "db_ui_contact_sheet.png"
    sheet.save(sheet_path)
    print("contact sheet:", sheet_path)
    return sheet_path


if __name__ == "__main__":
    out = Path(sys.argv[1]) if len(sys.argv) > 1 else HERE / "previews"
    out.mkdir(parents=True, exist_ok=True)
    build_states(out)