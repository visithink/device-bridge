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

    def base_ui():
        ui = app_mod.BridgeApp()
        ui.agent_ok = True
        ui.agent_info = {"device_id": "a"}
        ui.mode = "direct"
        ui.hub_online = True
        ui.peer_online = True
        ui.device_id = "a"
        ui.peer_id = "b"
        ui.voice.state = "ready"
        ui.message_title = "准备就绪"
        ui.message_body = "点右侧按钮，或按住麦克风说：“拍张照片”"
        return ui

    # 1. 对话页：气泡 + 快捷指令 + 按住说话
    ui1 = base_ui()
    ui1.add_chat("sys", "已连接对端 b · 直连模式 · 往返 22ms")
    ui1.add_chat("me", "看看对端现在温度和内存", sub="语音")
    ui1.add_chat("tool", "调用 b_sys_info · 128ms")
    ui1.add_chat("peer", "对端 b 温度 46.2℃，内存 210/457MB，已运行 3 小时 12 分。", sub="直连")
    cases = [("1_chat", ui1)]

    # 2. 画面页：对端抓拍 + 帧率
    ui2 = base_ui()
    ui2.tab = "live"
    ui2.live_mode = "peer"
    ui2.peer_frame_path = str(sample)
    ui2.live_fps = 0
    cases.append(("2_live_peer", ui2))

    # 3. 工具页：7 个工具 + 分页
    ui3 = base_ui()
    ui3.tab = "tools"
    cases.append(("3_tools", ui3))

    # 4. 任务页：3 条任务 + 新建
    ui4 = base_ui()
    ui4.tab = "tasks"
    now = time.time()
    ui4.tasks = [
        {"id": "s1", "title": "每天汇报状态", "kind": "daily", "time": "08:00", "enabled": True, "next_ts": now + 3600, "last_result": "温度 44℃，内存 226MB"},
        {"id": "s2", "title": "定时巡检", "kind": "interval", "every_min": 30, "enabled": True, "next_ts": now + 600, "last_result": "一切正常"},
        {"id": "s3", "title": "提醒休息", "kind": "daily", "time": "21:30", "enabled": False, "next_ts": 0, "last_result": ""},
    ]
    cases.append(("4_tasks", ui4))

    # 5. 设备页：状态 + 退出
    ui5 = base_ui()
    ui5.tab = "dev"
    cases.append(("5_dev", ui5))

    # 6. 新建任务抽屉
    ui6 = base_ui()
    ui6.tab = "tasks"
    ui6.tasks = list(ui4.tasks)
    ui6.sheet = {"kind": "task_new", "tpl": 0, "at": "08:00"}
    cases.append(("6_task_sheet", ui6))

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