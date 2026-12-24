#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""3.6 动态场景预览：16 套四季×时段主题 + 雪人/雪仗/季节玩耍/冬季玩耍抽屉。"""
from __future__ import annotations

import sys
import time
from pathlib import Path
from PIL import Image, ImageDraw

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path.insert(0, str(ROOT / "app"))
sys.path.insert(0, str(HERE))
_DB_ROOT = ROOT.parent / "device_bridge" if (ROOT.parent / "device_bridge" / "dbridge").is_dir() else ROOT
sys.path.insert(0, str(_DB_ROOT))

import main as pet_main  # noqa: E402
import preview_mock  # noqa: E402

BASE_PET = {
    "name": "果仔", "level": 12, "xp": 142, "xp_need": 260, "xp_ratio": 0.55,
    "satiety": 76, "mood": 88, "energy": 64, "affection": 71,
    "nuts": 35, "mood_face": "happy", "mood_label": "开心", "resting": False,
    "form": 3, "stage_name": "松果守护灵", "top_skill": "社交 Lv.4",
    "next_stage": {"level": 20, "name": "万象松灵"}, "unread": 0, "friend_count": 1,
    "badges": ["初次贴贴", "小试牛刀"], "memory_count": 6,
}
BASE_BRIDGE = {"peers": ["b"], "link_online": True, "mode": "direct", "device_id": "a"}


def make_ui(override="", snowman=0.0):
    ui = pet_main.PetApp()
    ui.pet = dict(BASE_PET, scene={"theme_override": override, "snowman": snowman})
    ui.bridge = dict(BASE_BRIDGE)
    ui.ai_info = {"configured": True, "enabled": True, "model": "deepseek-chat"}
    ui.connected = True
    return ui


def shot(ui, path: Path):
    canvas = preview_mock.MockImageObj(640, 480)
    ui.render(canvas)
    canvas.save(path)
    return Image.open(path)


def grid(items, out_path: Path, cols: int = 4):
    w, h, gap, lab = 640, 480, 10, 28
    rows = (len(items) + cols - 1) // cols
    sheet = Image.new("RGB", (cols * (w + gap) + gap, rows * (h + lab + gap) + gap), (12, 18, 24))
    d = ImageDraw.Draw(sheet)
    for idx, (name, im) in enumerate(items):
        r, c = divmod(idx, cols)
        x = gap + c * (w + gap)
        y = gap + r * (h + lab + gap)
        sheet.paste(im, (x, y))
        d.text((x + 8, y + h + 6), name, fill=(210, 228, 218))
    sheet.save(out_path, quality=88)
    return out_path


