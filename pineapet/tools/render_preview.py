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
_DB_ROOT = ROOT.parent / "device_bridge" if (ROOT.parent / "device_bridge" / "dbridge").is_dir() else ROOT
sys.path.insert(0, str(_DB_ROOT))

import main as pet_main  # noqa: E402
import preview_mock  # noqa: E402
from dbridge.qr_py import make_qr  # noqa: E402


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
        "skills": {
            "shell": {"label": "命令", "lv": 3}, "file": {"label": "文件", "lv": 2},
            "vision": {"label": "视觉", "lv": 1}, "voice": {"label": "语音", "lv": 2},
            "social": {"label": "社交", "lv": 4}, "gpio": {"label": "硬件", "lv": 1},
        },
        "badges": ["初次贴贴", "小试牛刀"], "memory_count": 6,
    }
    base_bridge = {"peers": ["10.145.25.2"], "link_online": True, "mode": "hub"}

    cases = []

    # 1. 初始常态
    ui = pet_main.PetApp()
    ui.pet = dict(base_pet)
    ui.bridge = dict(base_bridge)
    ui.ai_info = {"configured": False}
    ui.connected = True
    ui.reply = "主人你好呀！点下方的 喂食 / 玩耍 / 训练 / 睡觉 会弹出操作抽屉，也可以长按「按住说话」跟我聊天～"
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

    # 6. 2.0 对话页：气泡流 + 右侧翻页/朗读/清空 + 快捷指令 + 底行说话
    ui6 = pet_main.PetApp()
    ui6.pet = dict(base_pet)
    ui6.bridge = dict(base_bridge)
    ui6.connected = True
    ui6.view = "chat"
    t0 = time.time()
    ui6.chat_messages = [
        {"role": "user", "text": "帮我看看系统状态，再告诉我今天要做什么", "ts": t0 - 240, "title": ""},
        {"role": "pet", "text": "系统运行正常：CPU 约 48°C，内存还剩 62%。今天 08:00 有一次「喝水」提醒，别忘了哦～", "ts": t0 - 220, "title": "松果灵宠"},
        {"role": "user", "text": "添加工具 查温度 = cat /sys/class/thermal/thermal_zone0/temp", "ts": t0 - 120, "title": ""},
        {"role": "pet", "text": "工具「查温度」登记好啦！以后说「运行工具 查温度」我就能帮你读取 CPU 温度。", "ts": t0 - 110, "title": "松果灵宠"},
        {"role": "user", "text": "运行工具 查温度", "ts": t0 - 40, "title": ""},
        {"role": "pet", "text": "查温度 运行完成：48200（约 48.2°C），板子体温很健康～", "ts": t0 - 30, "title": "松果灵宠"},
    ]
    cases.append(("6_chat", ui6))

    # 7. 2.0 实时画面页：480×320 取景 + LIVE 徽标 + 帧率 + 3 个 50 高按钮
    ui7 = pet_main.PetApp()
    ui7.pet = dict(base_pet)
    ui7.bridge = dict(base_bridge)
    ui7.connected = True
    ui7.view = "live"
    ui7.live_frame = preview_mock.MockImageModule.load(str(sample_path)).resize(480, 320)
    ui7.live_fps = 27.0
    ui7.live_note = "已存本机 · 点「问问宠物」让我看看这张"
    ui7.live_note_until = time.monotonic() + 60
    cases.append(("7_live", ui7))

    # 8. 2.0 工具页：自定义工具卡片 + 内建能力 chips + 提示卡
    ui8 = pet_main.PetApp()
    ui8.pet = dict(base_pet, custom_tools=[
        {"id": "t1", "name": "查温度", "description": "读取 CPU 温度", "command": "cat /sys/class/thermal/thermal_zone0/temp", "run_count": 3},
        {"id": "t2", "name": "看看磁盘", "description": "剩余空间", "command": "df -h /root", "run_count": 1},
    ])
    ui8.bridge = dict(base_bridge)
    ui8.connected = True
    ui8.view = "tools"
    ui8.builtin_tools = [
        {"name": "board_shell", "label": "终端命令"}, {"name": "board_fs", "label": "文件读写"},
        {"name": "board_process", "label": "进程管理"}, {"name": "board_sys", "label": "系统信息"},
        {"name": "board_camera", "label": "本机拍照"}, {"name": "board_vision", "label": "云端识图"},
        {"name": "board_tts", "label": "语音朗读"}, {"name": "board_led", "label": "补光灯"},
        {"name": "board_gpio", "label": "GPIO/PWM"},
    ]
    cases.append(("8_tools", ui8))

    # 9. 2.0 定时页：任务卡片 + 开关/删除 + 快速添加 chips
    now = time.time()
    ui9 = pet_main.PetApp()
    ui9.pet = dict(base_pet, schedules=[
        {"id": "s1", "title": "喝水", "kind": "daily", "time": "08:00", "enabled": True, "next_ts": now + 3600 * 8,
         "run_count": 2, "last_ts": now - 600, "last_ok": True, "last_result": "已提醒"},
        {"id": "s2", "title": "起来活动一下", "kind": "interval", "every_min": 30, "enabled": True, "next_ts": now + 1500,
         "run_count": 5, "last_ts": now - 120, "last_ok": False, "last_result": "云端暂不可用，只送到提醒"},
        {"id": "s3", "title": "收衣服", "kind": "once", "enabled": False, "next_ts": now + 300, "run_count": 0},
    ])
    ui9.bridge = dict(base_bridge)
    ui9.connected = True
    ui9.view = "sched"
    cases.append(("9_sched", ui9))

    # 10. 3.0 设备页（原 DeviceBridge 并入）：状态条 + 6 个跨板动作 + 刷新 + 结果卡（成功态）
    ui10 = pet_main.PetApp()
    ui10.pet = dict(base_pet)
    ui10.bridge = {"mode": "direct", "link_online": True, "device_id": "a", "peers": ["b"], "simulated": False}
    ui10.connected = True
    ui10.view = "bridge"
    ui10.bridge_result = {
        "title": "对端 b 在线",
        "body": "同步调用往返正常 · 耗时 23 ms",
        "ok": True,
        "ts": time.time(),
    }
    cases.append(("10_bridge_ok", ui10))

    # 11. 设备页失败态：对端未连通 + 补光灯已开
    ui11 = pet_main.PetApp()
    ui11.pet = dict(base_pet)
    ui11.bridge = {"mode": "direct", "link_online": False, "device_id": "a", "peers": ["b"], "simulated": False}
    ui11.connected = True
    ui11.view = "bridge"
    ui11.led_on = True
    ui11.bridge_result = {
        "title": "对端未连通",
        "body": "请确认两块板在同一 Wi-Fi/热点、对端 Agent 在线，并已运行 direct-setup 同步地址。",
        "ok": False,
        "ts": time.time(),
    }
    cases.append(("11_bridge_fail", ui11))

    # 12~15. 3.1 陪伴页 4 个照顾键的底部操作抽屉：喂食 / 玩耍 / 训练 / 睡觉
    ui12 = pet_main.PetApp()
    ui12.pet = dict(base_pet)
    ui12.bridge = dict(base_bridge)
    ui12.connected = True
    ui12.sheet = {"kind": "feed"}
    cases.append(("12_sheet_feed", ui12))

    ui13 = pet_main.PetApp()
    ui13.pet = dict(base_pet)
    ui13.bridge = dict(base_bridge)
    ui13.connected = True
    ui13.sheet = {"kind": "play"}
    cases.append(("13_sheet_play", ui13))

    ui14 = pet_main.PetApp()
    ui14.pet = dict(base_pet, level=3, xp=20, xp_need=80, xp_ratio=0.25)
    ui14.bridge = dict(base_bridge)
    ui14.connected = True
    ui14.sheet = {"kind": "train"}
    cases.append(("14_sheet_train", ui14))

    ui15 = pet_main.PetApp()
    ui15.pet = dict(base_pet, energy=18, mood_face="sleepy", resting=True)
    ui15.bridge = dict(base_bridge)
    ui15.connected = True
    ui15.sheet = {"kind": "sleep"}
    cases.append(("15_sheet_sleep", ui15))

    # 16~20. 「更多」二级抽屉：更多操作 / 串门社交 / 委派对端 / 灵宠档案 / 好友来信
    ui16 = pet_main.PetApp()
    ui16.pet = dict(base_pet, unread=2)
    ui16.bridge = dict(base_bridge)
    ui16.connected = True
    ui16.sheet = {"kind": "more"}
    cases.append(("16_sheet_more", ui16))

    ui17 = pet_main.PetApp()
    ui17.pet = dict(base_pet)
    ui17.bridge = dict(base_bridge, link_online=False)
    ui17.connected = True
    ui17.sheet = {"kind": "social"}
    cases.append(("17_sheet_social", ui17))

    ui18 = pet_main.PetApp()
    ui18.pet = dict(base_pet, level=5, form=2, stage_name="松果精灵", xp=130, xp_need=180, xp_ratio=0.72,
                    next_stage={"level": 10, "name": "松果守护灵"}, top_skill="命令 Lv.4")
    ui18.bridge = dict(base_bridge)
    ui18.connected = True
    ui18.sheet = {"kind": "delegate"}
    cases.append(("18_sheet_delegate", ui18))

    ui19 = pet_main.PetApp()
    ui19.pet = dict(base_pet, level=5, form=2, stage_name="松果精灵", xp=130, xp_need=180, xp_ratio=0.72,
                    next_stage={"level": 10, "name": "松果守护灵"}, top_skill="命令 Lv.4")
    ui19.bridge = dict(base_bridge)
    ui19.connected = True
    ui19.sheet = {"kind": "dossier"}
    cases.append(("19_sheet_dossier", ui19))

    ui20 = pet_main.PetApp()
    ui20.pet = dict(base_pet, unread=2, inbox=[
        {"from_pet": "栗栗", "kind": "gift", "text": "送你 10 枚松果币，请你吃松子！", "read": False},
        {"from_pet": "栗栗", "kind": "message", "text": "今天也要开开心心呀，有空来串门～", "read": False},
        {"from_pet": "栗栗", "kind": "praise", "text": "你真是最棒的小伙伴！", "read": True},
    ])
    ui20.bridge = dict(base_bridge)
    ui20.connected = True
    ui20.sheet = {"kind": "inbox"}
    cases.append(("20_sheet_inbox", ui20))

    # 21~22. 3.2 AI 设置抽屉：待扫码（真实二维码） / 已连接
    ui21 = pet_main.PetApp()
    ui21.pet = dict(base_pet)
    ui21.bridge = dict(base_bridge)
    ui21.connected = True
    ui21.ai_info = {"configured": False, "enabled": True, "model": "MiniCPM5-1B",
                    "endpoint": "https://api.modelbest.cn/v1", "note": "尚未配置个人 API Key"}
    ui21.sheet = {"kind": "ai"}
    pair_url = "http://10.145.24.1:45678/ai-setup?code=123456"
    qr = make_qr(pair_url)
    ui21._ai_setup = {
        "active": True, "code": "123456", "url": pair_url, "port": 45678,
        "qr_size": qr["size"], "qr_rows": qr["rows"], "expires_in": 300,
        "deadline": time.monotonic() + 245,
    }
    cases.append(("21_sheet_ai_pair", ui21))

    ui22 = pet_main.PetApp()
    ui22.pet = dict(base_pet)
    ui22.bridge = dict(base_bridge)
    ui22.connected = True
    ui22.ai_info = {"configured": True, "enabled": True, "model": "deepseek-chat",
                    "endpoint": "https://api.deepseek.com/v1", "note": ""}
    ui22.sheet = {"kind": "ai"}
    cases.append(("22_sheet_ai_connected", ui22))

    # 23~24. 3.3 远端配置抽屉：待扫码（真实二维码） / 已注册在线
    ui23 = pet_main.PetApp()
    ui23.pet = dict(base_pet)
    ui23.bridge = dict(base_bridge)
    ui23.connected = True
    ui23.remote_info = {"configured": False, "server": "", "device_id": "a", "device_name": "果仔-a",
                        "registered": False, "online": False}
    ui23.sheet = {"kind": "remote"}
    remote_url = "http://10.145.24.1:45679/remote-setup?code=654321"
    rqr = make_qr(remote_url)
    ui23._remote_setup = {
        "active": True, "code": "654321", "url": remote_url, "port": 45679,
        "qr_size": rqr["size"], "qr_rows": rqr["rows"], "expires_in": 300,
        "deadline": time.monotonic() + 245,
    }
    cases.append(("23_sheet_remote_pair", ui23))

    ui24 = pet_main.PetApp()
    ui24.pet = dict(base_pet)
    ui24.bridge = dict(base_bridge)
    ui24.connected = True
    ui24.remote_info = {
        "configured": True, "server": "https://bridge.example.com:17900", "device_id": "a",
        "device_name": "果仔-a", "registered": True, "online": True,
        "last_error": "", "last_error_code": "",
    }
    ui24.sheet = {"kind": "remote"}
    cases.append(("24_sheet_remote_connected", ui24))

    # 25. 3.4 主动生活：宠物自己溜达 + 说话（液态浮动 + 粒子）
    ui25 = pet_main.PetApp()
    ui25.pet = dict(base_pet, diary_count=4, streak=3, achievement_got=3, achievement_total=10)
    ui25.bridge = dict(base_bridge)
    ui25.connected = True
    ui25._handle_event({"seq": 1, "type": "life", "act": "stroll", "face": "curious",
                        "text": "我在这儿溜达一下，顺便看看主人在忙什么～", "reason": "idle"})
    ui25.title = "松果灵宠"
    cases.append(("25_home_proactive_life", ui25))

    # 26. 3.4 档案 › 日记
    ui26 = pet_main.PetApp()
    ui26.pet = dict(base_pet, diary_count=4, streak=3, achievement_got=3, achievement_total=10)
    ui26.bridge = dict(base_bridge)
    ui26.connected = True
    ui26.diary = [
        {"day": "2026-12-23", "text": "今天主人摸了我三次头，还一起把购物车修好了，我很得意。", "stats": {"xp": 18}},
        {"day": "2026-12-22", "text": "练了命令，学会看目录了，主人夸我聪明。", "stats": {"xp": 12}},
        {"day": "2026-12-21", "text": "栗栗来串门，互相送了松果，交到第一个朋友。", "stats": {"xp": 9}},
    ]
    ui26.sheet = {"kind": "diary"}
    cases.append(("26_sheet_diary", ui26))

    # 27. 3.4 档案 › 成就
    ui27 = pet_main.PetApp()
    ui27.pet = dict(base_pet, diary_count=4, streak=3, achievement_got=3, achievement_total=10)
    ui27.bridge = dict(base_bridge)
    ui27.connected = True
    ui27.achv = {"got": 3, "total": 6, "achievements": [
        {"id": "care_50", "name": "被照顾 50 次", "desc": "累计照顾次数", "got": True, "cur": 50, "target": 50, "reward": 20},
        {"id": "care_200", "name": "被照顾 200 次", "desc": "长期陪伴", "got": False, "cur": 84, "target": 200, "reward": 60},
        {"id": "tasks_20", "name": "帮主人干 20 件活", "desc": "委派任务完成数", "got": True, "cur": 20, "target": 20, "reward": 30},
        {"id": "xp_1000", "name": "累计 1000 EXP", "desc": "成长总量", "got": False, "cur": 320, "target": 1000, "reward": 80},
        {"id": "diary_7", "name": "写满 7 篇日记", "desc": "每天一篇", "got": False, "cur": 4, "target": 7, "reward": 40},
        {"id": "streak_3", "name": "连续陪伴 3 天", "desc": "不间断", "got": True, "cur": 3, "target": 3, "reward": 25},
    ]}
    ui27.sheet = {"kind": "achv"}
    cases.append(("27_sheet_achv", ui27))

    # 28. 3.4 档案 › 成长周报
    ui28 = pet_main.PetApp()
    ui28.pet = dict(base_pet, diary_count=4, streak=3, achievement_got=3, achievement_total=10)
    ui28.bridge = dict(base_bridge)
    ui28.connected = True
    ui28.report = {
        "ok": True, "days": 7, "xp": 214, "care": 26, "tasks": 7, "social": 4, "chats": 51,
        "diary_days": 5, "active_days": 5, "streak": 3, "level": 4, "stage_name": "松果崽",
        "total_xp": 512, "top_skill": "社交 Lv.4", "achievements": ["被照顾 50 次", "连续陪伴 3 天"],
        "series": [{"day": f"2026-12-{17 + i:02d}", "xp": v} for i, v in enumerate([12, 30, 8, 44, 26, 51, 43])],
    }
    ui28.sheet = {"kind": "report"}
    cases.append(("28_sheet_report", ui28))

    # 29. 3.4 AI 抽屉里的「全链路自检」结果
    ui29 = pet_main.PetApp()
    ui29.pet = dict(base_pet)
    ui29.bridge = dict(base_bridge)
    ui29.connected = True
    ui29.ai_info = {"configured": True, "enabled": True, "model": "deepseek-chat",
                    "endpoint": "https://api.deepseek.com/v1", "note": ""}
    ui29.sheet = {"kind": "ai"}
    ui29.set_dialog("AI 全链路自检",
                    "云端链路可用\n✅ 对话：收到回复（1.2s）\n✅ 朗读：合成成功（0.8s）\n✋ 识图：配置就绪，按需确认",
                    "云端全通，随时能聊～")
    cases.append(("29_ai_probe_result", ui29))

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
