#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""在电脑上渲染 松果灵宠 多个真实界面状态，输出预览拼图，供视觉验收。"""
from __future__ import annotations

import sys
import time
from pathlib import Path
from PIL import Image, ImageDraw

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path.insert(0, str(ROOT / "app"))
sys.path.insert(0, str(HERE))

import main as pet_main  # noqa: E402
import preview_mock  # noqa: E402


def make_sample_photo(path: Path):
    img = Image.new("RGB", (320, 240), (48, 74, 66))
    d = ImageDraw.Draw(img)
    for y in range(240):
        c = (30 + y // 5, 56 + y // 4, 70 + y // 6)
        d.line([(0, y), (320, y)], fill=c)
    d.ellipse([110, 70, 210, 180], fill=(220, 144, 68), outline=(140, 76, 34), width=4)
    d.ellipse([125, 85, 195, 145], fill=(255, 238, 202))
    d.ellipse([140, 104, 152, 116], fill=(30, 24, 30))
    d.ellipse([168, 104, 180, 116], fill=(30, 24, 30))
    d.arc([150, 115, 170, 130], 10, 170, fill=(30, 24, 30), width=2)
    img.save(path, format="JPEG", quality=85)


def build_states(out_dir: Path):
    pet_main.M_IMG = preview_mock.MockImageModule
    pet_main.load_fonts()
    _ = pet_main.pal()

    base_pet = {
        "name": "果仔", "level": 1, "xp": 42, "xp_need": 60, "xp_ratio": 0.7,
        "satiety": 76, "mood": 88, "energy": 64, "affection": 71,
        "nuts": 35, "mood_face": "happy", "mood_label": "开心", "resting": False,
        "form": 1, "stage_name": "松果崽", "top_skill": "社交 Lv.2",
        "next_stage": {"level": 5, "name": "松果精灵"}, "unread": 0, "friend_count": 1,
    }
    base_bridge = {"peers": ["10.145.25.2"], "link_online": True, "mode": "hub"}

    cases = []

    # 1. 初始常态
    ui = pet_main.PetApp()
    ui.pet = dict(base_pet)
    ui.bridge = dict(base_bridge)
    ui.ai_info = {"configured": False}
    ui.connected = True
    ui.reply = "主人你好呀！长按上方「按住说话」跟我说话，或者点右边按钮喂我吃松果～"
    ui.title = "松果灵宠"
    cases.append(("1_normal", ui))

    # 2. Lv5 进化 + 收到送礼来信 + 云端已就绪
    ui2 = pet_main.PetApp()
    ui2.pet = dict(base_pet, level=5, form=2, stage_name="松果精灵", mood_face="excited", unread=2,
                   next_stage={"level": 10, "name": "松果守护灵"}, top_skill="命令 Lv.4")
    ui2.bridge = dict(base_bridge)
    ui2.ai_info = {"configured": True}
    ui2.connected = True
    ui2.bubble = "谢谢你送我松果！好朋友 +1～"
    ui2.bubble_until = time.monotonic() + 10
    ui2.title = "收到好友礼物 · 栗栗"
    ui2.reply = "来自栗栗的包裹里装着 10 枚松果币！我已经迫不及待想回一份礼啦。"
    ui2._apply_effect({"anim": "gift"}, ui2.reply)
    cases.append(("2_evolve_social", ui2))

    # 3. HITL 危险操作确认弹窗（后台生成，前台只负责显示）
    ui3 = pet_main.PetApp()
    ui3.pet = dict(base_pet, level=10, form=3, stage_name="松果守护灵", mood_face="calm", form_color="gold")
    ui3.bridge = dict(base_bridge)
    ui3.connected = True
    ui3.pending = [{
        "confirm_id": "demo1234abcd",
        "title": "重启设备",
        "summary": "命令：reboot\n原因：宠物想重启系统让新配置生效\n风险：板子会短暂离线约 40 秒",
        "risk": "high",
        "expires_in": 162,
    }]
    cases.append(("3_confirm_shell", ui3))

    # 4. 云端识图确认（带本地预览原图）
    sample_path = out_dir / "sample_photo.jpg"
    make_sample_photo(sample_path)
    ui4 = pet_main.PetApp()
    ui4.pet = dict(base_pet, level=20, form=4, stage_name="万象松灵", mood_face="hungry")
    ui4.bridge = dict(base_bridge)
    ui4.connected = True
    ui4._load_preview(str(sample_path))
    ui4.pending = [{
        "confirm_id": "priv5678efgh",
        "title": "上传照片到云端模型",
        "summary": "将把这 1 张照片发到云端识图模型（其余数据不外传）。请确认预览画面里没有隐私内容。",
        "photo_path": str(sample_path),
        "risk": "privacy",
        "expires_in": 175,
    }]
    cases.append(("4_privacy_preview", ui4))

    # 5. 睡觉态 + 本地照片已拍预览
    ui5 = pet_main.PetApp()
    ui5.pet = dict(base_pet, energy=18, mood_face="sleepy", resting=True, level=3)
    ui5.bridge = dict(base_bridge, link_online=False)
    ui5.connected = True
    ui5._load_preview(str(sample_path))
    cases.append(("5_photo_preview", ui5))

    imgs = []
    for name, u in cases:
        canvas = preview_mock.MockImageObj(640, 480)
        u.render(canvas)
        p = out_dir / f"preview_{name}.png"
        canvas.save(p)
        imgs.append((name, Image.open(p)))
        print("rendered", p)

    # 拼成 2 列网格
    cols = 2
    rows = (len(imgs) + 1) // 2
    sheet = Image.new("RGB", (cols * 650 + 10, rows * 510 + 10), (12, 18, 24))
    sd = ImageDraw.Draw(sheet)
    for idx, (name, im) in enumerate(imgs):
        r, c = divmod(idx, cols)
        x, y = 10 + c * 650, 10 + r * 510
        sheet.paste(im, (x, y))
        sd.text((x + 8, y + 484), name, fill=(200, 220, 210))
    sheet_path = out_dir / "pet_ui_contact_sheet.png"
    sheet.save(sheet_path)
    print("contact sheet:", sheet_path)
    return sheet_path


if __name__ == "__main__":
    out = Path(sys.argv[1]) if len(sys.argv) > 1 else Path(__file__).resolve().parent / "previews"
    out.mkdir(parents=True, exist_ok=True)
    build_states(out)
