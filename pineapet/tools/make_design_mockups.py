#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""生成「松果灵宠 2.0」小屏 UI 设计线框图与任务流程图（实施前的设计稿）。

输出到 tools/previews/design/：
  - design_flow.jpg     任务流程图（输入 → 路由/执行 → 反馈闭环）
  - design_screens.jpg  5 个新界面线框 + 触控规格对照
  - design_home/chat/live/tools/schedule.jpg 单屏大图
"""
from __future__ import annotations

import sys
from pathlib import Path
from PIL import Image, ImageDraw

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from preview_mock import font_for_name  # noqa: E402

W, H = 640, 480
BG = (10, 17, 30)
PANEL = (19, 31, 48)
PANEL2 = (26, 42, 64)
PANEL3 = (33, 53, 80)
BORDER = (43, 67, 92)
MINT = (45, 212, 191)
SKY = (56, 189, 248)
AMBER = (251, 191, 36)
TEXT = (241, 247, 255)
MUTED = (154, 174, 196)
DIM = (108, 130, 154)
PINK = (244, 114, 182)
RED = (248, 113, 113)
GREEN = (52, 211, 153)

TABS = [
    ("陪伴", (8, 430, 120, 46)),
    ("对话", (132, 430, 120, 46)),
    ("画面", (256, 430, 128, 46)),
    ("工具", (388, 430, 120, 46)),
    ("定时", (512, 430, 120, 46)),
]

# 与实施代码保持一致的布局坐标（设计稿即蓝图）
LAYOUT = {
    "header": (8, 6, 624, 42),
    "bridge": (432, 8, 92, 38),
    "exit": (530, 8, 94, 38),
    "stage": (14, 52, 612, 222),
    "sprite": (142, 58, 356, 204),
    "inbox": (24, 62, 116, 28),
    "close_preview": (500, 60, 40, 34),
    "stats": (14, 278, 612, 32),
    "feed": (14, 314, 148, 50), "play": (168, 314, 148, 50),
    "train": (322, 314, 148, 50), "sleep": (476, 314, 148, 50),
    "mic": (14, 370, 286, 54), "photo": (306, 370, 100, 54),
    "vision": (412, 370, 100, 54), "social": (518, 370, 108, 54),
    "chat_panel": (14, 52, 552, 264),
    "chat_page_up": (576, 56, 46, 46), "chat_page_down": (576, 112, 46, 46),
    "chat_speak": (576, 168, 46, 46), "chat_clear": (576, 224, 46, 46),
    "chip_status": (14, 326, 146, 42), "chip_photo": (166, 326, 146, 42),
    "chip_social": (318, 326, 146, 42), "chip_vision": (470, 326, 156, 42),
    "chat_mic": (14, 374, 420, 50), "chat_speak_bottom": (442, 374, 86, 50),
    "chat_latest": (536, 374, 88, 50),
    "viewfinder": (80, 52, 480, 320),
    "live_snap": (80, 376, 140, 50), "live_ask": (236, 376, 180, 50),
    "live_close": (432, 376, 128, 50),
    "tools_page_up": (576, 82, 46, 46), "tools_page_down": (576, 138, 46, 46),
    "sched_page_up": (576, 82, 46, 46), "sched_page_down": (576, 138, 46, 46),
    "sched_chip1": (14, 322, 196, 50), "sched_chip2": (214, 322, 196, 50),
    "sched_chip3": (414, 322, 212, 50),
}


def font(size):
    return font_for_name(f"pet{size}" if size in (12, 14, 16, 18, 20, 24) else "pet14")


def card(d, x, y, w, h, fill=PANEL, outline=BORDER, r=10, width=1):
    d.rounded_rectangle([x, y, x + w - 1, y + h - 1], radius=r, fill=fill, outline=outline, width=width)


def text(d, x, y, s, size=14, color=TEXT, anchor="la"):
    d.text((x, y), s, font=font(size), fill=color, anchor=anchor)


def center_text(d, rect, s, size=14, color=TEXT, sub=None, sub_color=None, sub_size=12):
    x, y, w, h = rect
    if sub:
        text(d, x + w // 2, y + h // 2 - 10, s, size, color, anchor="mm")
        text(d, x + w // 2, y + h // 2 + 11, sub, sub_size, sub_color or MUTED, anchor="mm")
    else:
        text(d, x + w // 2, y + h // 2, s, size, color, anchor="mm")


def header(d, title="松果灵宠"):
    x, y, w, h = LAYOUT["header"]
    card(d, x, y, w, h, PANEL, BORDER, 12)
    d.ellipse([14, 11, 40, 37], fill=(255, 214, 92), outline=(180, 120, 30), width=1)
    text(d, 30, 24, "果", 14, (80, 46, 16), anchor="mm")
    text(d, 46, 14, "果仔", 18, TEXT)
    card(d, 100, 13, 46, 26, PANEL3, BORDER, 9)
    center_text(d, (100, 13, 46, 26), "Lv.9", 14, AMBER)
    text(d, 154, 16, "松果守护灵", 14, MINT)
    card(d, 246, 13, 84, 26, PANEL3, BORDER, 9)
    center_text(d, (246, 13, 84, 26), "松果币 88", 12, AMBER)
    card(d, 338, 13, 66, 26, (16, 52, 46), (30, 100, 82), 9)
    center_text(d, (338, 13, 66, 26), "● 在线", 12, MINT)
    for key, label, col in (("bridge", "设备桥", SKY), ("exit", "退出", RED)):
        r = LAYOUT[key]
        card(d, *r, PANEL2, col, 10, 2)
        center_text(d, r, label, 16, col)
    # 右上角注释：标题仅出现在设计稿（真机版已被宠物徽章替位）
    _ = title


def tabbar(d, active):
    for label, r in TABS:
        on = label == active
        fill = (16, 62, 54) if on else (14, 24, 40)
        out = MINT if on else BORDER
        card(d, *r, fill, out, 12, 2 if on else 1)
        if on:
            x, y, w, h = r
            d.rounded_rectangle([x + w // 2 - 14, y + 4, x + w // 2 + 14, y + 8], radius=2, fill=MINT)
        text(d, r[0] + r[2] // 2, r[1] + r[3] // 2 + 4, label, 16, MINT if on else MUTED, anchor="mm")


def stat_bar(d):
    x, y, w, h = LAYOUT["stats"]
    card(d, x, y, w, h, PANEL, BORDER, 9)
    labels = [("饱食", 78, MINT), ("心情", 88, AMBER), ("精力", 64, SKY), ("亲密", 71, PINK)]
    for i, (lb, val, col) in enumerate(labels):
        sx = x + 14 + i * 150
        text(d, sx, y + 8, lb, 12, MUTED)
        d.rounded_rectangle([sx + 30, y + 12, sx + 112, y + 19], radius=3, fill=(9, 16, 28))
        d.rounded_rectangle([sx + 30, y + 12, sx + 30 + int(82 * val / 100), y + 19], radius=3, fill=col)
        text(d, sx + 118, y + 8, str(val), 12, col)


def screen_base():
    im = Image.new("RGB", (W, H), BG)
    d = ImageDraw.Draw(im)
    # 背景网格微光
    d.rectangle([0, 0, W, 4], fill=(19, 31, 48))
    return im, d


def screen_home():
    im, d = screen_base()
    header(d)
    card(d, *LAYOUT["stage"], PANEL, BORDER, 14)
    sx, sy, sw, sh = LAYOUT["sprite"]
    card(d, sx, sy, sw, sh, (20, 36, 56), (60, 96, 130), 12)
    text(d, sx + sw // 2, sy + sh // 2 - 12, "场景精灵 356×204", 18, (150, 190, 220), anchor="mm")
    text(d, sx + sw // 2, sy + sh // 2 + 16, "（抚摸热区 · 点击贴贴）", 14, DIM, anchor="mm")
    card(d, *LAYOUT["inbox"], (16, 52, 46), (30, 100, 82), 9)
    center_text(d, LAYOUT["inbox"], "来信 2", 12, MINT)
    text(d, 24, 102, "心情：开心", 12, AMBER)
    text(d, 24, 124, "形态 ●●○○", 12, MUTED)
    text(d, 24, 186, "点我贴贴", 12, DIM)
    text(d, 508, 70, "擅长", 12, DIM)
    text(d, 508, 90, "社交 Lv.2", 14, MINT)
    text(d, 508, 124, "距进化", 12, DIM)
    text(d, 508, 144, "Lv.10", 14, AMBER)
    stat_bar(d)
    for key, label, col in (("feed", "喂食", AMBER), ("play", "玩耍", MINT), ("train", "训练", SKY), ("sleep", "睡觉", (167, 139, 250))):
        card(d, *LAYOUT[key], PANEL2, BORDER, 12)
        center_text(d, LAYOUT[key], label, 18, col)
    card(d, *LAYOUT["mic"], (12, 34, 34), MINT, 14, 2)
    center_text(d, LAYOUT["mic"], "按住说话", 18, MINT, sub="麦克风 286×54", sub_color=(120, 190, 180))
    for key, label, col in (("photo", "拍照", SKY), ("vision", "识图", (167, 139, 250)), ("social", "串门", PINK)):
        card(d, *LAYOUT[key], PANEL2, BORDER, 12)
        center_text(d, LAYOUT[key], label, 16, col)
    tabbar(d, "陪伴")
    return im


def screen_chat():
    im, d = screen_base()
    header(d)
    px, py, pw, ph = LAYOUT["chat_panel"]
    card(d, px, py, pw, ph, PANEL, BORDER, 14)
    # 气泡示例
    bubbles = [
        ("user", "看看系统状态和温度", 44, 250, 62),
        ("pet", "已经用 board_sys 查好啦：\nCPU 46°C，可用内存 152MB，\n已运行 3 小时。", 70, 404, 92),
        ("user", "帮我每天 8 点提醒喝水", 36, 278, 48),
        ("pet", "定好啦！每天 08:00 提醒你喝水，\n下次触发：明天 08:00。", 68, 360, 74),
    ]
    y = py + 12
    for role, msg, pxo, bw, bh in bubbles:
        if role == "user":
            bx = px + pw - 10 - bw
            card(d, bx, y, bw, bh, (18, 54, 50), (34, 110, 96), 12)
        else:
            bx = px + 10
            card(d, bx, y, bw, bh, PANEL2, BORDER, 12)
        text(d, bx + 10, y + 8, ("我" if role == "user" else "果仔") + "  · 12:08", 12, MINT if role == "user" else AMBER)
        text(d, bx + 10, y + 26, msg, 14, TEXT)
        y += bh + 8
    for key, ch, label in (("chat_page_up", "▲", "更早"), ("chat_page_down", "▼", "更新"), ("chat_speak", "♪", "朗读"), ("chat_clear", "×", "清空")):
        card(d, *LAYOUT[key], PANEL2, BORDER, 10)
        center_text(d, LAYOUT[key], ch, 16, MINT if key != "chat_clear" else RED, sub=label, sub_color=MUTED, sub_size=12)
    for key, label in (("chip_status", "看状态"), ("chip_photo", "拍一张"), ("chip_social", "去串门"), ("chip_vision", "云端识图")):
        card(d, *LAYOUT[key], PANEL2, BORDER, 12)
        center_text(d, LAYOUT[key], label, 16, SKY)
    card(d, *LAYOUT["chat_mic"], (12, 34, 34), MINT, 14, 2)
    center_text(d, LAYOUT["chat_mic"], "按住说话", 18, MINT)
    card(d, *LAYOUT["chat_speak_bottom"], PANEL2, BORDER, 12)
    center_text(d, LAYOUT["chat_speak_bottom"], "朗读", 16, AMBER)
    card(d, *LAYOUT["chat_latest"], PANEL2, BORDER, 12)
    center_text(d, LAYOUT["chat_latest"], "最新", 16, MUTED)
    tabbar(d, "对话")
    return im


def screen_live():
    im, d = screen_base()
    header(d)
    vx, vy, vw, vh = LAYOUT["viewfinder"]
    card(d, vx, vy, vw, vh, (12, 20, 32), (60, 96, 130), 12)
    # 取景示意：远山 / 太阳 / 松果
    d.ellipse([vx + 330, vy + 40, vx + 410, vy + 120], fill=(255, 214, 92))
    d.polygon([(vx + 20, vy + vh - 20), (vx + 160, vy + 150), (vx + 280, vy + vh - 20)], fill=(24, 60, 72))
    d.polygon([(vx + 180, vy + vh - 20), (vx + 330, vy + 120), (vx + 470, vy + vh - 20)], fill=(30, 78, 86))
    card(d, vx + 8, vy + 8, 92, 28, (60, 18, 22), (200, 60, 70), 9)
    center_text(d, (vx + 8, vy + 8, 92, 28), "● LIVE", 14, RED)
    text(d, vx + vw - 10, vy + 16, "480×320 · 15fps", 12, (190, 210, 230), anchor="ra")
    card(d, vx + 8, vy + vh - 40, vw - 16, 32, (8, 14, 24), BORDER, 9)
    center_text(d, (vx + 8, vy + vh - 40, vw - 16, 32), "说「你看到了什么」可直接问宠物 · 实时取景不录像", 14, MUTED)
    for key, label, col in (("live_snap", "拍一张", SKY), ("live_ask", "问问宠物", MINT), ("live_close", "关闭", RED)):
        card(d, *LAYOUT[key], PANEL2, BORDER, 12)
        center_text(d, LAYOUT[key], label, 18, col)
    tabbar(d, "画面")
    return im


def screen_tools():
    im, d = screen_base()
    header(d)
    text(d, 18, 54, "我的工具 (2/16)", 16, TEXT)
    cards = [
        ("查温度", "读取 CPU 温度 · cat /sys/class/thermal/thermal_zone0/temp", "运行 12 次"),
        ("看内存", "显示可用内存 · free -m", "运行 4 次"),
    ]
    for i, (name, desc, meta) in enumerate(cards):
        cy = 80 + i * 72
        card(d, 14, cy, 552, 66, PANEL, BORDER, 12)
        text(d, 26, cy + 8, name, 18, TEXT)
        text(d, 26, cy + 34, desc[:34], 12, MUTED)
        card(d, 418, cy + 11, 82, 44, (14, 48, 44), MINT, 10, 2)
        center_text(d, (418, cy + 11, 82, 44), "运行", 16, MINT)
        card(d, 506, cy + 11, 48, 44, (48, 20, 26), RED, 10, 1)
        center_text(d, (506, cy + 11, 48, 44), "删", 16, RED)
    for key, ch, label in (("tools_page_up", "▲", "上页"), ("tools_page_down", "▼", "下页")):
        card(d, *LAYOUT[key], PANEL2, BORDER, 10)
        center_text(d, LAYOUT[key], ch, 14, MUTED, sub=label, sub_color=DIM, sub_size=12)
    text(d, 18, 228, "＋ 语音/对话添加：添加工具 查温度 = cat /sys/class/thermal/thermal_zone0/temp", 12, DIM)
    text(d, 18, 264, "内建能力 16 项（对话中直接说就能调用）", 14, TEXT)
    names = ["终端命令", "文件读写", "进程管理", "系统信息", "摄像头/识图", "语音朗读", "补光/GPIO", "切换应用"]
    for i, n in enumerate(names):
        r = (14 + (i % 4) * 152, 288 + (i // 4) * 42, 146, 34)
        card(d, *r, PANEL, BORDER, 9)
        center_text(d, r, n, 14, MUTED)
    card(d, 14, 376, 612, 46, (16, 46, 42), (30, 100, 82), 10)
    text(d, 26, 384, "工具 = 常用 shell 命令的快捷方式：", 14, MINT)
    text(d, 26, 402, "也可在对话里说「把查温度做成一个工具」，宠物会用 pet_tool 自动登记。", 12, MUTED)
    tabbar(d, "工具")
    return im


def screen_schedule():
    im, d = screen_base()
    header(d)
    text(d, 18, 54, "定时任务 (3/20)", 16, TEXT)
    rows = [
        ("该喝水啦", "每天 08:00 · 下次 明天 08:00", True),
        ("起来活动一下", "每 30 分钟 · 下次 14:22", True),
        ("收衣服", "10 分钟后一次 · 剩余 06:12", True),
    ]
    for i, (title, sub, on) in enumerate(rows):
        cy = 80 + i * 72
        card(d, 14, cy, 552, 66, PANEL, BORDER, 12)
        text(d, 26, cy + 8, title, 18, TEXT)
        text(d, 26, cy + 34, sub, 14, MUTED)
        card(d, 398, cy + 11, 86, 44, (16, 52, 46) if on else PANEL2, MINT if on else DIM, 10, 1)
        center_text(d, (398, cy + 11, 86, 44), "开" if on else "关", 16, MINT if on else DIM)
        card(d, 492, cy + 11, 50, 44, (48, 20, 26), RED, 10, 1)
        center_text(d, (492, cy + 11, 50, 44), "删", 16, RED)
    for key, ch, label in (("sched_page_up", "▲", "上页"), ("sched_page_down", "▼", "下页")):
        card(d, *LAYOUT[key], PANEL2, BORDER, 10)
        center_text(d, LAYOUT[key], ch, 14, MUTED, sub=label, sub_color=DIM, sub_size=12)
    text(d, 18, 300, "快速添加（点一下就能创建）", 14, TEXT)
    for key, label in (("sched_chip1", "1分钟后 · 喝水"), ("sched_chip2", "每30分钟 · 活动"), ("sched_chip3", "每天08:00 · 早安")):
        card(d, *LAYOUT[key], PANEL2, BORDER, 12)
        center_text(d, LAYOUT[key], label, 16, SKY)
    text(d, 18, 382, "语音说：「每天8点提醒我喝水」「10分钟后提醒我收衣服」", 12, DIM)
    text(d, 18, 402, "到点后：气泡提醒 + 自动写入对话记录（可朗读）", 12, DIM)
    tabbar(d, "定时")
    return im


def screen_spec():
    im, d = screen_base()
    text(d, 22, 16, "小屏触控规格与改动对照（640×480）", 20, TEXT)
    card(d, 14, 54, 612, 116, PANEL, BORDER, 12)
    text(d, 26, 62, "触控目标高度（px，≥46px ≈ 7.4mm）", 14, MUTED)
    bars = [("旧版最小按钮", 30, RED), ("旧版常规按钮", 42, AMBER), ("新版 Tab", 46, SKY), ("新版次操作", 50, MINT), ("新版主操作", 54, GREEN)]
    for i, (lb, v, col) in enumerate(bars):
        bx = 26 + i * 122
        bh = int(v * 1.4)
        d.rounded_rectangle([bx, 150 - bh, bx + 86, 150], radius=4, fill=col)
        text(d, bx + 43, 150 - bh - 4, str(v), 12, col, anchor="mb")
        text(d, bx + 43, 158, lb, 12, MUTED, anchor="ma")
    card(d, 14, 184, 612, 192, PANEL, BORDER, 12)
    text(d, 26, 192, "首屏元素对比", 14, MUTED)
    rows = [
        ("可交互/信息元素", "20+ 个", "首屏 12 个（4 照顾 + 麦克风 + 3 按钮 + 5 Tab）"),
        ("一级入口", "8 个小按钮平铺", "5 个底部 Tab 单层导航"),
        ("对话", "70px 卡片 · 2 行", "552×264 气泡流 · 16 条历史 · 翻页/朗读/清空"),
        ("实时画面", "无（只能定格一张）", "480×320 取景 + 抓帧 + 对画面提问"),
        ("工具/定时", "无入口", "独立 Tab：卡片运行/删除/开关 + 快速添加"),
    ]
    yy = 220
    for a, b, c in rows:
        text(d, 26, yy, a, 14, TEXT)
        text(d, 146, yy, b, 14, AMBER)
        text(d, 286, yy, c, 14, MINT)
        yy += 29
    card(d, 14, 388, 612, 76, (16, 46, 42), (30, 100, 82), 12)
    text(d, 26, 396, "DeviceBridge 同步优化", 14, MINT)
    text(d, 26, 418, "AI 互聊 → 212×62 主按钮；次要操作合并为 2×2 大按钮（104×56）；", 12, MUTED)
    text(d, 26, 438, "补光灯合并为单切换键（212×46）；预览区 370×256，结果卡只留重点。", 12, MUTED)
    return im


def arrow(d, p1, p2, color=MINT, width=3):
    d.line([p1, p2], fill=color, width=width)
    import math
    ang = math.atan2(p2[1] - p1[1], p2[0] - p1[0])
    L = 11
    a1 = (p2[0] - L * math.cos(ang - 0.42), p2[1] - L * math.sin(ang - 0.42))
    a2 = (p2[0] - L * math.cos(ang + 0.42), p2[1] - L * math.sin(ang + 0.42))
    d.polygon([p2, a1, a2], fill=color)


def flow_diagram():
    im = Image.new("RGB", (1240, 900), BG)
    d = ImageDraw.Draw(im)
    text(d, 36, 22, "松果灵宠 2.0 · 任务流程与交互闭环（640×480 小屏）", 24, TEXT)
    text(d, 36, 58, "输入 → 前台意图路由 → 后台 Agent 执行 → 反馈（气泡 / 对话流 / 模态确认 / 语音）", 16, MUTED)

    def lane(title, x, title_col):
        card(d, x, 104, 360, 760, (14, 23, 38), BORDER, 16)
        text(d, x + 18, 116, title, 18, title_col)

    def node(x, y, w, h, title, sub="", fill=PANEL, outline=BORDER, tcol=TEXT, scol=MUTED):
        card(d, x, y, w, h, fill, outline, 12)
        text(d, x + 14, y + 10, title, 16, tcol)
        if sub:
            for i, line in enumerate(sub.split("\n")):
                text(d, x + 14, y + 36 + i * 20, line, 13, scol)

    lane("① 输入", 28, SKY)
    node(48, 160, 320, 68, "按住说话（ASR 离线转写）", "→ 前台 parse_pet_command", tcol=MINT)
    node(48, 244, 320, 68, "对话快捷指令 chips", "看状态 / 拍一张 / 去串门 / 云端识图", tcol=SKY)
    node(48, 328, 320, 68, "底部 5 Tab + 大按钮", "陪伴 · 对话 · 画面 · 工具 · 定时", tcol=AMBER)
    node(48, 412, 320, 68, "定时任务到期（后台 5s tick）", "state.due_schedules() → reminder 事件", tcol=PINK)
    node(48, 496, 320, 68, "屏幕 HITL 确认（模态）", "高危命令 / 上传照片隐私确认", tcol=RED)

    lane("② 路由与执行", 420, MINT)
    node(440, 160, 320, 84, "本地反射（零延迟，离线可用）", "工具/定时/照顾/拍照/串门/切应用\n命令前置于 shell 正则匹配", tcol=MINT)
    node(440, 264, 320, 96, "PetEngine._run_brain（LLM）", "有 Key → Function Calling 多步\n无 Key / 超时 → 自动回落本地反射", tcol=SKY)
    node(440, 380, 320, 84, "新增工具：pet_schedule / pet_tool", "add / list / remove / toggle / run\n远程与对端不可见（owner only）", tcol=AMBER)
    node(440, 484, 320, 84, "已有工具：board_shell / camera / vision\npet_social / bridge_call / pet_care…", "", tcol=MUTED, scol=DIM)
    node(440, 588, 320, 72, "安全闸门（HITL）", "classify_shell / 隐私确认 → needs_confirmation", tcol=RED)

    lane("③ 能力与反馈", 812, AMBER)
    node(832, 160, 320, 68, "对话页（552×264 气泡流）", "history 16 条 · ▲▼ 翻页 · 朗读 · 清空", tcol=SKY)
    node(832, 240, 320, 68, "实时画面（480×320 取景）", "camera → 抓帧 jpg → vision_frame", tcol=MINT)
    node(832, 320, 320, 68, "工具页", "自定义工具卡片：运行 / 删除（省 16 个）", tcol=AMBER)
    node(832, 400, 320, 68, "定时页", "once / daily / interval · 开关 / 删除 / 预设", tcol=PINK)
    node(832, 480, 320, 68, "设备桥联动", "switch_app 释放麦克风/屏幕后接力", tcol=SKY)
    node(832, 560, 320, 68, "反馈通道", "reply / reminder / photo_ready 事件 + 气泡", tcol=GREEN)
    node(832, 652, 320, 80, "隐私确认弹窗（不变）", "显示绑定原图 → 确认后仅上传这一张\n(88,164) 缩略图 · 不确认不上传", tcol=RED)

    # 连线
    arrow(d, (370, 194), (438, 196))
    arrow(d, (370, 362), (438, 318), SKY)
    arrow(d, (370, 446), (438, 420), PINK)
    arrow(d, (600, 244), (600, 262), MINT)
    arrow(d, (760, 196), (830, 194), MINT)
    arrow(d, (760, 310), (830, 274), SKY)
    arrow(d, (760, 422), (830, 354), AMBER)
    arrow(d, (760, 520), (830, 434), PINK)
    arrow(d, (620, 588), (620, 560), RED)
    arrow(d, (760, 620), (830, 590), GREEN)
    arrow(d, (370, 530), (438, 600), RED)
    text(d, 36, 878, "图例：■ 青绿=新能力主路径  ■ 蓝=对话/设备桥  ■ 琥珀=工具/定时  ■ 红=安全确认闸门", 13, DIM)
    return im


def paste_sheet(images, cols=2):
    w, h = 650, 510
    rows = (len(images) + cols - 1) // cols
    sheet = Image.new("RGB", (cols * w + 10, rows * h + 10), (6, 12, 20))
    sd = ImageDraw.Draw(sheet)
    for i, (name, im) in enumerate(images):
        r, c = divmod(i, cols)
        x, y = 10 + c * w, 10 + r * h
        sheet.paste(im, (x, y))
        sd.text((x + 8, y + 486), name, fill=(170, 190, 210), font=font_for_name("pet12"))
    return sheet


def main():
    out = Path(sys.argv[1]) if len(sys.argv) > 1 else (HERE / "previews" / "design")
    out.mkdir(parents=True, exist_ok=True)
    shots = [screen_home(), screen_chat(), screen_live(), screen_tools(), screen_schedule(), screen_spec()]
    names = ["01_home.jpg", "02_chat.jpg", "03_live.jpg", "04_tools.jpg", "05_schedule.jpg", "06_spec.jpg"]
    for n, im in zip(names, shots):
        im.save(out / n, quality=92)
        print("saved", out / n)
    sheet = paste_sheet(list(zip(["陪伴（Home）", "对话（Chat）", "实时画面（Live）", "工具（Tools）", "定时（Schedule）", "触控规格"], shots)))
    sheet.save(out / "design_screens.jpg", quality=92)
    flow = flow_diagram()
    flow.save(out / "design_flow.jpg", quality=92)
    print("saved", out / "design_screens.jpg")
    print("saved", out / "design_flow.jpg")


if __name__ == "__main__":
    main()