def build(out_dir: Path):
    out_dir.mkdir(parents=True, exist_ok=True)
    pet_main.M_IMG = preview_mock.MockImageModule
    pet_main.load_fonts()
    _ = pet_main.pal()
    pdir = out_dir / "_states"
    pdir.mkdir(exist_ok=True)

    # 16 套主题
    themes = []
    for theme in pet_main.SCENE_THEME_KEYS:
        ui = make_ui(theme, snowman=(time.time() - 60) if theme.startswith("winter_") else 0.0)
        themes.append((theme, shot(ui, pdir / f"theme_{theme}.png")))
    grid(themes, out_dir / "scene_themes_16.jpg", cols=4)

    # 互动状态
    fx = []
    # 1 冬季堆雪人完成
    ui = make_ui("winter_day", time.time() - 60)
    ui.scene_fx = None
    fx.append(("snowman_built", shot(ui, pdir / "fx_snowman_built.png")))
    # 2 堆建中（进度约 50%）
    ui = make_ui("winter_day", 0.0)
    ui._trigger_scene_fx("snowman_build")
    ui.scene_fx["start"] -= 1.45
    fx.append(("snowman_building", shot(ui, pdir / "fx_snowman_building.png")))
    # 3 打雪仗：扔雪球
    ui = make_ui("winter_day", time.time() - 60)
    ui._trigger_scene_fx("snowball_throw")
    ui.cheer_until = time.monotonic() + 2
    ui.scene_fx["start"] -= 0.5
    fx.append(("snowball_throw", shot(ui, pdir / "fx_snowball_throw.png")))
    # 4 打雪仗：被击中
    ui = make_ui("winter_day", time.time() - 60)
    ui._trigger_scene_fx("snowball_hit")
    ui.scene_fx["start"] -= 0.35
    fx.append(("snowball_hit", shot(ui, pdir / "fx_snowball_hit.png")))
    # 5 春天追花瓣
    ui = make_ui("spring_day", 0.0)
    ui._trigger_scene_fx("petals")
    ui.scene_fx["start"] -= 1.2
    fx.append(("spring_petals", shot(ui, pdir / "fx_spring_petals.png")))
    # 6 夏夜扑萤火虫
    ui = make_ui("summer_night", 0.0)
    ui._trigger_scene_fx("fireflies")
    ui.scene_fx["start"] -= 1.2
    fx.append(("summer_fireflies", shot(ui, pdir / "fx_summer_fireflies.png")))
    # 7 秋天扫落叶
    ui = make_ui("autumn_day", 0.0)
    ui._trigger_scene_fx("leaves")
    ui.scene_fx["start"] -= 1.2
    fx.append(("autumn_leaves", shot(ui, pdir / "fx_autumn_leaves.png")))
    # 8 春季玩耍抽屉
    ui = make_ui("spring_day", 0.0)
    ui.sheet = {"kind": "play"}
    fx.append(("play_sheet_spring", shot(ui, pdir / "fx_play_sheet_spring.png")))
    # 9 冬季玩耍抽屉
    ui = make_ui("winter_day", time.time() - 60)
    ui.sheet = {"kind": "play"}
    fx.append(("play_sheet_winter", shot(ui, pdir / "fx_play_sheet_winter.png")))
    # 10 夏夜玩耍抽屉
    ui = make_ui("summer_night", 0.0)
    ui.sheet = {"kind": "play"}
    fx.append(("play_sheet_summer_night", shot(ui, pdir / "fx_play_sheet_summer_night.png")))
    # 11 秋日玩耍抽屉
    ui = make_ui("autumn_dusk", 0.0)
    ui.sheet = {"kind": "play"}
    fx.append(("play_sheet_autumn_dusk", shot(ui, pdir / "fx_play_sheet_autumn_dusk.png")))
    # 12 9 点冬日清晨（用户举例）
    ui = make_ui("winter_morning", time.time() - 60)
    fx.append(("winter_morning_9am", shot(ui, pdir / "fx_winter_morning_9am.png")))
    grid(fx, out_dir / "scene_interactions.jpg", cols=3)

    # 3.7 云端 AI 场景导演：整幅覆盖舞台 + AI 场景抽屉四种状态
    demo = HERE / "previews" / "ai_scene_demo.jpg"
    if demo.is_file():
        ai_items = []
        now_ts = time.time()
        ui = make_ui("winter_night", 0.0)
        ui.ai_info = {"configured": True, "enabled": True, "model": "MiniCPM5-1B", "image_model": "seedream-3.0"}
        ui.pet["scene"]["ai"] = {
            "status": "ready", "active": True, "path": str(demo), "title": "雪夜小木屋",
            "caption": "炉火暖暖的，我在雪地里打滚", "remaining_s": 3600, "remaining": 8, "daily_cap": 10,
            "expires_ts": now_ts + 3600, "ts": now_ts,
        }
        ui._reset_ai_scene_cache()
        ui.bubble = "炉火暖暖的，我在雪地里打滚"
        ui.bubble_until = time.monotonic() + 20
        ai_items.append(("ai_scene_stage_cover", shot(ui, pdir / "ai_stage_cover.png")))
        ui.sheet = {"kind": "aiscene"}
        ai_items.append(("aiscene_sheet_active", shot(ui, pdir / "ai_sheet_active.png")))
        ui2 = make_ui("winter_night", 0.0)
        ui2.ai_info = {"configured": True, "enabled": True, "model": "MiniCPM5-1B", "image_model": "seedream-3.0"}
        ui2.pet["scene"]["ai"] = {"status": "idle", "active": False, "remaining": 8, "daily_cap": 10}
        ui2.sheet = {"kind": "aiscene"}
        ai_items.append(("aiscene_sheet_idle", shot(ui2, pdir / "ai_sheet_idle.png")))
        ui3 = make_ui("winter_night", 0.0)
        ui3.ai_info = {"configured": True, "enabled": True, "model": "MiniCPM5-1B", "image_model": ""}
        ui3.sheet = {"kind": "aiscene"}
        ai_items.append(("aiscene_sheet_need_setup", shot(ui3, pdir / "ai_sheet_need_setup.png")))
        ui4 = make_ui("winter_night", 0.0)
        ui4.ai_info = {"configured": True, "enabled": True, "model": "MiniCPM5-1B", "image_model": "seedream-3.0"}
        ui4.pet["scene"]["ai"] = {"status": "generating", "active": False, "idea": "雪夜小木屋", "remaining": 9, "daily_cap": 10}
        ui4.sheet = {"kind": "aiscene"}
        ai_items.append(("aiscene_sheet_generating", shot(ui4, pdir / "ai_sheet_generating.png")))
        ui5 = make_ui("spring_day", 0.0)
        ui5.ai_info = {"configured": True, "enabled": True, "model": "MiniCPM5-1B", "image_model": "seedream-3.0"}
        ui5.pet["scene"]["ai"] = {"status": "idle", "active": False, "remaining": 8, "daily_cap": 10}
        ui5.sheet = {"kind": "more"}
        ai_items.append(("more_sheet_with_ai_scene_tile", shot(ui5, pdir / "ai_more_sheet.png")))
        grid(ai_items, out_dir / "ai_scene_v37.jpg", cols=2)
    return out_dir


if __name__ == "__main__":
    out = Path(sys.argv[1]) if len(sys.argv) > 1 else HERE / "previews"
    print("scene previews ->", build(out))