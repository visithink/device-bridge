#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""松果灵宠（PineaPet）3.0 —— 住在松果派 PineaCAM2 / MaixCam2 里的桌面宠物 Agent（已合并设备桥）。

运行模型：
- 本文件是前台界面（首页唯一应用 pineapet）：底部 6 Tab —— 陪伴 / 对话 / 画面 / 工具 / 定时 / 设备。
  · 陪伴：精灵舞台、成长状态、照顾按钮、按住说话（SenseVoice 离线识别）、本地预览与云端识图确认；
  · 对话 / 工具 / 定时：气泡流对话、root 工具、定时任务；AI ISP 在退出时还原；
  · 设备（原 DeviceBridge 前台应用已并入）：对端状态、测试连通、系统信息、对端拍照、补光灯、AI 互聊、问对端 AI。
- 宠物的大脑、成长数值、root 工具与跨板社交运行在常驻后台 device_bridge Agent（127.0.0.1:17800）；
  跨板工具经本机 Agent 的 /harness/<alias> 通道调用对端板。因此主人点「退出」回到桌面后，宠物仍会成长、
  收好友消息；再打开就继续互动。
- 安全边界：本界面只连 127.0.0.1；摄像头独占标记 busy 只清理自己 PID；AI ISP 在退出时还原；
  切换应用先走完整 finally 释放资源，再由启动器 switch_app 启动目标应用。
"""
from __future__ import annotations

import base64
import contextlib
import json
import math
import os
import queue
import re
import signal
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

# MaixPy 模块延迟绑定（电脑端单测与预览渲染器可直接 import 本模块而不需要 maix）
M_APP = None
M_AUDIO = None
M_CAMERA = None
M_DISP = None
M_IMG = None
M_TOUCH = None

SCREEN_W, SCREEN_H = 640, 480
AGENT_URL = "http://127.0.0.1:17800"
AGENT_DIR = Path("/root/devicebridge")
AGENT_CONFIG = AGENT_DIR / "agent.json"
AGENT_LOG = AGENT_DIR / "logs" / "agent.out"
AGENT_PID = AGENT_DIR / "agent.pid"
BUSY_PATH = Path("/maixapp/modelbest/run/busy")
MODEL_MUD = "/root/models/sensevoice-maixcam2/model.mud"
FONT_PATH = "/maixapp/share/font/SourceHanSansCN-Regular.otf"
SAMPLE_RATE = 16000
MIN_RECORD_SECONDS = 0.35
MAX_RECORD_SECONDS = 15.0

FONT_SIZES = (("pet24", 24), ("pet20", 20), ("pet18", 18), ("pet16", 16), ("pet14", 14), ("pet12", 12))

PALETTE_RGB = {
    # 与 device_bridge 一致的深海军蓝 + 青绿/琥珀现代配色体系
    "bg": (10, 17, 30),
    "panel": (19, 31, 48),
    "panel2": (25, 41, 62),          # surface_hi
    "panel_hi": (33, 53, 80),
    "panel_dark": (13, 23, 38),
    "mic_dark": (8, 18, 30),
    "border": (43, 67, 92),
    "border_soft": (34, 53, 76),
    "shadow": (5, 10, 19),
    "deep": (8, 14, 24),
    "text": (241, 247, 255),
    "muted": (154, 174, 196),
    "dim": (108, 130, 154),
    "green": (52, 211, 153),
    "mint": (45, 212, 191),          # device_bridge accent
    "accent2": (56, 189, 248),       # device_bridge accent2
    "sky": (56, 189, 248),
    "amber": (251, 191, 36),
    "orange": (251, 146, 60),
    "orange_dark": (180, 96, 34),
    "orange_light": (246, 172, 96),
    "cream": (255, 244, 214),
    "pink": (244, 114, 182),
    "red": (248, 113, 113),
    "purple": (167, 139, 250),
    "brown": (146, 86, 44),
    "dark_eye": (30, 24, 34),
    "gold": (255, 214, 92),
    "white": (255, 255, 255),
}

# 3.5 小屏布局（四层结构）：36px 顶栏 → 舞台（含舞台内悬浮照顾 Dock）→ 30px 状态条 → 28px 滑动指示条
# 底部不再放 6 个 Tab 按钮：所有页面按 PAGE_ORDER 左右滑动切换（指示条圆点 + ‹ › 箭头辅助）；
# 照顾键收进舞台底部悬浮 Dock（4 个圆形图标 56px + 按住说话长条）；「更多 / 档案」缩成舞台右上小胶囊。
# 所有热区集中定义，单测按视图校验无重叠；容器底板（stage/dock/chat_panel/viewfinder）不参与互斥。
RECTS = {
    # 陪伴（Home）：舞台 + 悬浮 Dock
    "stage": (14, 46, 612, 340),
    "inbox_btn": (24, 56, 116, 28),
    "close_preview": (392, 56, 40, 34),
    "more_btn": (466, 56, 68, 28),
    "dossier_btn": (546, 56, 68, 28),
    "dock": (40, 310, 560, 64),
    "feed": (54, 314, 56, 56),
    "play": (120, 314, 56, 56),
    "train": (186, 314, 56, 56),
    "sleep": (252, 314, 56, 56),
    "mic": (322, 314, 264, 56),
    "stats_card": (14, 390, 612, 30),
    # 对话（Chat）
    "chat_panel": (14, 52, 552, 258),
    "chat_page_up": (576, 56, 46, 46),
    "chat_page_down": (576, 112, 46, 46),
    "chat_speak": (576, 168, 46, 46),
    "chat_clear": (576, 224, 46, 46),
    "chip_status": (14, 318, 146, 42),
    "chip_photo": (166, 318, 146, 42),
    "chip_social": (318, 318, 146, 42),
    "chip_vision": (470, 318, 156, 42),
    "chat_mic": (14, 366, 420, 48),
    "chat_speak_bottom": (442, 366, 86, 48),
    "chat_latest": (536, 366, 88, 48),
    # 画面（Live）：取景框与 480×320 帧 1:1，按钮贴齐 y=420 留出底部滑动条
    "viewfinder": (80, 48, 480, 320),
    "live_snap": (80, 370, 140, 50),
    "live_ask": (236, 370, 180, 50),
    "live_close": (432, 370, 128, 50),
    # 工具（Tools）：3.8 精简版——大卡片整卡点击运行，删除收进「管理工具」抽屉，避免相邻误触
    "tools_manage": (500, 50, 126, 44),
    "tools_page_up": (14, 310, 198, 48),
    "tools_page_down": (428, 310, 198, 48),
    "tool_add_preset": (14, 364, 298, 52),
    "tools_add_ext": (328, 364, 298, 52),
    # 定时（Schedule）
    "sched_page_up": (576, 82, 46, 46),
    "sched_page_down": (576, 138, 46, 46),
    "sched_chip1": (14, 322, 196, 50),
    "sched_chip2": (214, 322, 196, 50),
    "sched_chip3": (414, 322, 212, 50),
    # 设备（Device Bridge，3.0 并入）：2×3 桥接动作 + 底部刷新
    "b_ping": (14, 104, 296, 54),
    "b_info": (330, 104, 296, 54),
    "b_capture": (14, 164, 296, 54),
    "b_led": (330, 164, 296, 54),
    "b_ai_auto": (14, 224, 296, 54),
    "b_ai_chat": (330, 224, 296, 54),
    "b_refresh": (14, 288, 612, 48),
}

# 3.5 滑动分页：6 个页面按固定顺序左右滑动切换（TABS 保留为页面顺序与中文名唯一来源）
TABS = (("home", "陪伴"), ("chat", "对话"), ("live", "画面"), ("tools", "工具"), ("sched", "定时"), ("bridge", "设备"))
PAGE_ORDER = tuple(k for k, _ in TABS)
PAGE_LABELS = dict(TABS)
# 底部滑动指示条（视觉 14,424,612,28）；左右箭头热区加高到 38 并贴近底缘，方便点按
SWIPE_STRIP_RECT = (14, 424, 612, 28)
SWIPE_PREV_RECT = (14, 420, 90, 38)
SWIPE_NEXT_RECT = (536, 420, 90, 38)
# 滑动手势参数：横向位移 ≥56px 且明显大于纵向位移才算翻页；超过 1.2s 视为长按
SWIPE_MIN_DX = 56
SWIPE_SLOPE = 1.5
SWIPE_MAX_SEC = 1.2

# 每个视图下真正可点的热区（容器底板 stage/dock/chat_panel/viewfinder 不参与互斥校验）
VIEW_RECTS = {
    "home": ("inbox_btn", "close_preview", "more_btn", "dossier_btn", "stats_card", "feed", "play", "train", "sleep", "mic"),
    "chat": ("chat_page_up", "chat_page_down", "chat_speak", "chat_clear", "chip_status", "chip_photo", "chip_social", "chip_vision", "chat_mic", "chat_speak_bottom", "chat_latest"),
    "live": ("live_snap", "live_ask", "live_close"),
    "tools": ("tools_manage", "tools_page_up", "tools_page_down", "tool_add_preset", "tools_add_ext"),
    "sched": ("sched_page_up", "sched_page_down", "sched_chip1", "sched_chip2", "sched_chip3"),
    "bridge": ("b_ping", "b_info", "b_capture", "b_led", "b_ai_auto", "b_ai_chat", "b_refresh"),
}

# 3.1 底部操作抽屉（弹窗）：点击 喂食/玩耍/训练/睡觉/更多/档案 后在屏幕底部弹出；独立于 RECTS 主热区表
SHEET_X, SHEET_W, SHEET_BOTTOM = 10, 620, 474
SHEET_HEADER_H, SHEET_PAD_BOTTOM = 72, 14
SHEET_ROW_H, SHEET_ROW_GAP = 56, 8
SHEET_TILE_H, SHEET_TILE_GAP = 58, 8
SHEET_KINDS = ("feed", "play", "train", "sleep", "more", "social", "delegate", "inbox", "dossier", "ai", "remote",
               "extcap", "tooladd", "toolmgr", "diary", "achv", "report", "aiscene")
SHEET_ACCENTS = {
    "feed": "amber", "play": "green", "train": "purple", "sleep": "sky",
    "more": "mint", "social": "orange", "delegate": "sky", "inbox": "amber", "dossier": "mint", "ai": "mint", "remote": "sky",
    "extcap": "mint", "tooladd": "mint", "toolmgr": "amber", "aiscene": "purple",
}
# 3.7 云端 AI 场景导演抽屉预设（标题, 给云端导演的画面描述）
AI_SCENE_PRESETS = {
    "aiscene_preset_snow": ("雪夜小木屋", "大雪后的松林里有一间亮着暖灯的小木屋，我裹着围巾在雪地里打滚"),
    "aiscene_preset_spring": ("樱花树下野餐", "春天樱花树下铺着野餐垫，花瓣飘落，我抱着松果开心地野餐"),
    "aiscene_preset_night": ("夏夜萤火虫", "清凉的夏夜小溪边，萤火虫一闪一闪，我追着光点跑"),
}


def sheet_panel_rect(content_h):
    """由内容高度推出底部抽屉面板矩形：底边贴齐 SHEET_BOTTOM，向上撑开。"""
    h = int(content_h)
    return (SHEET_X, SHEET_BOTTOM - h, SHEET_W, h)


def sheet_row_rects(panel_y, count):
    """抽屉里的列表行：等宽 588×56、间距 8，单列从上往下排。"""
    out = []
    for i in range(max(0, int(count))):
        out.append((SHEET_X + 16, int(panel_y) + SHEET_HEADER_H + i * (SHEET_ROW_H + SHEET_ROW_GAP), SHEET_W - 32, SHEET_ROW_H))
    return out


def sheet_tile_rects(panel_y, count, cols=2):
    """抽屉里的瓦片：默认双列 286×58；cols=3 三列 190×58；cols=4 四列 141×58（条目多的抽屉用，省高度）。"""
    out = []
    cols = int(cols) if int(cols) in (3, 4) else 2
    gap = 8 if cols >= 3 else 16
    w = (SHEET_W - 32 - (cols - 1) * gap) // cols
    for i in range(max(0, int(count))):
        col, row = i % cols, i // cols
        out.append((SHEET_X + 16 + col * (w + gap), int(panel_y) + SHEET_HEADER_H + row * (SHEET_TILE_H + SHEET_TILE_GAP), w, SHEET_TILE_H))
    return out

TOOLS_PAGE_SIZE = 2
# 3.8 工具页精简布局常量：整卡可点运行，热区与绘制共用同一组坐标，避免两处写死错位
TOOL_CARD_X, TOOL_CARD_Y, TOOL_CARD_W, TOOL_CARD_H, TOOL_CARD_STEP = 14, 102, 612, 96, 104
TOOLS_RESULT_RECT = (14, 102, 612, 200)
TOOL_PRESETS = (
    ("查温度", "读取 CPU 温度", "cat /sys/class/thermal/thermal_zone0/temp"),
    ("磁盘占用", "查看各分区剩余空间", "df -h"),
    ("进程排行", "按 CPU 排序看前 6 个进程", "ps -eo pid,pcpu,pmem,comm --sort=-pcpu | head -6"),
)
SCHED_PAGE_SIZE = 3
MAX_SCHEDULES = 20
MAX_CUSTOM_TOOLS = 16
CAPTURE_DIR = "/root/devicebridge/pet/captures"
BRIDGE_PREVIEW_PATH = "/tmp/pineapet_peer_preview.jpg"
APP_VERSION = "3.7.1"
TOOL_FALLBACK_CHIPS = ("终端命令", "文件读写", "进程管理", "系统信息", "本机拍照", "云端识图", "语音朗读", "补光灯")

PET_HIT_RECT = (142, 76, 356, 204)
MODAL_APPROVE = (102, 332, 200, 52)
MODAL_REJECT = (338, 332, 200, 52)
# 实时 AI 通话浮层按钮（整屏模态）
CALL_RECT_HANG = (236, 380, 168, 58)
CALL_RECT_MUTE = (56, 380, 152, 58)


def describe_schedule_local(s: dict, now: float | None = None, with_last: bool = True) -> str:
    """与后台 describe_schedule 对齐的卡片副标题（紧凑版，适合 12px 单行）。
    with_last=False 只返回计划/下次时间：任务页把「上次结果」单独画成第三行（小字可读）。"""
    now = time.time() if now is None else float(now)
    kind = str(s.get("kind") or "daily")
    nxt = float(s.get("next_ts") or 0)
    nxt_txt = time.strftime("%H:%M", time.localtime(nxt)) if nxt > 0 else "--:--"
    if kind == "daily":
        base = f"每天 {s.get('time') or '08:00'} · 下次 {nxt_txt}"
    elif kind == "interval":
        base = f"每 {int(s.get('every_min') or 1)} 分钟 · 下次 {nxt_txt}"
    else:
        left = max(0, int(nxt - now)) if nxt > 0 else 0
        if left < 3600:
            base = f"{left // 60:02d}:{left % 60:02d} 后一次 · {nxt_txt}"
        else:
            base = f"约 {left // 60} 分钟后一次 · {nxt_txt}"
    if not bool(s.get("enabled", True)):
        return "已暂停 · " + base
    if not with_last:
        return base
    last_ts = float(s.get("last_ts") or 0)
    last_ok = s.get("last_ok")
    if last_ts > 0:
        tag = "成功" if last_ok is True else ("失败" if last_ok is False else "已响")
        base += f" · 上次 {time.strftime('%H:%M', time.localtime(last_ts))}{tag}"
    return base


# ---------------------------------------------------------------------------
# 纯逻辑：命令解析 / 命中判断 / 文本换行 / 触控状态机
# ---------------------------------------------------------------------------
def hit_rect(x, y, rect):
    rx, ry, rw, rh = rect
    return rx <= x < rx + rw and ry <= y < ry + rh


def pet_hit_test(x, y):
    return hit_rect(x, y, PET_HIT_RECT)


def normalize_text(text):
    return " ".join(str(text or "").replace("，", ",").split()).strip(" ,。")


def parse_pet_command(raw_text):
    """把语音或文字解析成前台动作；未命中固定短语时交给宠物大脑 chat（拥有 root 工具）。"""
    t = normalize_text(raw_text)
    compact = t.replace(" ", "")
    if not compact:
        return {"kind": "chat", "text": ""}

    # 1. 退出与设备桥（3.0 起设备桥已并入本应用「设备」Tab，不再跳外部应用）
    if compact in ("退出", "退出宠物", "关闭宠物", "关闭", "返回首页", "返回桌面") or compact.startswith("退出宠物"):
        return {"kind": "exit"}
    if compact in ("设备桥", "打开设备桥", "回到设备桥", "切换设备桥", "去设备桥", "切到设备桥", "返回设备桥"):
        return {"kind": "switch_bridge", "target": "bridge"}

    # 2. 跨板社交 / 设备桥（跨板联动：对端工具、AI 与补光灯；放在社交与拍照之前避免误判）
    if re.search(r"(云端识图|发给云端|云端看看|拍照识别|拍给云端|云端识别|上传.*识别|发照片给.*看)", compact):
        return {"kind": "vision_start"}
    if re.search(r"(ai互聊|ai对对碰|双ai互聊|双ai|两个ai|让.{0,4}ai.{0,4}聊|和.{0,4}对端.{0,4}ai.{0,4}聊|跟.{0,4}对端.{0,4}ai.{0,4}聊)", compact, re.I):
        return {"kind": "bridge", "action": "ai_auto"}
    if ("对端" in compact or "对面" in compact or "对方" in compact or "另一块板" in compact) and re.search(r"(ai|助手)", compact, re.I) and re.search(r"(问|聊|告诉|说|请)", compact):
        m = re.search(r"(?:ai|助手)\s*(?:助手)?\s*[：:,，]?\s*(.*)$", t, re.I)
        msg = (m.group(1).strip(" ,：:") if m else "")
        return {"kind": "bridge", "action": "ai_chat", "text": msg}
    if re.search(r"(测试连通|连通测试|连通检测|链路测试|测试对端|ping对端)", compact, re.I) or compact in ("测试一下", "测一下连通"):
        return {"kind": "bridge", "action": "ping"}
    if re.search(r"(对端|对面|另一块板|对方).{0,4}(拍照|拍张|拍一张|抓拍|画面|照片)", compact) or re.search(r"给(对端|对面|另一块板|对方).{0,3}拍", compact):
        return {"kind": "bridge", "action": "capture"}
    if re.search(r"(对端|对面|另一块板|对方).{0,4}(补光|开灯|关灯|灯光|灯)", compact) or compact in ("补光灯", "开补光灯", "关补光灯", "补光灯切换", "切换补光灯"):
        return {"kind": "bridge", "action": "led_toggle"}
    if re.search(r"(对端|对面|另一块板|对方).{0,2}(系统信息|设备信息|系统状态|设备状态|状态|信息|配置)", compact) or compact in ("对端信息", "读取对端信息"):
        return {"kind": "bridge", "action": "info"}
    if compact in ("刷新设备桥", "刷新对端", "刷新链路", "刷新状态"):
        return {"kind": "bridge", "action": "refresh"}
    if re.search(r"(让对端|问问对端|请对端)", compact):
        task = re.sub(r"^(?:请)?(?:让|问问)对端(?:的宠物|小伙伴|小朋友)?[:：,]*", "", t).strip() or t
        return {"kind": "delegate", "task": task}
    if re.search(r"(传话|告诉他|告诉它|捎句话)", compact):
        msg = re.split(r"(?:传话|告诉他|告诉它|捎句话)[:：,]*", t, maxsplit=1)[-1].strip(" ,")
        return {"kind": "social", "social_kind": "message", "text": msg or "你的朋友给你问好！"}
    if re.search(r"(串门|拜访|找朋友|去找它|看看朋友)", compact):
        return {"kind": "social", "social_kind": "visit", "text": "我来串门啦！"}
    if re.search(r"(送礼|送松果|送礼物|送.{0,6}松果)", compact):
        nm = re.search(r"(\d+)\s*枚", t)
        nuts = int(nm.group(1)) if nm else 10
        return {"kind": "social", "social_kind": "gift", "nuts": max(1, min(30, nuts)), "text": "请你吃松果！"}
    if re.search(r"(夸一下对端|夸夸朋友|夸对端)", compact):
        return {"kind": "social", "social_kind": "praise", "text": "你真棒！"}
    if re.search(r"(跟对端.*玩|和朋友玩|一起.*对端)", compact):
        return {"kind": "social", "social_kind": "play", "text": "一起玩吧！"}

    # 3. 照顾动作
    if re.search(r"(蛋糕|蜂蜜蛋糕|加餐)", compact):
        return {"kind": "care", "op": "feed", "food": "cake"}
    if re.search(r"(喂食|喂你|喂点|吃饭|吃松子|你饿了|吃东西)", compact):
        return {"kind": "care", "op": "feed"}
    if re.search(r"(摸摸|摸头|拍拍你|乖不乖|贴贴)", compact):
        return {"kind": "care", "op": "pat"}
    if re.search(r"(玩耍|玩一下|做游戏|陪你玩)", compact):
        return {"kind": "care", "op": "play"}
    if re.search(r"(训练|学本领|锻炼本领|特训)", compact):
        return {"kind": "care", "op": "train"}
    if re.search(r"(起床|醒醒|快醒|早上好)", compact):
        return {"kind": "care", "op": "wake"}
    if re.search(r"(睡觉|晚安|去休息|哄睡)", compact):
        return {"kind": "care", "op": "sleep"}

    # 3.5 打开底部操作抽屉（档案 / 更多）
    if compact in ("打开档案", "灵宠档案", "看看档案", "宠物档案", "看看属性", "属性面板", "打开详情"):
        return {"kind": "open_sheet", "sheet": "dossier"}
    if compact in ("更多操作", "更多功能", "打开更多", "更多"):
        return {"kind": "open_sheet", "sheet": "more"}
    if compact == "扫码配对" or re.search(
        r"^(?:打开|配置|设置|扫码)?(?:ai设置|ai配置|ai配对|apikey|api key|配ai|配对ai|扫码配对)$", compact, re.I
    ):
        return {"kind": "open_sheet", "sheet": "ai"}
    if compact in ("远端配置", "远端设置", "远程配置", "配置远端", "连接远端", "配置远端服务器", "远端服务器") or re.search(
        r"^(?:打开|配置|设置)?(?:远端配置|远端设置|远程配置|远端服务器)$", compact
    ):
        return {"kind": "open_sheet", "sheet": "remote"}
    if compact in ("添加能力", "能力管理", "管理能力", "扫码加能力", "打开添加能力", "能力配置") or re.search(
        r"^(?:打开|配置|设置|扫码|管理)?(?:添加能力|能力管理|能力配置|扫码加能力)$", compact
    ):
        return {"kind": "open_sheet", "sheet": "extcap"}
    if re.search(r"(打电话|语音通话|实时通话|实时语音|发起通话|开个通话)", compact) or compact in ("通话", "打给你"):
        return {"kind": "call"}

    # 4. 拍照 / 朗读 / 改名
    if re.search(r"(拍照|拍一张|拍张照|拍张照片|咔嚓|看看周围|看看镜头)", compact):
        return {"kind": "photo"}
    if compact in ("朗读", "念出来", "读一遍", "朗读一下", "说给我听", "读一下刚才的"):
        return {"kind": "speak"}
    if re.search(r"(换个名字|换名字|改个名字|改名字)", compact):
        return {"kind": "cycle_name"}

    # 5. 交给宠物 Agent 大脑（自然语言任务：shell/文件/系统/灯/对端工具等）
    return {"kind": "chat", "text": t}


# ---------------------------------------------------------------------------
# 设备桥（3.0 并入）：对端工具别名 / 结果与错误格式化（纯逻辑，可在电脑上单测）
# ---------------------------------------------------------------------------
def peer_tool_alias(peer, tool):
    """与后台 dbridge 的 harness 别名规则一致：b + ping → b_ping，b_camera_capture。"""
    return f"{peer}_{tool}".replace(".", "_").replace("-", "_")


def humanize_uptime(seconds):
    if not isinstance(seconds, (int, float)) or isinstance(seconds, bool) or seconds < 0:
        return "未知"
    seconds = int(seconds)
    if seconds < 60:
        return f"{seconds}秒"
    minutes = seconds // 60
    if minutes < 60:
        return f"{minutes}分钟"
    hours = minutes // 60
    if hours < 24:
        return f"{hours}小时{minutes % 60}分"
    return f"{hours // 24}天{hours % 24}小时"


def parse_harness_error(raw):
    text = str(raw or "").strip()
    match = re.match(r"^ERROR\[([^\]]+)\]:\s*(.*)$", text, re.S)
    if not match:
        return "unknown", text[:120]
    return match.group(1).strip(), match.group(2).strip()


def format_peer_error(raw, mode="hub"):
    """把 ERROR[code]: msg 或普通异常格式化为 (标题, 正文)。"""
    if isinstance(raw, Exception) and not hasattr(raw, "raw"):
        return "无法执行", str(raw)[:90]
    raw_text = getattr(raw, "raw", None) if hasattr(raw, "raw") else str(raw or "")
    code, message = parse_harness_error(raw_text)
    direct = str(mode or "hub").lower() == "direct"
    if code == "unavailable":
        if direct:
            return "对端未连通", "请确认两块板在同一 Wi-Fi/热点、对端 Agent 在线，并已运行 direct-setup 同步地址。"
        return "对端当前离线", "电脑中继或对端设备未连通，请确认 Hub 已启动、对端板已完成部署。"
    if code == "timeout":
        return "对端响应超时", "请稍后重试；若对端刚启动，请等待几秒再试。"
    if code in ("forbidden", "unauthorized"):
        return "调用被拒绝", "请重新在电脑端运行 dbridge direct-setup 同步设备配置。"
    if code == "unknown_tool":
        return "对端工具未配置", "请重新在电脑端运行 dbridge direct-setup（直连）或 setup（中继）同步工具配置。"
    if code == "tool_error":
        return "对端执行失败", (message or "请检查对端设备状态后重试。")[:90]
    if code == "ai_config":
        return "AI 服务未配置", (message or "请运行 dbridge set-ai-key 设置个人 API Key 并下发。")[:90]
    if code == "ai_auth":
        return "AI 服务鉴权失败", (message or "请检查个人 API Key 的权限或剩余额度。")[:90]
    if code == "ai_timeout":
        return "AI 响应超时", "请稍后重试；也可在配置中调大 AI 的 timeout_ms。"
    if code == "ai_error":
        return "AI 调用失败", (message or "请检查 AI 服务地址与模型配置。")[:90]
    if code == "rate_limited":
        return "请求太快", "请稍等片刻再试。"
    if code == "unknown" and message and not message.startswith("{"):
        return "操作失败", message[:90]
    return "操作失败", f"{code}: {message}"[:90]


def local_ai_error_text(raw):
    """本端 /ai/chat 的 ERROR[...] → 可读中文。"""
    code, message = parse_harness_error(raw)
    message = " ".join(str(message or "").split())
    if code == "ai_config":
        return ("本端 AI 未配置：" + (message or "请运行 dbridge set-ai-key 设置个人 API Key。"))[:140]
    if code == "ai_auth":
        return ("本端 AI 鉴权失败：" + (message or "请检查个人 API Key 权限或额度。"))[:140]
    if code == "ai_timeout":
        return "本端 AI 响应超时，请稍后重试或调大 AI timeout_ms。"
    if code == "busy":
        return "本端 AI 正忙，请稍后重试。"
    return ("本端 AI 调用失败：" + (message or code))[:140]


def format_bridge_result(action, payload, peer="b", elapsed_ms=None):
    """把对端工具结果格式化为 (标题, 正文)，与 DeviceBridge 2.x 文案保持一致。"""
    if not isinstance(payload, dict):
        return "操作完成", str(payload)[:80]
    device = str(payload.get("device") or peer)
    simulated = bool(payload.get("simulated"))

    if action == "ping":
        title = f"对端 {device} 在线"
        if elapsed_ms is not None:
            body = f"同步调用往返正常 · 耗时 {int(elapsed_ms)} ms"
        else:
            body = "同步调用往返正常"
        return title, body

    if action == "info":
        title = f"对端 {device} 系统信息"
        host = payload.get("hostname") or "未知主机"
        machine = payload.get("machine") or ""
        line1 = f"主机 {host}" + (f" · {machine}" if machine else "")
        parts2 = []
        total = payload.get("mem_total_mb")
        available = payload.get("mem_available_mb")
        if isinstance(total, (int, float)) and isinstance(available, (int, float)):
            parts2.append(f"内存 {available:.0f}/{total:.0f}MB")
        temp = payload.get("temperature_c")
        if isinstance(temp, (int, float)):
            parts2.append(f"温度 {temp:.1f}℃")
        line2 = " · ".join(parts2) if parts2 else "内存与温度信息不可用"
        parts3 = [f"运行 {humanize_uptime(payload.get('uptime_s'))}"]
        py = payload.get("python")
        if py:
            parts3.append(f"Python {py}")
        if simulated:
            parts3.append("模拟设备")
        return title, "\n".join([line1, line2, " · ".join(parts3)])

    if action == "led_toggle":
        state = bool(payload.get("on", False))
        title = f"对端 {device} 的灯已{'打开' if state else '关闭'}"
        body = "指令已由对端执行" + ("（模拟设备）" if simulated else "")
        return title, body

    if action == "capture":
        title = f"对端 {device} 拍照成功"
        w = payload.get("width")
        h = payload.get("height")
        size = payload.get("bytes")
        parts = []
        if isinstance(w, int) and isinstance(h, int):
            parts.append(f"画面 {w}×{h}")
        if isinstance(size, int):
            parts.append(f"{size} 字节")
        if simulated:
            parts.append("模拟设备")
        body = " · ".join(parts) if parts else "照片已返回"
        if not payload.get("image_base64"):
            body += "\n未收到内联画面，已保存到对端 captures 目录"
        return title, body

    return "操作完成", json.dumps(payload, ensure_ascii=False)[:100]


def text_width(text, font="pet14"):
    s = str(text)
    # 本地预览模拟器支持按字体名精确测宽；真机 MaixPy 的 image.string_size 只量默认字体且不接受 font 参数，
    # 因此真机直接按思源黑体字号估算（中文全宽=字号，西文约 0.56 倍），零异常开销。
    if getattr(M_IMG, "IS_MOCK", False):
        try:
            sz = M_IMG.string_size(s, font=font)
            if hasattr(sz, "width"):
                return int(sz.width() if callable(sz.width) else sz.width)
            return int(sz[0])
        except Exception:
            pass
    size = next((sz for n, sz in FONT_SIZES if n == font), 14)
    w = 0
    for ch in s:
        w += size if ord(ch) > 0x2E7F else int(size * 0.56)
    return w


def wrap_lines(text, max_width, font="pet16", max_lines=2):
    s = str(text or "").replace("\r", "").strip()
    if not s:
        return [""]
    out = []
    truncated = False
    size_hint = next((sz for n, sz in FONT_SIZES if n == font), 16)

    def measure(seg):
        if M_IMG is not None:
            try:
                return int(text_width(seg, font))
            except Exception:
                pass
        return sum(size_hint if ord(ch) > 0x2E7F else int(size_hint * 0.58) for ch in seg)

    for para in s.split("\n"):
        line = ""
        for idx, ch in enumerate(para):
            cand = line + ch
            if not line or measure(cand) <= max_width:
                line = cand
                continue
            if len(out) >= max_lines - 1:
                truncated = True
                line = line.rstrip()
                out.append(line)
                line = ""
                break
            out.append(line.rstrip())
            line = "" if ch == " " else ch
        if line and len(out) < max_lines:
            out.append(line)
        elif line and len(out) >= max_lines:
            truncated = True
        if len(out) >= max_lines:
            break
    if not out:
        out = [""]
    out = out[:max_lines]
    plain_source = "".join(s.split("\n")).replace(" ", "")
    plain_out = "".join(out).replace(" ", "")
    if truncated or (len(plain_out) < len(plain_source)):
        last = out[-1]
        while last and measure(last + "…") > max_width:
            last = last[:-1]
        out[-1] = last + "…"
    return out[:max_lines]


class TouchState:
    """边沿检测：按下边沿触发按钮，松开边沿结束按住说话。"""

    def __init__(self):
        self.prev_down = False

    def update(self, down):
        down = bool(down)
        pressed = down and not self.prev_down
        released = (not down) and self.prev_down
        self.prev_down = down
        return pressed, released


# ---------------------------------------------------------------------------
# 本机 Agent 客户端与离线语音（模式与已验证的 device_bridge 应用一致）
# ---------------------------------------------------------------------------
class AppError(Exception):
    pass


class PeerError(Exception):
    """对端 Harness 调用返回的 ERROR[...] / HTTP 错误（带原始文本 raw）。"""

    def __init__(self, raw):
        super().__init__(str(raw))
        self.raw = str(raw)


class PetClient:
    _spawn_lock = threading.Lock()

    def __init__(self, base_url=AGENT_URL):
        self.base_url = base_url.rstrip("/")
        self._opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    def _request(self, method, path, payload=None, timeout=10.0):
        data = None
        headers = {"Accept": "application/json"}
        if payload is not None:
            data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(self.base_url + path, data=data, headers=headers, method=method)
        try:
            with self._opener.open(req, timeout=timeout) as resp:
                raw = resp.read(4 * 1024 * 1024)
                return json.loads(raw.decode("utf-8"))
        except urllib.error.HTTPError as exc:
            text = ""
            with contextlib.suppress(Exception):
                text = exc.read(4096).decode("utf-8", "replace")
            raise AppError(f"本机 Agent HTTP {exc.code}：{text[:120]}") from None
        except (socket_timeout_types()):
            raise AppError("连接本机 Agent 超时，请稍后再试。") from None
        except urllib.error.URLError as exc:
            raise AppError(f"连不上本机 Agent：{type(exc.reason).__name__}") from None
        except OSError as exc:
            raise AppError(f"本机通信异常：{type(exc).__name__}") from None

    def health(self, timeout=0.8):
        try:
            return self._request("GET", "/health", timeout=timeout)
        except AppError:
            return None

    def ensure_agent(self):
        info = self.health()
        if info and info.get("ok"):
            return info
        with self._spawn_lock:
            info = self.health()
            if info and info.get("ok"):
                return info
            if not AGENT_CONFIG.is_file():
                raise AppError("板端 Agent 尚未部署：请先在电脑运行 dbridge direct-setup 或 setup。")
            self._reap_stale_agent()
            with contextlib.suppress(OSError):
                AGENT_LOG.parent.mkdir(parents=True, exist_ok=True)
            env = {**os.environ, "PYTHONUNBUFFERED": "1"}
            try:
                with AGENT_LOG.open("ab") as lf:
                    proc = subprocess.Popen(
                        [sys.executable, "-B", "-m", "dbridge.cli", "agent", "--config", str(AGENT_CONFIG)],
                        cwd=str(AGENT_DIR), stdin=subprocess.DEVNULL, stdout=lf, stderr=subprocess.STDOUT,
                        start_new_session=True, env=env,
                    )
            except OSError as exc:
                raise AppError(f"本机 Agent 启动失败：{exc}") from None
            with contextlib.suppress(OSError):
                AGENT_PID.write_text(str(proc.pid), encoding="utf-8")
            deadline = time.monotonic() + 10.0
            while time.monotonic() < deadline:
                time.sleep(0.25)
                info = self.health()
                if info and info.get("ok"):
                    return info
                if proc.poll() is not None:
                    break
            raise AppError("本机 Agent 启动失败，请检查 /root/devicebridge/logs/agent.out")

    def _reap_stale_agent(self):
        """已记录的 Agent 进程仍在（可能卡死占着 17800 端口）但健康检查不响应时，清理后自愈重启。"""
        try:
            old_pid = int(AGENT_PID.read_text(encoding="utf-8").strip())
        except Exception:
            return
        if old_pid <= 1 or old_pid == os.getpid() or os.name == "nt":
            return
        proc_dir = Path(f"/proc/{old_pid}")
        if not proc_dir.is_dir():
            return
        try:
            cmdline = (proc_dir / "cmdline").read_bytes().decode("utf-8", "replace")
        except OSError:
            return
        if "dbridge.cli" not in cmdline:
            return
        with contextlib.suppress(OSError):
            os.kill(old_pid, signal.SIGTERM)
        deadline = time.monotonic() + 1.5
        while time.monotonic() < deadline and proc_dir.is_dir():
            time.sleep(0.1)
        if proc_dir.is_dir():
            with contextlib.suppress(OSError):
                os.kill(old_pid, signal.SIGKILL)
            deadline2 = time.monotonic() + 1.5
            while time.monotonic() < deadline2 and proc_dir.is_dir():
                time.sleep(0.1)

    def pet_get(self, path, timeout=4.0):
        return self._request("GET", path, timeout=timeout)

    def pet_action(self, body, timeout=58.0):
        data = self._request("POST", "/pet/action", payload=body, timeout=timeout)
        if not isinstance(data, dict):
            raise AppError("本机 Agent 返回格式异常。")
        return data

    # ---- 设备桥（3.0 并入）：跨板 Harness 调用 / 本端 AI 对话 ----
    def call_peer(self, peer, tool, args, timeout=None):
        """调用本机 Agent 的 /harness/<peer>_<tool> 同步通道，返回 (payload, elapsed_ms)。"""
        alias = peer_tool_alias(peer, tool)
        info = self.health(0.8)
        if info is not None and isinstance(info.get("harness_tools"), list):
            aliases = set(info.get("harness_tools") or [])
            if alias not in aliases:
                raise AppError(f"本机 Agent 未配置对端 {peer} 的工具 {alias}，请在电脑端重新运行 direct-setup 或 setup。")
        url = f"{self.base_url}/harness/{urllib.parse.quote(alias, safe='')}"
        body = json.dumps(args, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(
            url,
            data=body,
            headers={"Content-Type": "application/json", "Accept": "text/plain"},
            method="POST",
        )
        if timeout is None:
            timeout = 40.0 if tool == "ai.chat" else (13.0 if tool == "camera.capture" else 10.0)
        started = time.monotonic()
        try:
            with self._opener.open(req, timeout=timeout) as resp:
                raw = resp.read(8 * 1024 * 1024)
        except urllib.error.HTTPError as exc:
            raw = exc.read(4096)
            text = raw.decode("utf-8", "replace").strip()
            message = text or f"HTTP {exc.code}"
            with contextlib.suppress(Exception):
                parsed = json.loads(text)
                err = parsed.get("error")
                if isinstance(err, dict):
                    message = err.get("message") or err.get("code") or message
            code = "unknown_tool" if exc.code == 404 else f"http_{exc.code}"
            raise PeerError(f"ERROR[{code}]: {message}") from None
        except (socket_timeout_types()):
            raise AppError("等待对端响应超时，请稍后重试。") from None
        except urllib.error.URLError as exc:
            if isinstance(exc.reason, (socket_timeout_types())):
                raise AppError("等待对端响应超时，请稍后重试。") from None
            raise AppError("本机 Agent 无法访问，请确认板端 Agent 正在运行。") from None
        except OSError as exc:
            raise AppError(f"本机 Agent 访问失败：{exc}") from None
        elapsed = int((time.monotonic() - started) * 1000)
        text = raw.decode("utf-8", "replace").strip()
        if text.startswith("ERROR[") and "]:" in text:
            raise PeerError(text)
        try:
            payload = json.loads(text)
        except ValueError:
            payload = text
        if isinstance(payload, dict) and payload.get("error") and not payload.get("ok"):
            message = payload.get("error")
            if isinstance(message, dict):
                message = message.get("message") or message.get("code") or "error"
            raise PeerError(f"ERROR[unknown]: {message}")
        return payload, elapsed

    def local_ai_chat(self, message, history=None, max_tokens=None):
        """调用本机 Agent 的 /ai/chat（仅 127.0.0.1），返回本端 AI 的结果。"""
        args = {"message": message}
        if history:
            args["history"] = list(history)
        if max_tokens:
            args["max_tokens"] = int(max_tokens)
        url = self.base_url + "/ai/chat"
        req = urllib.request.Request(
            url,
            data=json.dumps(args, ensure_ascii=False).encode("utf-8"),
            headers={"Content-Type": "application/json", "Accept": "application/json"},
            method="POST",
        )
        try:
            with self._opener.open(req, timeout=38.0) as resp:
                raw = resp.read(1024 * 1024)
        except urllib.error.HTTPError as exc:
            text = exc.read(4096).decode("utf-8", "replace").strip()
            code = "forbidden" if exc.code == 403 else f"http_{exc.code}"
            raise PeerError(f"ERROR[{code}]: {text or f'HTTP {exc.code}'}") from None
        except (socket_timeout_types()):
            raise AppError("本端 AI 响应超时，请稍后重试。") from None
        except urllib.error.URLError as exc:
            if isinstance(exc.reason, (socket_timeout_types())):
                raise AppError("本端 AI 响应超时，请稍后重试。") from None
            raise AppError("本机 Agent 无法访问，请确认板端 Agent 正在运行。") from None
        except OSError as exc:
            raise AppError(f"本机 Agent 访问失败：{exc}") from None
        try:
            data = json.loads(raw.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            raise AppError("本端 AI 返回了无法解析的响应。") from None
        if not isinstance(data, dict):
            raise AppError("本端 AI 返回了无法解析的响应。")
        if not data.get("ok"):
            err = data.get("error") if isinstance(data.get("error"), dict) else {}
            code = str(err.get("code") or "unknown")
            msg = str(err.get("message") or "local ai failed")
            raise PeerError(f"ERROR[{code}]: {msg}")
        return data.get("result")


def socket_timeout_types():
    import socket
    return (socket.timeout, TimeoutError)


class VoiceEngine:
    def __init__(self, model_path=MODEL_MUD):
        self.model_path = model_path
        self.state = "idle"
        self.error = ""
        self.client = None
        self.thread = None
        self._stop = threading.Event()
        self._started_mono = time.monotonic()

    def start(self):
        self.state = "loading"
        self._started_mono = time.monotonic()
        self.thread = threading.Thread(target=self._run, daemon=True)
        self.thread.start()

    def loading_seconds(self):
        return max(0, int(time.monotonic() - self._started_mono)) if self.state == "loading" else 0

    def _run(self):
        try:
            from maix import sensevoice

            client = sensevoice.Sensevoice(model=self.model_path, stream=False)
            self.client = client
            if self._stop.is_set():
                with contextlib.suppress(Exception):
                    client.stop()
                return
            client.start()
            deadline = time.monotonic() + 45.0
            while not self._stop.is_set() and time.monotonic() < deadline:
                if client.is_ready(block=False):
                    self.state = "ready"
                    print(f"[pet] voice ready in {time.monotonic() - self._started_mono:.1f}s", flush=True)
                    return
                if getattr(client, "thread_is_exit", False):
                    self.state = "error"
                    self.error = "语音模型启动失败"
                    print(f"[pet] voice error: {self.error}", flush=True)
                    return
                time.sleep(0.4)
            if self._stop.is_set():
                self.state = "stopped"
            elif self.state == "loading":
                self.state = "error"
                self.error = "语音模型加载超时"
        except Exception as exc:  # noqa: BLE001
            if not self._stop.is_set():
                self.state = "error"
                self.error = f"{type(exc).__name__}: {exc}"[:60]
                print(f"[pet] voice error: {self.error}", flush=True)

    def transcribe(self, pcm):
        client = self.client
        if self.state != "ready" or client is None:
            raise AppError("语音模型尚未就绪，请稍后再试。")
        try:
            text = client.refer(audio_data=pcm)
        except Exception as exc:  # noqa: BLE001
            raise AppError(f"语音识别失败：{type(exc).__name__}") from None
        return str(text or "").strip()

    def stop(self):
        self._stop.set()
        client = self.client
        self.client = None
        if client is not None:
            with contextlib.suppress(Exception):
                client.stop()
        if self.thread is not None and self.state == "loading":
            self.thread.join(timeout=1.0)
        self.state = "stopped"


# ---------------------------------------------------------------------------
# 绘图基础（MaixPy image 包装，供界面与预览渲染器共用）
# ---------------------------------------------------------------------------
_FONTS_READY = False
_PAL = None


def load_fonts():
    global _FONTS_READY
    if _FONTS_READY or M_IMG is None:
        return
    for name, size in FONT_SIZES:
        with contextlib.suppress(Exception):
            M_IMG.load_font(name, FONT_PATH, size=size)
    _FONTS_READY = True


def pal():
    global _PAL
    if _PAL is None:
        _PAL = {k: M_IMG.Color.from_rgb(*rgb) for k, rgb in PALETTE_RGB.items()}
    return _PAL


def draw_text(dst, x, y, text, color, font="pet16"):
    dst.draw_string(int(x), int(y), str(text), color, font=font, wrap=False)


def draw_center(dst, cx, y, text, color, font="pet14"):
    draw_text(dst, cx - text_width(text, font) // 2, y, text, color, font)


def draw_chevron(dst, cx, cy, direction, color, half_h=5, half_w=3, thick=2):
    """3.7.1 矢量尖括号箭头（direction=-1 左 / +1 右）：以 (cx, cy) 为几何中心，避免字体字形上下偏移。"""
    cx, cy = int(cx), int(cy)
    tip_x = cx + direction * half_w
    tail_x = cx - direction * half_w
    dst.draw_line(tail_x, cy - half_h, tip_x, cy, color, thick)
    dst.draw_line(tip_x, cy, tail_x, cy + half_h, color, thick)


def round_rect(dst, x, y, w, h, r, color):
    x, y, w, h = int(x), int(y), int(w), int(h)
    r = max(0, min(int(r), w // 2, h // 2))
    if r <= 0:
        dst.draw_rect(x, y, w, h, color, -1)
        return
    dst.draw_rect(x + r, y, w - 2 * r, h, color, -1)
    dst.draw_rect(x, y + r, w, h - 2 * r, color, -1)
    dst.draw_circle(x + r, y + r, r, color, -1)
    dst.draw_circle(x + w - r - 1, y + r, r, color, -1)
    dst.draw_circle(x + r, y + h - r - 1, r, color, -1)
    dst.draw_circle(x + w - r - 1, y + h - r - 1, r, color, -1)


def draw_card(dst, x, y, w, h, r, fill, border, border_w=1):
    if border_w > 0:
        round_rect(dst, x, y, w, h, r, border)
        round_rect(dst, x + border_w, y + border_w, w - 2 * border_w, h - 2 * border_w, max(0, r - border_w), fill)
    else:
        round_rect(dst, x, y, w, h, r, fill)


def draw_right(dst, right, y, text, color, font="pet14"):
    draw_text(dst, int(right - text_width(text, font)), int(y), text, color, font)


def draw_card(dst, x, y, w, h, r, fill, border, border_w=1):
    x, y, w, h, r = int(x), int(y), int(w), int(h), int(r)
    if border_w > 0:
        round_rect(dst, x, y, w, h, r, border)
        round_rect(dst, x + border_w, y + border_w, w - 2 * border_w, h - 2 * border_w, max(0, r - border_w), fill)
    else:
        round_rect(dst, x, y, w, h, r, fill)


_COLOR_CACHE = {}


def pal_color(rgb):
    rgb = (int(rgb[0]), int(rgb[1]), int(rgb[2]))
    c = _COLOR_CACHE.get(rgb)
    if c is None:
        c = M_IMG.Color.from_rgb(*rgb)
        _COLOR_CACHE[rgb] = c
    return c


def mix_rgb(a, b, t):
    t = max(0.0, min(1.0, float(t)))
    return tuple(int(round(a[i] + (b[i] - a[i]) * t)) for i in range(3))


def lighten_rgb(rgb, t=0.5):
    return mix_rgb(rgb, PALETTE_RGB["white"], t)


def draw_shadow_card(dst, x, y, w, h, r, fill, border, border_w=1, shadow=True, shadow_dy=3):
    """picoclaw 风格轻投影卡片 + device_bridge 风格细描边圆角。"""
    x, y, w, h, r = int(x), int(y), int(w), int(h), int(r)
    if shadow:
        round_rect(dst, x, y + int(shadow_dy), w, h, r, pal_color(PALETTE_RGB["shadow"]))
    draw_card(dst, x, y, w, h, r, fill, border, border_w)


def draw_pill(dst, x, y, w, h, label, fg, bg_col, border_col=None, dot_col=None, font="pet12", icon=None, icon_col=None):
    x, y, w, h = int(x), int(y), int(w), int(h)
    draw_card(dst, x, y, w, h, h // 2, bg_col, border_col or bg_col, 1 if border_col else 0)
    fsize = next((sz for n, sz in FONT_SIZES if n == font), 12)
    ty = int(y + (h - fsize) // 2 - 2)
    if dot_col is not None and icon is None:
        cx = x + 12
        cy = y + h // 2
        dst.draw_circle(int(cx), int(cy), max(3, h // 6), dot_col, -1)
        draw_text(dst, int(x + 22), ty, label, fg, font)
    elif icon is not None:
        draw_icon(dst, icon, x + 14, y + h // 2, icon_col or fg)
        draw_text(dst, int(x + 28), ty, label, fg, font)
    else:
        draw_center(dst, int(x + w // 2), ty, label, fg, font)


def draw_button(dst, rect, label, p, border=None, fill=None, font="pet16", sub=None, label_color=None, icon=None, icon_col=None, chevron=False):
    x, y, w, h = [int(v) for v in rect]
    border = border or p["border_soft"]
    fill = fill or p["panel2"]
    draw_card(dst, x, y, w, h, min(10, h // 3), fill, border, 1)
    tx_shift = -6 if chevron else 0
    if icon is not None:
        # 左侧圆角图标章
        chip_s = min(26, h - 10)
        cx0 = x + 8
        cy0 = y + (h - chip_s) // 2
        ic = icon_col or border
        chip_bg = pal_color(mix_rgb(PALETTE_RGB["panel2"], _icon_accent_rgb(icon, ic, p), 0.20))
        round_rect(dst, cx0, cy0, chip_s, chip_s, 7, chip_bg)
        draw_icon(dst, icon, cx0 + chip_s // 2, cy0 + chip_s // 2, ic)
        label_cx = int(x + 36 + (w - 36) // 2) + tx_shift
        if sub:
            ty0 = y + max(3, (h - 40) // 2)
            draw_center(dst, label_cx, ty0, label, label_color or p["text"], font)
            draw_center(dst, label_cx, ty0 + 19, sub, p["muted"], "pet12")
        else:
            fsize = next((sz for n, sz in FONT_SIZES if n == font), 14)
            draw_center(dst, label_cx, y + (h - fsize) // 2 - 2, label, label_color or p["text"], font)
    elif sub:
        ty0 = y + max(3, (h - 40) // 2)
        draw_center(dst, x + w // 2, ty0, label, label_color or p["text"], font)
        draw_center(dst, x + w // 2, ty0 + 19, sub, p["muted"], "pet12")
    else:
        fsize = next((sz for n, sz in FONT_SIZES if n == font), 14)
        draw_center(dst, x + w // 2 + tx_shift, y + (h - fsize) // 2 - 2, label, label_color or p["text"], font)
    if chevron:
        draw_text(dst, x + w - 16, y + h // 2 - 13, "›", p["muted"], "pet20")


def _icon_accent_rgb(icon, ic, p):
    for k, v in PALETTE_RGB.items():
        with contextlib.suppress(Exception):
            if pal().get(k) == ic:
                return v
    mapping = {
        "feed": PALETTE_RGB["amber"], "play": PALETTE_RGB["green"], "train": PALETTE_RGB["purple"],
        "sleep": PALETTE_RGB["sky"], "sun": PALETTE_RGB["amber"], "photo": (125, 211, 252),
        "vision": PALETTE_RGB["mint"], "social": PALETTE_RGB["orange"], "gift": PALETTE_RGB["pink"],
        "mic": PALETTE_RGB["mint"], "bridge": PALETTE_RGB["mint"], "exit": PALETTE_RGB["red"],
        "speak": PALETTE_RGB["amber"], "power": PALETTE_RGB["red"],
        "heart": PALETTE_RGB["pink"], "info": PALETTE_RGB["mint"], "more": PALETTE_RGB["mint"],
        "mail": PALETTE_RGB["amber"], "cake": PALETTE_RGB["amber"], "delegate": PALETTE_RGB["sky"],
    }
    return mapping.get(icon, PALETTE_RGB["mint"])


def draw_bar(dst, x, y, w, h, ratio, fill, bg):
    x, y, w, h = int(x), int(y), int(w), int(h)
    ratio = max(0.0, min(1.0, float(ratio)))
    round_rect(dst, x, y, w, h, h // 2, bg)
    fw = int(round(w * ratio))
    if fw >= h:
        round_rect(dst, x, y, fw, h, h // 2, fill)
    elif fw > 0:
        dst.draw_rect(int(x), int(y), int(fw), int(h), fill, -1)


def draw_star(dst, cx, cy, r, color):
    cx, cy = int(round(cx)), int(round(cy))
    r = max(3, int(r))
    dst.draw_line(int(cx - r), int(cy), int(cx + r), int(cy), color, max(2, r // 3))
    dst.draw_line(int(cx), int(cy - r), int(cx), int(cy + r), color, max(2, r // 3))
    r2 = max(2, int(r * 0.6))
    dst.draw_line(int(cx - r2), int(cy - r2), int(cx + r2), int(cy + r2), color, 2)
    dst.draw_line(int(cx - r2), int(cy + r2), int(cx + r2), int(cy - r2), color, 2)


def draw_sparkle4(dst, cx, cy, r, color):
    """四角星芒（用交叉短线模拟，全部 int 参数）"""
    cx, cy, r = int(round(cx)), int(round(cy)), max(2, int(round(r)))
    dst.draw_line(int(cx - r), int(cy), int(cx + r), int(cy), color, 2)
    dst.draw_line(int(cx), int(cy - r), int(cx), int(cy + r), color, 2)
    r2 = max(1, r // 2)
    dst.draw_line(int(cx - r2), int(cy - r2), int(cx + r2), int(cy + r2), color, 1)
    dst.draw_line(int(cx - r2), int(cy + r2), int(cx + r2), int(cy - r2), color, 1)


def draw_heart(dst, cx, cy, size, color):
    cx, cy, size = int(round(cx)), int(round(cy)), max(4, int(round(size)))
    r = max(2, int(size * 0.38))
    # 用圆 + 竖向渐变三角形线段画饱满爱心（全部整数坐标）
    dst.draw_circle(int(cx - r), int(cy - r // 2), int(r), color, -1)
    dst.draw_circle(int(cx + r), int(cy - r // 2), int(r), color, -1)
    steps = max(2, size // 2)
    for i in range(steps + 1):
        yy = int(cy - r // 2 + (size * 0.9) * (i / float(steps)))
        half = max(0, int((r * 2) * (1.0 - i / float(steps + 1))))
        if half >= 1:
            dst.draw_line(int(cx - half), int(yy), int(cx + half), int(yy), color, 2)


def draw_icon(dst, kind, cx, cy, col, bg_cut=None):
    """纯矢量小图标（16~24px 见方），兼容真机 pybind11 int 严格检查与 PIL 模拟器。"""
    cx, cy = int(round(cx)), int(round(cy))
    bg_cut = bg_cut or pal_color(PALETTE_RGB["panel2"])
    if kind == "feed":
        # 小松果：椭圆果实 + 果帽 + 鳞片点
        dst.draw_circle(int(cx), int(cy + 1), 6, col, -1)
        dst.draw_circle(int(cx), int(cy - 1), 5, col, -1)
        round_rect(dst, cx - 6, cy - 6, 12, 4, 2, col)
        dst.draw_line(int(cx), int(cy - 7), int(cx), int(cy - 9), col, 2)
        dark = pal_color(PALETTE_RGB["panel_dark"])
        for ox, oy in ((-2, -1), (2, 1), (-1, 4)):
            dst.draw_rect(int(cx + ox), int(cy + oy), 2, 1, dark, -1)
    elif kind == "play":
        draw_sparkle4(dst, cx, cy, 8, col)
        dst.draw_circle(int(cx + 7), int(cy - 6), 2, col, -1)
    elif kind == "train":
        # 哑铃
        dst.draw_rect(int(cx - 8), int(cy - 5), 4, 10, col, -1)
        dst.draw_rect(int(cx + 5), int(cy - 5), 4, 10, col, -1)
        dst.draw_rect(int(cx - 4), int(cy - 1), 8, 3, col, -1)
        dst.draw_rect(int(cx - 9), int(cy - 3), 1, 6, col, -1)
        dst.draw_rect(int(cx + 9), int(cy - 3), 1, 6, col, -1)
    elif kind in ("sleep", "moon"):
        # 弯月：大圆减去偏上右背景圆（若背景非纯色也不突兀，改用圆环弧）
        dst.draw_circle(int(cx), int(cy), 8, col, 3)
        dst.draw_circle(int(cx + 4), int(cy - 3), 7, bg_cut, -1)
        dst.draw_circle(int(cx + 7), int(cy - 6), 2, col, -1)
    elif kind == "sun":
        dst.draw_circle(int(cx), int(cy), 5, col, -1)
        for dx, dy in ((0, -8), (0, 8), (-8, 0), (8, 0), (-6, -6), (6, -6), (-6, 6), (6, 6)):
            dst.draw_line(int(cx + dx * 0.65), int(cy + dy * 0.65), int(cx + dx), int(cy + dy), col, 2)
    elif kind == "photo":
        # 相机
        round_rect(dst, cx - 9, cy - 6, 18, 13, 3, col)
        dst.draw_rect(int(cx - 4), int(cy - 8), 8, 3, col, -1)
        dst.draw_circle(int(cx), int(cy), 5, bg_cut, -1)
        dst.draw_circle(int(cx), int(cy), 3, col, -1)
        dst.draw_circle(int(cx + 6), int(cy - 4), 1, bg_cut, -1)
    elif kind == "vision":
        # 扫描框 + 中心瞳孔（云端识图）
        for sx in (-1, 1):
            for sy in (-1, 1):
                bx, by = cx + sx * 9, cy + sy * 8
                dst.draw_line(int(bx), int(by - sy * 3), int(bx), int(by), col, 2)
                dst.draw_line(int(bx), int(by), int(bx - sx * 3), int(by), col, 2)
        dst.draw_circle(int(cx), int(cy), 5, col, 2)
        dst.draw_circle(int(cx), int(cy), 2, col, -1)
    elif kind == "social":
        # 对话气泡 + 心形点
        round_rect(dst, cx - 9, cy - 8, 18, 13, 4, col)
        dst.draw_rect(int(cx - 5), int(cy + 5), 4, 3, col, -1)
        dot = pal_color(PALETTE_RGB["panel"])
        dst.draw_circle(int(cx - 4), int(cy - 1), 1, dot, -1)
        dst.draw_circle(int(cx), int(cy - 1), 1, dot, -1)
        dst.draw_circle(int(cx + 4), int(cy - 1), 1, dot, -1)
    elif kind == "gift":
        # 礼盒 + 丝带 + 蝴蝶结
        round_rect(dst, cx - 8, cy - 2, 16, 10, 2, col)
        round_rect(dst, cx - 9, cy - 6, 18, 5, 2, col)
        dark = pal_color(PALETTE_RGB["panel2"])
        dst.draw_rect(int(cx - 1), int(cy -6), 3, 14, dark, -1)
        dst.draw_circle(int(cx - 3), int(cy - 8), 3, col, 2)
        dst.draw_circle(int(cx + 3), int(cy - 8), 3, col, 2)
    elif kind == "heart":
        draw_heart(dst, cx, cy, 17, col)
    elif kind == "info":
        dst.draw_circle(int(cx), int(cy), 9, col, 2)
        dst.draw_circle(int(cx), int(cy - 4), 2, col, -1)
        dst.draw_line(int(cx), int(cy - 1), int(cx), int(cy + 5), col, 2)
    elif kind == "more":
        for ox in (-8, 2):
            for oy in (-8, 2):
                round_rect(dst, cx + ox, cy + oy, 6, 6, 2, col)
    elif kind == "mail":
        # 信封：圆角矩形 + 折线封口
        round_rect(dst, cx - 9, cy - 6, 18, 13, 3, col)
        dst.draw_line(int(cx - 8), int(cy - 4), int(cx), int(cy + 2), bg_cut, 2)
        dst.draw_line(int(cx), int(cy + 2), int(cx + 8), int(cy - 4), bg_cut, 2)
    elif kind == "cake":
        # 纸杯蛋糕：杯托 + 奶油 + 樱桃
        round_rect(dst, cx - 7, cy + 1, 14, 8, 2, col)
        dst.draw_line(int(cx - 7), int(cy), int(cx + 7), int(cy), bg_cut, 1)
        dst.draw_circle(int(cx - 4), int(cy - 2), 4, col, -1)
        dst.draw_circle(int(cx + 4), int(cy - 2), 4, col, -1)
        dst.draw_circle(int(cx), int(cy - 5), 5, col, -1)
        dst.draw_circle(int(cx), int(cy - 9), 2, col, -1)
    elif kind == "delegate":
        # 纸飞机：机头 + 折痕 + 尾翼
        dst.draw_line(int(cx - 9), int(cy + 5), int(cx + 9), int(cy - 6), col, 2)
        dst.draw_line(int(cx - 9), int(cy + 5), int(cx - 1), int(cy - 1), col, 2)
        dst.draw_line(int(cx - 1), int(cy - 1), int(cx + 9), int(cy - 6), col, 2)
        dst.draw_line(int(cx - 1), int(cy - 1), int(cx - 2), int(cy + 6), col, 2)
        dst.draw_line(int(cx - 2), int(cy + 6), int(cx + 9), int(cy - 6), col, 2)
    elif kind == "mic":
        round_rect(dst, cx - 4, cy - 9, 8, 12, 4, col)
        dst.draw_line(int(cx - 7), int(cy - 2), int(cx - 7), int(cy + 1), col, 2)
        dst.draw_line(int(cx + 7), int(cy - 2), int(cx + 7), int(cy + 1), col, 2)
        dst.draw_line(int(cx - 7), int(cy + 1), int(cx - 4), int(cy + 4), col, 2)
        dst.draw_line(int(cx + 7), int(cy + 1), int(cx + 4), int(cy + 4), col, 2)
        dst.draw_line(int(cx - 4), int(cy + 4), int(cx + 4), int(cy + 4), col, 2)
        dst.draw_line(int(cx), int(cy + 4), int(cx), int(cy + 8), col, 2)
        dst.draw_line(int(cx - 4), int(cy + 8), int(cx + 4), int(cy + 8), col, 2)
    elif kind == "bridge":
        dst.draw_circle(int(cx - 6), int(cy), 4, col, -1)
        dst.draw_circle(int(cx + 6), int(cy), 4, col, -1)
        dst.draw_line(int(cx - 3), int(cy), int(cx + 3), int(cy), col, 3)
        dst.draw_line(int(cx - 6), int(cy - 7), int(cx + 6), int(cy - 7), col, 2)
        dst.draw_line(int(cx - 6), int(cy - 7), int(cx - 6), int(cy - 3), col, 2)
        dst.draw_line(int(cx + 6), int(cy - 7), int(cx + 6), int(cy - 3), col, 2)
    elif kind in ("exit", "power"):
        # 电源图标
        dst.draw_circle(int(cx), int(cy + 1), 8, col, 2)
        dst.draw_circle(int(cx + 5), int(cy - 5), 3, bg_cut, -1)
        dst.draw_line(int(cx), int(cy - 9), int(cx), int(cy), col, 3)
    elif kind == "speak":
        # 喇叭 + 声波（镂空细线条更清晰）
        dst.draw_rect(int(cx - 8), int(cy - 3), 4, 6, col, -1)
        dst.draw_line(int(cx - 5), int(cy - 3), int(cx + 1), int(cy - 7), col, 2)
        dst.draw_line(int(cx - 5), int(cy + 3), int(cx + 1), int(cy + 7), col, 2)
        dst.draw_line(int(cx + 1), int(cy - 7), int(cx + 1), int(cy + 7), col, 2)
        dst.draw_line(int(cx + 5), int(cy - 4), int(cx + 8), int(cy), col, 2)
        dst.draw_line(int(cx + 8), int(cy), int(cx + 5), int(cy + 4), col, 2)
        dst.draw_circle(int(cx + 3), int(cy), 7, col, 1)
    elif kind == "call":
        # 麦克风（实时通话）：胶囊 + 支架
        round_rect(dst, int(cx - 4), int(cy - 9), 9, 12, 4, col)
        dst.draw_line(int(cx), int(cy + 3), int(cx), int(cy + 7), col, 2)
        dst.draw_line(int(cx - 5), int(cy + 8), int(cx + 5), int(cy + 8), col, 2)
        dst.draw_line(int(cx - 6), int(cy - 3), int(cx - 6), int(cy + 1), col, 1)
        dst.draw_line(int(cx + 6), int(cy - 3), int(cx + 6), int(cy + 1), col, 1)
    elif kind == "remote":
        # 地球仪：外圈 + 经线 + 纬线
        dst.draw_circle(int(cx), int(cy), 9, col, 2)
        dst.draw_line(int(cx - 9), int(cy), int(cx + 9), int(cy), col, 2)
        dst.draw_line(int(cx), int(cy - 9), int(cx), int(cy + 9), col, 2)
        dst.draw_circle(int(cx), int(cy), 4, col, 1)
    elif kind == "ai":
        # 小芯片 + 天线 + 星点
        round_rect(dst, cx - 8, cy - 6, 16, 13, 4, col)
        dst.draw_circle(int(cx - 4), int(cy - 1), 2, bg_cut, -1)
        dst.draw_circle(int(cx + 4), int(cy - 1), 2, bg_cut, -1)
        dst.draw_line(int(cx - 3), int(cy + 3), int(cx + 3), int(cy + 3), bg_cut, 2)
        dst.draw_line(int(cx), int(cy - 6), int(cx), int(cy - 10), col, 2)
        dst.draw_circle(int(cx), int(cy - 11), 2, col, -1)
        for oy in (-3, 0, 3):
            dst.draw_line(int(cx - 11), int(cy + oy), int(cx - 8), int(cy + oy), col, 2)
            dst.draw_line(int(cx + 8), int(cy + oy), int(cx + 11), int(cy + oy), col, 2)
    elif kind == "qr":
        # 二维码：三个定位角 + 右下点阵
        for ox, oy in ((-8, -8), (3, -8), (-8, 3)):
            round_rect(dst, cx + ox, cy + oy, 5, 5, 1, col)
            dst.draw_rect(int(cx + ox + 1), int(cy + oy + 1), 3, 3, bg_cut, -1)
            dst.draw_rect(int(cx + ox + 2), int(cy + oy + 2), 1, 1, col, -1)
        for ox, oy in ((4, 4), (7, 4), (4, 7), (8, 8), (1, 4), (4, 1)):
            dst.draw_rect(int(cx + ox), int(cy + oy), 2, 2, col, -1)
    elif kind == "check":
        dst.draw_line(int(cx - 7), int(cy), int(cx - 2), int(cy + 5), col, 3)
        dst.draw_line(int(cx - 2), int(cy + 5), int(cx + 8), int(cy - 6), col, 3)
    else:
        dst.draw_circle(int(cx), int(cy), 5, col, -1)


# ---------------------------------------------------------------------------
# 美术素材懒加载缓存（预合成的抗锯齿精灵场景图、全局底图、徽章，全部不透明 RGB）
# ---------------------------------------------------------------------------
ASSET_DIR = Path(__file__).resolve().parent / "assets"
SCENE_VIEW_X, SCENE_VIEW_Y = 142, 76
SCENE_VIEW_W, SCENE_VIEW_H = 356, 204

_SCENE_FACES = frozenset(("happy", "calm", "excited", "hungry", "tired", "sleepy", "miss", "blink", "listening"))
_SCENE_ALIASES = {
    "curious": "calm", "love": "excited", "sad": "miss", "angry": "hungry",
    "smile": "happy", "joy": "excited", "normal": "calm",
}
_ASSET_SINGLE = {}
_ASSET_SCENE = {}
_ASSET_STAGE = {}
_ASSET_MISS = set()

# 8 个功能按钮的视觉主题（柔和描边 + 图标主题色 + 图标类型）
ACTION_BTN_STYLE = {
    "feed": ("feed", (251, 191, 36)),
    "play": ("play", (52, 211, 153)),
    "train": ("train", (167, 139, 250)),
    "sleep": ("sleep", (56, 189, 248)),
    "photo": ("photo", (125, 211, 252)),
    "vision": ("vision", (45, 212, 191)),
    "social": ("social", (251, 146, 60)),
    "gift": ("gift", (244, 114, 182)),
}


def _asset_single(name):
    if name in _ASSET_SINGLE:
        return _ASSET_SINGLE[name]
    if name in _ASSET_MISS or M_IMG is None:
        return None
    try:
        path = ASSET_DIR / name
        if not path.is_file():
            _ASSET_MISS.add(name)
            return None
        img = M_IMG.load(str(path))
        if img is not None:
            _ASSET_SINGLE[name] = img
            return img
    except Exception:
        pass
    _ASSET_MISS.add(name)
    return None


# ---------------------------------------------------------------------------
# 3.6 动态场景主题：四季（春/夏/秋/冬）× 四时段（晨/昼/暮/夜），按真实时间自动切换
# ---------------------------------------------------------------------------
SCENE_SEASONS = ("spring", "summer", "autumn", "winter")
SCENE_DAYPARTS = ("morning", "day", "dusk", "night")
SCENE_THEME_KEYS = tuple(f"{s}_{d}" for s in SCENE_SEASONS for d in SCENE_DAYPARTS)
SCENE_SEASON_LABELS = {"spring": "春", "summer": "夏", "autumn": "秋", "winter": "冬"}
SCENE_DAYPART_LABELS = {"morning": "晨光", "day": "白天", "dusk": "黄昏", "night": "夜晚"}
SCENE_THEME_LABELS = {f"{s}_{d}": f"{SCENE_SEASON_LABELS[s]}·{SCENE_DAYPART_LABELS[d]}"
                      for s in SCENE_SEASONS for d in SCENE_DAYPARTS}
SCENE_FALLBACK_THEME = "winter_day"


def scene_season_for_month(month):
    m = int(month or 1)
    if 3 <= m <= 5:
        return "spring"
    if 6 <= m <= 8:
        return "summer"
    if 9 <= m <= 11:
        return "autumn"
    return "winter"


def scene_daypart_for_hour(hour):
    h = int(hour or 0) % 24
    if 5 <= h < 10:
        return "morning"
    if 10 <= h < 16:
        return "day"
    if 16 <= h < 19:
        return "dusk"
    return "night"


def auto_scene_theme(ts=None):
    """根据本机真实时间算当前默认主题（季节按北半球温带：3-5春 / 6-8夏 / 9-11秋 / 12-2冬）。"""
    lt = time.localtime(time.time() if ts is None else float(ts))
    return f"{scene_season_for_month(lt.tm_mon)}_{scene_daypart_for_hour(lt.tm_hour)}"


def resolve_scene_theme(override="", ts=None):
    """手动覆盖优先（必须是合法主题 key），否则按真实时间自动选择。"""
    ov = str(override or "").strip().lower()
    if ov in SCENE_THEME_KEYS:
        return ov
    return auto_scene_theme(ts)


def _scene_hash(i, salt=0.0):
    """确定性伪随机（0..1），用于场景粒子/特效：同帧稳定、不依赖 random，板上与预览表现一致。"""
    v = math.sin(i * 12.9898 + salt * 78.233) * 43758.5453
    return v - math.floor(v)


def _asset_stage_bg(form, theme=None):
    """3.6 全舞台背景（612×340）：按主题选择四季/时段场景；素材缺失自动回退默认主题。"""
    form = max(1, min(4, int(form or 1)))
    theme_key = str(theme or "").strip().lower()
    if theme_key not in SCENE_THEME_KEYS:
        theme_key = auto_scene_theme()
    cache_key = (theme_key, form)
    if cache_key in _ASSET_STAGE:
        return _ASSET_STAGE[cache_key]
    if M_IMG is None:
        return None
    for candidate in (theme_key, SCENE_FALLBACK_THEME):
        try:
            path = ASSET_DIR / f"stage_{candidate}_{form}.jpg"
            if path.is_file():
                img = M_IMG.load(str(path))
                if img is not None:
                    _ASSET_STAGE[cache_key] = img
                    return img
        except Exception:
            continue
    return None


def _asset_scene(form, face, pose, theme=None):
    form = max(1, min(4, int(form or 1)))
    face = str(face or "happy")
    if face not in _SCENE_FACES:
        face = _SCENE_ALIASES.get(face, "happy")
    pose = 1 if pose else 0
    theme_key = str(theme or "").strip().lower()
    if theme_key not in SCENE_THEME_KEYS:
        theme_key = auto_scene_theme()
    key = (theme_key, form, face, pose)
    if key in _ASSET_SCENE:
        return _ASSET_SCENE[key]
    if M_IMG is None:
        return None
    for candidate in (theme_key, SCENE_FALLBACK_THEME):
        try:
            path = ASSET_DIR / f"s_{candidate}_{form}_{face}_{pose}.jpg"
            if path.is_file():
                img = M_IMG.load(str(path))
                if img is not None:
                    # 限制同时驻留内存的场景图数量（每张 RGB888 约 218KB，28 张上限约 6MB）
                    if len(_ASSET_SCENE) >= 28:
                        _ASSET_SCENE.clear()
                    _ASSET_SCENE[key] = img
                    return img
        except Exception:
            continue
    return None


# ---------------------------------------------------------------------------
# 矢量兜底角色（仅在场景素材缺失时使用，纯圆与圆角矩形绘制，无横纹锯齿，全部 int 坐标）
# ---------------------------------------------------------------------------
def draw_pet_character(dst, p, cx, cy, form=1, face="happy", t=0.0, scale=1.0, blink=False, cheering=0.0):
    cx, cy = int(round(cx)), int(round(cy))
    bob = int(round(math.sin(t * 2.6) * 3.0))
    if cheering > 0:
        bob -= int(round(abs(math.sin(t * 10.0)) * 8.0))
    cy += bob
    s = float(scale) * (1.0 + 0.04 * (max(1, min(4, int(form))) - 1))
    rx = max(10, int(44 * s))
    ry = max(10, int(48 * s))
    form = max(1, min(4, int(form)))

    # 脚下能量环
    if form >= 3:
        dst.draw_circle(int(cx), int(cy + ry), int(rx * 1.08), p["mint"], 2)

    # 斗篷
    if form >= 2:
        cape_col = p["purple"]
        round_rect(dst, int(cx - rx * 1.2), int(cy - ry * 0.42), int(rx * 2.4), int(ry * 1.3), int(16 * s), cape_col)

    # 小脚与小手
    for side in (-1, 1):
        round_rect(dst, int(cx + side * rx * 0.46 - 11 * s), int(cy + ry * 0.88), int(22 * s), int(11 * s), 5, p["orange_dark"])
        arm_lift = int(16 * s) if (cheering > 0 or face == "excited") else 0
        dst.draw_circle(int(cx + side * rx * 1.04), int(cy + ry * 0.28 - arm_lift), max(4, int(8 * s)), p["orange"], -1)

    # 圆润主体（用多个实心圆叠加出平滑纵向渐变感，无横向条纹）
    dst.draw_circle(int(cx), int(cy), int(min(rx, ry)), p["orange"], -1)
    for i in range(-ry, ry + 1, 2):
        half = int(rx * math.sqrt(max(0.0, 1.0 - (i / float(ry)) ** 2)))
        if half > 0:
            col = p["orange_light"] if i < -ry * 0.25 else p["orange"]
            dst.draw_line(int(cx - half), int(cy + i), int(cx + half), int(cy + i), col, 3)

    # 奶油脸蛋
    fcy = int(cy - ry * 0.24)
    frx, fry = int(rx * 0.74), int(ry * 0.54)
    for i in range(-fry, fry + 1, 2):
        half = int(frx * math.sqrt(max(0.0, 1.0 - (i / float(max(1, fry))) ** 2)))
        if half > 0:
            dst.draw_line(int(cx - half), int(fcy + i), int(cx + half), int(fcy + i), p["cream"], 3)

    # 腮红
    for side in (-1, 1):
        dst.draw_circle(int(cx + side * frx * 0.70), int(fcy + fry * 0.26), max(3, int(6 * s)), p["pink"], -1)

    # 眼睛
    edx = int(frx * 0.42)
    ey = int(fcy - fry * 0.08)
    er = max(4, int(8 * s))
    for side in (-1, 1):
        ex = int(cx + side * edx)
        if blink or face in ("sleepy", "blink"):
            dst.draw_line(int(ex - er), int(ey + 2), int(ex + er), int(ey + 2), p["dark_eye"], 3)
        elif face == "excited":
            dst.draw_line(int(ex - er), int(ey + 3), int(ex), int(ey - er // 2), p["dark_eye"], 3)
            dst.draw_line(int(ex), int(ey - er // 2), int(ex + er), int(ey + 3), p["dark_eye"], 3)
        else:
            dst.draw_circle(int(ex), int(ey), int(er), p["dark_eye"], -1)
            dst.draw_circle(int(ex - er // 3), int(ey - er // 3), max(2, er // 3), p["white"], -1)

    # 嘴巴
    my = int(fcy + fry * 0.38)
    if face in ("excited", "happy") or cheering > 0:
        dst.draw_circle(int(cx), int(my + 1), max(3, int(5 * s)), p["dark_eye"], -1)
        dst.draw_circle(int(cx), int(my + 3), max(2, int(3 * s)), p["pink"], -1)
    elif face in ("tired", "miss", "hungry"):
        dst.draw_circle(int(cx), int(my), max(2, int(3 * s)), p["dark_eye"], -1)
    else:
        dst.draw_line(int(cx - 5), int(my - 1), int(cx - 2), int(my + 2), p["dark_eye"], 2)
        dst.draw_line(int(cx - 2), int(my + 2), int(cx + 2), int(my + 2), p["dark_eye"], 2)
        dst.draw_line(int(cx + 2), int(my + 2), int(cx + 5), int(my - 1), p["dark_eye"], 2)

    # 头顶嫩芽与形态头饰
    top_y = int(cy - ry)
    dst.draw_line(int(cx), int(top_y + 2), int(cx), int(top_y - int(12 * s)), p["green"], max(3, int(4 * s)))
    if form < 4:
        for side in (-1, 1):
            dst.draw_circle(int(cx + side * 8 * s), int(top_y - 12 * s), max(4, int(7 * s)), p["green"] if side < 0 else p["mint"], -1)
    else:
        cy_c = top_y - int(4 * s)
        draw_card(dst, int(cx - 22 * s), cy_c, int(44 * s), int(11 * s), 4, p["gold"], p["amber"], 0)
        for ox in (-14, 0, 14):
            dst.draw_line(int(cx + ox * s), cy_c, int(cx + ox * s), int(cy_c - 13 * s), p["gold"], max(3, int(5 * s)))
    if form == 3:
        hy = int(top_y - 22 * s)
        dst.draw_circle(int(cx), int(hy), max(8, int(20 * s)), p["gold"], 3)


def _bind_maix():
    global M_APP, M_AUDIO, M_CAMERA, M_DISP, M_IMG, M_TOUCH
    from maix import app as _app, audio as _audio, display as _display, image as _image, touchscreen as _touch
    try:
        from maix import camera as _camera
    except Exception:  # noqa: BLE001
        _camera = None
    M_APP, M_AUDIO, M_CAMERA, M_DISP, M_IMG, M_TOUCH = _app, _audio, _camera, _display, _image, _touch


class PetApp:
    def __init__(self):
        self.stop = False
        self.next_app = None
        self.fatal = False
        self.client = PetClient()
        self.voice = VoiceEngine()
        self.recorder = None
        self.recording = False
        self.record_started = 0.0
        self.pcm = bytearray()
        self.audio_error = ""
        self.ai_isp_old = "1"
        self.ai_isp_changed = False
        self.busy_claimed = False

        self.pet = {}
        self.bridge = {}
        self.ai_info = {}
        self.remote_info = {}
        self._remote_auto_pending = False
        self.connected = False
        self.status_error = ""
        self.pending = []
        self.seen_event_ids = set()
        self.seen_msg_ids = set()
        self.last_seq = 0
        self._events_inited = False
        self._boot_id = ""

        self.title = "松果灵宠"
        self.reply = "你好呀！我是你的松果小宝贝～正在唤醒住在板子里的小伙伴…"
        self.last_spoken_text = ""
        self.bubble = ""
        self.bubble_until = 0.0
        self.busy_op = None
        self.busy_label = ""
        self.busy_since = 0.0
        self.busy_kind = None
        self.queued_chat = ""      # 忙的时候收到的对话请求（只留最新一条），忙完自动接上

        self.particles = []
        self.cheer_until = 0.0
        self.chewing_until = 0.0
        self.flash_until = 0.0
        # 3.6 动态场景互动特效（雪人堆建/打雪仗/追花瓣/扑萤火虫/扫落叶），与 care 粒子分开管理
        self.scene_fx = None
        self._pending_play_scene = ""
        # 3.7 云端 AI 场景：整幅场景图缓存（按 path 切换，失败 4 秒后再试）
        self._ai_scene_img = None
        self._ai_scene_img_key = ""
        self._ai_scene_img_tried_path = ""
        self._ai_scene_img_tried_ts = 0.0

        # ---- 3.4 主动生活：宠物自己决定动作/说话，前台只负责演出来
        self.life = {"act": "", "face": "", "until": 0.0, "reason": ""}
        self.bubble_q = []          # 气泡排队，避免主动行为互相覆盖
        self.diary = []             # 日记（档案 › 日记）
        self.achv = None            # 成就进度
        self.report = None          # 成长周报
        self.probe = None           # AI 全链路自检结果

        self.preview_img = None
        self.preview_path = ""
        self.preview_until = 0.0
        self._photo_seen = {}
        self.target_peer = ""
        self.voice_exit_deadline = 0.0
        self.voice_exit_text = ""

        # ---- 2.0 多视图 / 对话流 / 实时画面 / 工具 / 定时
        self.view = "home"
        self.chat_messages = []          # 气泡流：[{role:"user"|"pet", text, ts, title}]
        self.chat_scroll = 0             # 距离底部的像素偏移（0=最新）
        self._history_loaded = False
        self._chat_layout_key = None
        self._chat_layout_val = None
        self.tools_page = 0
        self.tool_result = None          # 3.8 工具页执行结果浮层（{title, ok, text, ts}）
        self.tool_mgr_page = 0           # 「管理工具」抽屉页码
        self._tool_running = None        # 正在运行的自定义工具 {id, name}
        self.sched_page = 0
        self.builtin_tools = []
        self.external_tools = []
        self.external_servers = []
        self.live_cam = None
        self.live_frame = None
        self.live_err = ""
        self.live_note = ""
        self.live_note_until = 0.0
        self.live_fps = 0.0
        self._live_last_ts = 0.0
        self._live_fail_count = 0
        self._live_snap_path = ""
        self._live_snap_ts = 0.0
        # 3.4 实时 AI 通话（半双工：模型说话时暂停送麦克风，避免喇叭回声被自己听回去）
        self.call = {"on": False, "state": "idle", "started": 0.0, "text": "", "err": "", "muted": False, "units": 0}
        self._call_stop = threading.Event()
        self._call_threads = []
        self._call_player = None
        self._call_player_lock = threading.Lock()

        # ---- 3.0 设备桥（并入「设备」Tab）
        self.led_on = False
        self.bridge_result = {
            "title": "设备桥已就绪",
            "body": "点按钮或说「测试连通 / 对端拍照 / 问对端AI：你好」，直接联动另一块板。",
            "ok": True,
            "ts": 0.0,
        }
        # 3.1 底部操作抽屉：None 或 {"kind": "feed"|"play"|"train"|"sleep"|"more"|"social"|"delegate"|"inbox"|"dossier"|"ai"}
        self.sheet = None
        # 3.2 AI 扫码配对会话：{"active", "code", "url", "port", "qr_size", "qr_rows", "deadline", "expires_in"}
        self._ai_setup = None
        # 3.3 远端配置扫码会话：{"active", "code", "url", "port", "qr_size", "qr_rows", "deadline", "expires_in"}
        self._remote_setup = None
        # 3.9 能力配置扫码会话（HTTP 工具 / MCP 服务）
        self._ext_setup = None
        self._ext_auto_pending = False

        self._lock = threading.Lock()
        self._inbox = queue.Queue(maxsize=80)
        self._poller_stop = threading.Event()
        self._poller_thread = None
        self._audio_proc = None
        self._audio_deadline = 0.0
        self.touch_state = TouchState()
        # 3.5 左右滑动翻页：按下起点（仅空白/非控件区域）/最近按下坐标/切页后 200ms 防误触窗口
        self._swipe_from = None
        self._swipe_last = None
        self.swipe_lock_until = 0.0
        self._started_ts = time.monotonic()
        self._pcm_lock = threading.Lock()
        self._rec_stop = threading.Event()
        self._rec_thread = None
        self._asr_thread = None

    # ------------------------------------------------------------ busy & ai
    @staticmethod
    def _pid_alive(pid: int) -> bool:
        """判断 busy 标记的归属进程还在不在；判不了就当它活着，避免抢别人。"""
        try:
            pid = int(pid)
        except Exception:
            return True
        if pid <= 0:
            return False
        try:
            if Path("/proc").is_dir():
                return Path(f"/proc/{pid}").exists()
        except Exception:
            pass
        if os.name == "nt":
            # Windows 上 os.kill(pid, 0) 会真的 TerminateProcess，只能走 OpenProcess 探测
            try:
                import ctypes

                kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
                handle = kernel32.OpenProcess(0x00100000, False, pid)  # SYNCHRONIZE
                if not handle:
                    return False
                kernel32.CloseHandle(handle)
                return True
            except Exception:
                return True
        try:
            os.kill(pid, 0)
            return True
        except PermissionError:
            return True
        except OSError:
            return False
        except Exception:
            return True

    def claim_busy(self):
        try:
            BUSY_PATH.parent.mkdir(parents=True, exist_ok=True)
            for _ in range(2):
                try:
                    with BUSY_PATH.open("x", encoding="utf-8") as fh:
                        fh.write(str(os.getpid()))
                    self.busy_claimed = True
                    return
                except FileExistsError:
                    owner = ""
                    with contextlib.suppress(OSError):
                        owner = BUSY_PATH.read_text(encoding="utf-8").strip()
                    if owner.isdigit() and int(owner) != os.getpid() and self._pid_alive(int(owner)):
                        raise AppError("设备忙：请先退出正在运行的其他应用，再打开松果灵宠。") from None
                    # 归属进程已经不在（上次被杀/异常退出）：残留标记清理后重试，别让宠物再也打不开
                    if BUSY_PATH.is_file():
                        with contextlib.suppress(OSError):
                            BUSY_PATH.unlink()
            raise AppError("设备忙：请先退出正在运行的其他应用，再打开松果灵宠。") from None
        except OSError:
            self.busy_claimed = False

    def release_busy(self):
        if not self.busy_claimed:
            return
        try:
            if BUSY_PATH.is_file() and BUSY_PATH.read_text(encoding="utf-8").strip() == str(os.getpid()):
                BUSY_PATH.unlink()
        except OSError:
            pass
        self.busy_claimed = False

    # ------------------------------------------------------------ helpers
    def set_dialog(self, title, body, bubble=None):
        self.title = str(title or "松果灵宠")[:24]
        self.reply = str(body or "")
        if self.reply.strip():
            self.last_spoken_text = self.reply
        if bubble:
            self.bubble = str(bubble)[:60]
            self.bubble_until = time.monotonic() + 4.5

    def say(self, text, seconds=4.0):
        """说一句：当前没气泡就直接说；正在说就排队（最多积 3 句），不互相覆盖。"""
        text = str(text or "").strip()
        if not text:
            return
        now = time.monotonic()
        if not self.bubble or now >= self.bubble_until:
            self.bubble = text[:60]
            self.bubble_until = now + seconds
            return
        if len(self.bubble_q) < 3:
            self.bubble_q.append((text[:60], seconds))

    def _pump_bubble(self):
        now = time.monotonic()
        if self.bubble and now < self.bubble_until:
            return
        if self.bubble_q:
            text, seconds = self.bubble_q.pop(0)
            self.bubble = text
            self.bubble_until = now + seconds
        elif self.bubble:
            self.bubble = ""

    def _spawn_anim(self, kind, count=8):
        now = time.monotonic()
        for i in range(count):
            angle = (i / float(max(1, count))) * math.pi * 2 + (now % 1.0)
            speed = 26 + (i * 13) % 34
            self.particles.append({
                "kind": kind,
                "x": 200 + math.cos(angle) * 48,
                "y": 190 + math.sin(angle) * 40,
                "vx": math.cos(angle) * speed * 0.5,
                "vy": -abs(math.sin(angle)) * speed - 22,
                "born": now,
                "life": 1.4 + (i % 3) * 0.25,
            })
        self.particles = self.particles[-70:]

    # ------------------------------------------------------- 3.6 动态场景互动特效
    def _trigger_scene_fx(self, kind, dur=None):
        secs = {"snowman_build": 3.2, "snowball_throw": 1.1, "snowball_hit": 0.9,
                "petals": 2.6, "fireflies": 2.8, "leaves": 2.4, "butterflies": 2.4}
        kind = str(kind or "")
        if kind not in secs:
            return
        self.scene_fx = {"kind": kind, "start": time.monotonic(),
                         "dur": float(dur if dur is not None else secs[kind])}

    def _on_play_scene_success(self, scene_action):
        """本地季节玩法（由 play 动作成功触发）：冬季堆雪人落盘到本地快照并播放三阶段堆建动画。"""
        if scene_action == "snowman":
            if isinstance(self.pet, dict):
                sc = self.pet.get("scene")
                if not isinstance(sc, dict):
                    sc = {}
                    self.pet["scene"] = sc
                sc["snowman"] = time.time()
            self._trigger_scene_fx("snowman_build")
            self._spawn_anim("star", 8)
        elif scene_action in ("petals", "fireflies", "leaves", "butterflies"):
            self._trigger_scene_fx(scene_action)
            self._spawn_anim("star", 6)

    def _handle_scene_event(self, evt):
        """后台场景事件：换主题 / 堆雪人 / 打雪仗（发出或收到）/ 季节玩耍。"""
        if not isinstance(evt, dict):
            return
        action = str(evt.get("action") or "")
        now = time.monotonic()
        if action in ("ai_generating", "ai_scene", "ai_scene_error", "ai_scene_clear"):
            self._handle_ai_scene_event(evt, action, now)
            return
        if action == "theme":
            theme = str(evt.get("theme") or "").strip().lower()
            override = str(evt.get("override") if evt.get("override") is not None else theme)
            if isinstance(self.pet, dict):
                sc = self.pet.get("scene")
                if not isinstance(sc, dict):
                    sc = {}
                    self.pet["scene"] = sc
                if override in ("", "auto") or theme == "auto":
                    sc["theme_override"] = ""
                elif theme in SCENE_THEME_KEYS:
                    sc["theme_override"] = theme
            theme_now = self._scene_theme()
            label = SCENE_THEME_LABELS.get(theme_now, theme_now)
            text = str(evt.get("text") or f"场景变成「{label}」啦～")
            self.set_dialog("场景切换", text, f"现在是 {label}")
        elif action == "snowman":
            if isinstance(self.pet, dict):
                sc = self.pet.get("scene")
                if not isinstance(sc, dict):
                    sc = {}
                    self.pet["scene"] = sc
                sc["snowman"] = float(evt.get("ts") or time.time())
            self._trigger_scene_fx("snowman_build")
            self._spawn_anim("star", 8)
            text = str(evt.get("text") or "")
            if text:
                self.set_dialog("堆雪人", text, text[:40])
        elif action == "snowman_clear":
            if isinstance(self.pet, dict):
                sc = self.pet.get("scene")
                if not isinstance(sc, dict):
                    sc = {}
                    self.pet["scene"] = sc
                sc["snowman"] = 0.0
        elif action in ("snowball", "snowball_throw"):
            self._trigger_scene_fx("snowball_throw")
            self.cheer_until = now + 1.8
            text = str(evt.get("text") or "")
            if text:
                self.set_dialog("打雪仗", text, text[:40])
        elif action in ("snowball_recv", "snowball_hit"):
            self._trigger_scene_fx("snowball_hit")
            self._spawn_anim("star", 6)
        elif action in ("petals", "fireflies", "leaves", "butterflies", "play"):
            self._trigger_scene_fx("butterflies" if action == "play" else action)
            self._spawn_anim("star", 6)
            text = str(evt.get("text") or "")
            if text:
                self.set_dialog("场景互动", text, text[:40])

    def _handle_ai_scene_event(self, evt, action, now):
        """3.7 云端 AI 场景事件：绘制中 / 完成 / 失败回退 / 收起回本地季节主题。"""
        if not isinstance(self.pet, dict):
            return
        full = evt.get("scene") if isinstance(evt.get("scene"), dict) else None
        if full:
            self.pet["scene"] = dict(full)
            self._reset_ai_scene_cache()
        if action == "ai_generating":
            self._patch_scene_ai({
                "status": "generating", "active": False, "id": str(evt.get("id") or ""),
                "idea": str(evt.get("idea") or ""), "source": str(evt.get("source") or ""),
                "title": "", "caption": "", "path": "", "error": "", "expires_ts": 0.0,
            })
            text = str(evt.get("text") or "正在用云端 AI 画新场景…")
            self.set_dialog("AI 场景导演", text, "正在画新场景…")
            self.bubble = "正在画新场景…"
            self.bubble_until = now + 6.0
        elif action == "ai_scene":
            path = str(evt.get("path") or "")
            title = str(evt.get("title") or "AI 场景")
            caption = str(evt.get("caption") or "")
            try:
                ts = float(evt.get("ts") or time.time())
            except (TypeError, ValueError):
                ts = time.time()
            try:
                exp = float(evt.get("expires_ts") or (ts + 5400.0))
            except (TypeError, ValueError):
                exp = ts + 5400.0
            if exp <= time.time():
                exp = time.time() + 5400.0
            self._patch_scene_ai({
                "status": "ready", "active": True, "id": str(evt.get("id") or ""), "path": path,
                "title": title, "caption": caption, "ts": ts, "expires_ts": exp, "error": "",
                "source": str(evt.get("source") or ""), "director": str(evt.get("director") or "local"),
            })
            self._spawn_anim("star", 8)
            text = caption or f"「{title}」画好啦！"
            self.set_dialog(f"AI 场景 · {title}", text, caption[:40] if caption else title)
            self.bubble = (caption or f"「{title}」画好啦！")[:46]
            self.bubble_until = now + 5.5
        elif action == "ai_scene_error":
            err = str(evt.get("text") or "云端 AI 场景没画成")
            self._patch_scene_ai({"status": "error", "active": False, "path": "", "error": err, "expires_ts": 0.0})
            self._reset_ai_scene_cache()
            self.set_dialog("AI 场景没画成", f"{err[:100]}\n已自动回到本地季节画面，可以再试一次～", "这次没画成呢…")
            self.bubble = "这次没画成，先看本地季节场景吧～"
            self.bubble_until = now + 4.5
        elif action == "ai_scene_clear":
            self._patch_scene_ai({"status": "idle", "active": False, "path": "", "title": "", "caption": "", "expires_ts": 0.0})
            self._reset_ai_scene_cache()
            if not evt.get("silent"):
                text = str(evt.get("text") or "回到本地季节场景啦～")
                self.set_dialog("场景切换", text, "回到本地季节画面")

    def _apply_effect(self, effect, reply_text=""):
        if not isinstance(effect, dict):
            effect = {}
        anim = effect.get("anim") or ""
        if anim == "heart":
            self._spawn_anim("heart", 7)
        elif anim == "eat":
            self.chewing_until = time.monotonic() + 1.8
            self._spawn_anim("nut", 6)
        elif anim in ("star", "play"):
            self._spawn_anim("star", 9)
            self.cheer_until = time.monotonic() + 1.6
        elif anim == "gift":
            self._spawn_anim("nut", 10)
            self.cheer_until = time.monotonic() + 1.8
        elif anim in ("letter", "visit"):
            self._spawn_anim("letter", 6)
            self.cheer_until = time.monotonic() + 1.4
        else:
            self._spawn_anim("star", 5)
        if reply_text:
            self.set_dialog("松果灵宠", reply_text, reply_text)
            self._push_chat("pet", reply_text, title="松果灵宠")

    def _apply_care_snapshot(self, care):
        """照顾动作成功后立刻把返回的四维/等级/睡觉态回填到 self.pet，避免等下一轮 2 秒状态轮询才刷新（抽屉高亮与活力条即时同步）。"""
        if not isinstance(care, dict) or not care.get("ok"):
            return
        pet = self.pet if isinstance(self.pet, dict) else {}
        self.pet = pet
        for key in ("level", "satiety", "mood", "energy", "affection", "nuts"):
            if isinstance(care.get(key), (int, float)):
                pet[key] = care[key]
        action = str(care.get("action") or "")
        if action == "sleep":
            pet["resting"] = True
        elif action == "wake":
            pet["resting"] = False

    def _worker_call(self, label, fn, kind=None):
        if self.busy_op is not None:
            self.set_dialog("请稍等一下", f"我正在忙「{self.busy_label}」，马上就好～", "等我一下下嘛")
            return False
        self.busy_op = label
        self.busy_label = label
        self.busy_kind = kind
        self.busy_since = time.monotonic()
        self._active_fn = fn

        def _wrap():
            try:
                result = fn()
                self._inbox.put(("result", label, result, None))
            except Exception as exc:  # noqa: BLE001
                self._inbox.put(("result", label, None, exc))

        threading.Thread(target=_wrap, daemon=True).start()
        return True

    # ----------------------------------------------------------- poller
    def _start_poller(self):
        self._poller_thread = threading.Thread(target=self._poller_loop, daemon=True)
        self._poller_thread.start()

    def _poller_loop(self):
        first = True
        while not self._poller_stop.is_set():
            try:
                self.client.ensure_agent()
                st = self.client.pet_get(f"/pet/status?pid={os.getpid()}", timeout=3.0)
                if isinstance(st, dict) and st.get("ok") is False:
                    self._inbox.put(("pet_unsupported", str(st.get("error") or "pet_disabled")))
                else:
                    self._inbox.put(("status", st))
                    if not self._events_inited and st and st.get("ok"):
                        ev = self.client.pet_get(f"/pet/events?after=999999999&pid={os.getpid()}", timeout=2.0)
                        if isinstance(ev, dict) and "last_seq" in ev:
                            self.last_seq = int(ev["last_seq"] or 0)
                            self._events_inited = True
                            if ev.get("boot_id"):
                                self._boot_id = str(ev["boot_id"])
                    ev = self.client.pet_get(f"/pet/events?after={self.last_seq}&pid={os.getpid()}", timeout=3.0)
                    if isinstance(ev, dict) and ev.get("events") is not None:
                        if self._handle_events_pack(ev):
                            ev2 = self.client.pet_get(f"/pet/events?after=0&pid={os.getpid()}", timeout=3.0)
                            if isinstance(ev2, dict) and ev2.get("events") is not None:
                                self._handle_events_pack(ev2)
                                ev = ev2
                        self._inbox.put(("events", ev))
            except AppError as exc:
                msg = str(exc)
                self._inbox.put(("conn_error", msg))
            except Exception as exc:  # noqa: BLE001
                self._inbox.put(("conn_error", str(exc)[:120]))
            self._poller_stop.wait(0.8 if first else 2.0)
            first = False

    def _handle_events_pack(self, ev):
        """同步事件游标；若后台 Agent 重启（boot_id 变化或 last_seq 回退）则重置去重与游标并重拉。返回是否需重拉。"""
        if not isinstance(ev, dict):
            return False
        bid = str(ev.get("boot_id") or "")
        need_refetch = False
        if bid:
            if self._boot_id and bid != self._boot_id:
                self.seen_event_ids.clear()
                self.last_seq = 0
                need_refetch = True
            self._boot_id = bid
        if "last_seq" in ev:
            ls = max(0, int(ev.get("last_seq") or 0))
            if ls < int(self.last_seq or 0):
                self.seen_event_ids.clear()
                self.last_seq = 0
                need_refetch = True
            if not need_refetch:
                self.last_seq = ls
        return need_refetch

    def _process_item(self, item):
        kind = item[0]
        if kind == "status":
            st = item[1]
            if isinstance(st, dict) and st.get("ok") and isinstance(st.get("pet"), dict):
                self.pet = st["pet"]
                self.bridge = st.get("bridge") or {}
                self.ai_info = st.get("ai") or {}
                self.remote_info = st.get("remote") or {}
                self.connected = True
                self.status_error = ""
                if isinstance(st.get("pending"), list):
                    self.pending = st["pending"]
                peers = self.bridge.get("peers") or []
                if peers and self.target_peer not in peers:
                    self.target_peer = str(peers[0])
                self._apply_history(st.get("history"))
        elif kind == "pet_unsupported":
            self.connected = False
            self.set_dialog("后台需要更新", "板端常驻 Agent 还没有加载宠物模块。请在电脑运行 dbridge deploy 后重试。")
        elif kind == "events":
            ev_pack = item[1]
            for evt in ev_pack.get("events") or []:
                self._handle_event(evt)
            pend = ev_pack.get("pending")
            if isinstance(pend, list):
                self.pending = pend
        elif kind == "conn_error":
            self.connected = False
            self.status_error = item[1]
            if self.title in ("松果灵宠", "正在连接本机 Agent") or not self.pet:
                self.set_dialog("正在连接本机 Agent", "正在唤醒常驻后台…若长时间未好，请检查是否已完成 dbridge deploy。")
        elif kind == "result":
            _, label, result, err = item
            if self.busy_op == label:
                self.busy_op = None
                self.busy_label = ""
                self.busy_kind = None
            self._handle_result(label, result, err)
            # 打开远端配置抽屉时若上一操作仍在忙，等它结束后自动补发一次二维码生成请求
            if (self._remote_auto_pending and self.busy_op is None
                    and isinstance(self.sheet, dict) and self.sheet.get("kind") == "remote"):
                remote = self.remote_info or {}
                if not (remote.get("configured") or remote.get("server")):
                    self._remote_begin_setup()
                else:
                    self._remote_auto_pending = False

    def _handle_reply_message(self, text, mode="agent", message_id="", title=None):
        text = str(text or "").strip()
        if not text or self.stop:
            return
        if message_id:
            if message_id in self.seen_msg_ids:
                return
            self.seen_msg_ids.add(message_id)
            if len(self.seen_msg_ids) > 200:
                self.seen_msg_ids = set(list(self.seen_msg_ids)[-100:])
        use_title = title
        if use_title is None:
            use_title = "松果灵宠" if mode in ("agent", "local_reflex", "local_fallback", "agent_steps_limit", "reflex") else ("等你确认" if mode == "pending_confirm" else "松果灵宠")
        if self.bubble == "思考中…":
            # 回复到了：把「思考中…」占位气泡换成真实回复，避免它挂到 30 秒超时才消失
            self.bubble = ""
            self.bubble_until = 0.0
        self.set_dialog(use_title, text, text[:40] if not self.bubble else None)
        self._push_chat("pet", text, title=str(use_title))

    def _handle_event(self, evt):
        if not isinstance(evt, dict):
            return
        seq = int(evt.get("seq") or 0)
        if seq and seq in self.seen_event_ids:
            return
        if seq:
            self.seen_event_ids.add(seq)
            if len(self.seen_event_ids) > 600:
                self.seen_event_ids = set(sorted(self.seen_event_ids)[-300:])
        et = evt.get("type")
        if et == "growth":
            gkind = str(evt.get("kind") or "")
            if gkind == "level_up" or (gkind != "badge" and evt.get("leveled_up")):
                new_st = evt.get("new_stage")
                self._spawn_anim("star", 14)
                self.cheer_until = time.monotonic() + 2.5
                txt = f"哇！我升级到了 Lv.{evt.get('level')}！"
                if new_st:
                    txt += f"进化成了「{new_st}」形态！快看看我的新样子～"
                else:
                    txt += "离更强的自己更进一步，谢谢主人陪我长大！"
                self.set_dialog("升级进化啦！", txt, "我升级啦！")
            elif gkind == "badge":
                self._spawn_anim("star", 10)
                self.set_dialog("解锁新徽章", f"恭喜获得徽章「{evt.get('badge') or ''}」：{evt.get('text') or ''}", "拿到新徽章！")
            elif gkind == "wake":
                self.bubble = str(evt.get("text") or "睡醒啦，满血复活！")[:48]
                self.bubble_until = time.monotonic() + 5.0
        elif et == "reply":
            self._handle_reply_message(
                evt.get("reply"), mode=str(evt.get("mode") or "agent"),
                message_id=str(evt.get("message_id") or ""),
            )
        elif et == "pending_confirm":
            cid = str(evt.get("confirm_id") or "")
            if cid and cid not in {str(p.get("confirm_id") or "") for p in self.pending}:
                item = {k: evt.get(k) for k in ("confirm_id", "title", "summary", "risk", "expires_in", "photo_path")}
                self.pending = list(self.pending) + [item]
        elif et == "confirm_result":
            cid = str(evt.get("confirm_id") or "")
            if cid:
                self.pending = [p for p in self.pending if str(p.get("confirm_id") or "") != cid]
        elif et == "social_recv":
            effect = evt.get("effect") or {}
            self._apply_effect(effect, str(evt.get("reply") or "收到好友的问候啦～"))
            title_map = {"visit": "好友来串门", "play": "隔空一起玩耍", "gift": "收到好友礼物", "message": "收到悄悄话", "praise": "被好友夸夸"}
            self.title = f"{title_map.get(evt.get('kind'), '好友互动')} · {str(evt.get('from_pet') or '')[:10]}"
            self.bubble = str(evt.get("reply") or "")[:48]
            self.bubble_until = time.monotonic() + 5.5
            # 3.6 联机打雪仗：对端发来 play 且文本含「雪仗」→ 本机宠物被雪球击中特效；对端发 text 含「堆雪人」→ 同步雪人
            recv_text = str(evt.get("text") or evt.get("reply") or "")
            if evt.get("kind") == "play" and "雪仗" in recv_text:
                self._trigger_scene_fx("snowball_hit")
                self._spawn_anim("star", 6)
            elif "雪人" in recv_text and "拆" not in recv_text:
                sc = self.pet.setdefault("scene", {}) if isinstance(self.pet, dict) else None
                if isinstance(sc, dict):
                    sc["snowman"] = time.time()
                self._trigger_scene_fx("snowman_build")
        elif et == "scene":
            self._handle_scene_event(evt)
        elif et == "bubble":
            if time.monotonic() > self.bubble_until:
                self.bubble = str(evt.get("text") or "")[:48]
                self.bubble_until = time.monotonic() + 4.0
        elif et == "life":
            act = str(evt.get("act") or "")
            face = str(evt.get("face") or "")
            dur = 7.0 if act in ("stroll", "stretch") else 5.0
            self.life = {
                "act": act, "face": _SCENE_ALIASES.get(face, face),
                "until": time.monotonic() + dur, "reason": str(evt.get("reason") or ""),
            }
            if act in ("stretch", "look"):
                self._spawn_anim("star", 3)
            elif act in ("stroll", "hum"):
                self._spawn_anim("spark", 4)
            elif act in ("beg", "miss"):
                self._spawn_anim("heart", 3)
            if not evt.get("silent"):
                self.say(str(evt.get("text") or ""), 5.0)
        elif et == "diary_written":
            text = str(evt.get("text") or "").strip()
            if text:
                self.set_dialog("今日份日记", text, "我把今天记下来啦")
                self._push_chat("pet", text, title="📔 日记")
        elif et == "tool_start":
            tool = str(evt.get("tool") or "")
            summary = str(evt.get("args_summary") or "")
            self.title = f"正在用本领：{tool}"
            self.bubble = ("动手干活：" + summary)[:46] if summary else "让我看看…"
            self.bubble_until = time.monotonic() + 4.0
        elif et == "photo_ready":
            self._handle_photo_ready_event(evt.get("path"))
        elif et == "peer_photo":
            path = str(evt.get("path") or "")
            if self._handle_photo_ready_event(path):
                peer = str(evt.get("peer") or "对端")
                self.set_dialog("来自朋友的照片", f"{peer} 的小伙伴分享了一张它那边的照片给你看！（未上传云端）", "快看对端的照片！")
        elif et == "reminder":
            reply = str(evt.get("reply") or evt.get("title") or "定时提醒").strip()
            self.set_dialog("⏰ 定时提醒", reply, reply[:40])
            self._push_chat("pet", reply, title="⏰ 定时提醒")
            self._spawn_anim("star", 6)
        elif et == "play_pcm":
            pcm_path = str(evt.get("pcm_path") or "")
            rate = int(evt.get("rate") or 48000)
            channels = int(evt.get("channels") or 1)
            self._play_pcm_async(pcm_path, rate, channels)
        elif et == "switch_app":
            target = str(evt.get("app_id") or "").strip()
            if target in ("device_bridge", "bridge"):
                self.switch_view("bridge")   # 3.0：设备桥已并入本应用
            elif target and target != "pineapet":
                self.request_switch(target)
        elif et == "back_to_home":
            self.stop = True
        elif et == "tool_changed":
            if self.busy_op is None:
                self._bg_get("tool_list", "刷新工具")
        elif et == "ai_config_changed":
            ai = dict(self.ai_info or {})
            configured = bool(evt.get("configured"))
            ai.update({
                "configured": configured,
                "enabled": True if configured else ai.get("enabled", True),
                "model": str(evt.get("model") or ai.get("model") or ""),
                "endpoint": str(evt.get("endpoint") or ai.get("endpoint") or ""),
                "note": "" if configured else "尚未配置个人 API Key",
            })
            self.ai_info = ai
            self._ai_setup = None
            if configured:
                model_name = ai.get("model") or "AI 模型"
                self.set_dialog("云端模型已连接", f"已切换到「{model_name}」，现在可以自然对话、看图识物和调用工具啦。", "我变聪明啦！")
                self._push_chat("pet", f"云端模型已连接：{model_name}，保存后已立刻生效。", title="AI 设置")
        elif et == "remote_changed":
            snap = evt.get("remote") if isinstance(evt.get("remote"), dict) else None
            if snap:
                self.remote_info = dict(snap)
            if snap and snap.get("configured") and snap.get("registered"):
                # 仅已注册成功的事件才收掉二维码；旧清除事件不能误杀之后新生成的会话
                self._remote_setup = None
            if snap and snap.get("registered"):
                server_short = re.sub(r"^https?://", "", str(snap.get("server") or ""), flags=re.I)
                self._push_chat(
                    "pet",
                    f"已连接到远端服务器：{server_short}（{snap.get('device_name') or snap.get('device_id')}）。",
                    title="远端配置",
                )

    def _tool_output_text(self, result):
        """把工具返回的 stdout/stderr 整理成给人看的正文（优先真实输出，不用截断的 reply）。"""
        if not isinstance(result, dict):
            return ""
        out = str(result.get("stdout") or "").strip()
        err = str(result.get("stderr") or "").strip()
        if out and err:
            return out + "\n\n[stderr]\n" + err
        return out or err or str(result.get("reply") or result.get("error") or "")

    def _handle_tool_result(self, label, result, err):
        """3.8 工具页操作结果：写进工具页结果浮层，同时在对话/气泡留档，不再静默无反馈。"""
        running = self._tool_running if isinstance(self._tool_running, dict) else None
        running_name = str((running or {}).get("name") or "")
        started = float((running or {}).get("since") or 0.0)
        now = time.monotonic()
        elapsed = max(0.0, now - started) if started else 0.0
        if err is not None:
            if label == "运行工具":
                self._tool_running = None
            msg = str(getattr(err, "args", [err])[0] if getattr(err, "args", None) else err)
            msg = msg or f"执行失败：{type(err).__name__}"
            self.tool_result = {"title": f"{label}没成功", "ok": False, "text": msg[:600], "meta": "", "ts": now}
            self.set_dialog("工具没办成", msg[:140])
            return
        if not isinstance(result, dict):
            return
        self._apply_refresh(result)
        pend = result.get("pending")
        if isinstance(pend, list):
            self.pending = pend
        reply = str(result.get("reply") or result.get("text") or "")
        if label == "运行工具":
            tool_name = str(result.get("tool") or running_name or "工具")
            if result.get("status") == "needs_confirmation" or pend:
                # 保留 _tool_running：等屏幕确认/取消后把真正执行结果回填到工具页
                self.tool_result = {
                    "title": "等待确认",
                    "ok": True,
                    "text": reply or "这个工具需要你在弹窗里点「确认执行」后才会运行。",
                    "meta": "",
                    "ts": now,
                }
            else:
                self._tool_running = None
                ok = bool(result.get("ok"))
                if result.get("timed_out"):
                    title = f"运行超时 · {tool_name}"
                    ok = False
                else:
                    title = f"{'运行完成' if ok else '运行失败'} · {tool_name}"
                parts = []
                if result.get("exit_code") is not None:
                    parts.append(f"退出码 {result.get('exit_code')}")
                if elapsed > 0:
                    parts.append(f"{elapsed:.1f}s")
                self.tool_result = {
                    "title": title,
                    "ok": ok,
                    "text": (self._tool_output_text(result) or reply or "命令执行完成，没有输出。")[:900],
                    "meta": " · ".join(parts),
                    "ts": now,
                }
        elif label == "添加工具":
            ok = bool(result.get("ok"))
            self.tool_result = {
                "title": "已添加工具" if ok else "添加工具失败",
                "ok": ok,
                "text": (reply or ("已添加到工具页，点卡片就能运行。" if ok else "没有添加成功，请重试。"))[:600],
                "meta": "", "ts": now,
            }
        else:
            ok = bool(result.get("ok"))
            self.tool_result = {
                "title": "已删除工具" if ok else "删除工具失败",
                "ok": ok,
                "text": (reply or ("已从工具页移除。" if ok else "没有删除成功，请重试。"))[:600],
                "meta": "", "ts": now,
            }
        if reply:
            self._handle_reply_message(
                reply, mode=str(result.get("mode") or "agent"),
                message_id=str(result.get("message_id") or ""), title=label,
            )

    def _handle_result(self, label, result, err):
        if label.startswith("桥·"):
            self._handle_bridge_result(label, result, err)
            return
        if label in ("看日记", "看成就", "看周报", "写日记", "导出数据", "AI自检"):
            self._handle_growth_result(label, result, err)
            return
        if label in ("AI配对", "清除AI Key", "取消AI配对"):
            self._handle_ai_result(label, result, err)
            return
        if label in ("远端配置码", "清除远端配置", "取消远端配置码"):
            self._handle_remote_result(label, result, err)
            return
        if label in ("能力配置码", "取消能力配置码"):
            self._handle_ext_setup_result(label, result, err)
            return
        if label in ("运行工具", "添加工具", "删除工具"):
            self._handle_tool_result(label, result, err)
            return
        if label == "取消确认" and self._tool_running:
            self._tool_running = None
            self.tool_result = {"title": "已取消运行", "ok": True, "text": "好哒，这个工具没有执行。", "meta": "", "ts": time.monotonic()}
        if label in ("刷新工具", "刷新定时"):
            if err is None and isinstance(result, dict):
                self._apply_refresh(result)
            return
        if err is not None:
            self._pending_play_scene = ""
            if self._tool_running and label == "确认执行":
                msg0 = str(getattr(err, "args", [err])[0] if getattr(err, "args", None) else err)
                self.tool_result = {"title": "运行没成功", "ok": False, "text": (msg0 or f"执行失败：{type(err).__name__}")[:600], "meta": "", "ts": time.monotonic()}
                self._tool_running = None
            msg = str(getattr(err, "args", [err])[0] if getattr(err, "args", None) else err)
            self.set_dialog("没办成", msg[:140] if msg else f"执行失败：{type(err).__name__}")
            return
        if not isinstance(result, dict):
            return
        self._apply_refresh(result)
        if isinstance(result.get("scene"), dict) and isinstance(self.pet, dict):
            self.pet["scene"] = dict(result["scene"])

        if label == "语音朗读":
            audio = result.get("audio") or {}
            pcm = audio.get("pcm_path")
            if pcm:
                self._play_pcm_async(str(pcm), int(audio.get("rate") or 48000), int(audio.get("channels") or 1))
            return

        pend = result.get("pending")
        if isinstance(pend, list):
            self.pending = pend
        # 危险工具在屏幕确认后：把真正的执行输出也回填到工具页浮层，避免确认完看不到结果
        if label == "确认执行" and self._tool_running:
            inner = result.get("result") if isinstance(result.get("result"), dict) else result
            tool_name = str(inner.get("tool") or self._tool_running.get("name") or "工具")
            ok = bool(inner.get("ok", result.get("ok", True)))
            self.tool_result = {
                "title": f"{'运行完成' if ok else '运行失败'} · {tool_name}",
                "ok": ok,
                "text": (self._tool_output_text(inner) or str(result.get("reply") or "命令执行完成。"))[:900],
                "meta": (f"退出码 {inner.get('exit_code')}" if inner.get("exit_code") is not None else ""),
                "ts": time.monotonic(),
            }
            self._tool_running = None
        if label == "已读好友消息":
            if isinstance(result.get("pet"), dict):
                self.pet = result["pet"]
            return
        if label == "改名字" and result.get("name") and isinstance(self.pet, dict):
            self.pet["name"] = str(result["name"])
        reply = result.get("reply") or result.get("text")
        if isinstance(result.get("care"), dict):
            care = result["care"] or {}
            self._apply_care_snapshot(care)
            self._apply_effect(care.get("effect"), reply or care.get("text") or "好耶～")
            if care.get("leveled_up"):
                self._spawn_anim("star", 12)
            if care.get("ok") and care.get("action") == "play":
                scene_action = str(getattr(self, "_pending_play_scene", "") or "")
                self._pending_play_scene = ""
                if scene_action:
                    self._on_play_scene_success(scene_action)
            else:
                self._pending_play_scene = ""
            return
        if label == "拍照" and result.get("photo"):
            photo = result["photo"] or {}
            if photo.get("path") and photo.get("ok", True) is not False:
                self._load_preview(str(photo["path"]))
                if self.preview_img is not None:
                    txt = str(reply or "拍好啦！照片只保存在本机，未上传云端。")
                    self.set_dialog("本机照片", txt, "咔擦！拍好啦～")
                    self._push_chat("pet", txt, title="本机照片")
                    return
        if reply:
            self._handle_reply_message(
                str(reply), mode=str(result.get("mode") or "agent"),
                message_id=str(result.get("message_id") or ""), title=None if result.get("mode") else label,
            )
        if result.get("leveled_up"):
            self._spawn_anim("star", 14)
            self.cheer_until = time.monotonic() + 2.4

    def _handle_photo_ready_event(self, path):
        """事件流里的 photo_ready 晚到/重复时不把用户刚关闭的预览重新弹出来。"""
        path = str(path or "")
        if not path:
            return False
        now = time.monotonic()
        stale = [k for k, ts in self._photo_seen.items() if now - ts > 60.0]
        for k in stale:
            self._photo_seen.pop(k, None)
        ts = self._photo_seen.get(path)
        if ts is not None and now - ts < 15.0:
            return False
        self._photo_seen[path] = now
        self._load_preview(path)
        return True

    def _load_preview(self, path):
        if not path or M_IMG is None:
            return
        now = time.monotonic()
        self._photo_seen[path] = now
        if self.preview_img is not None and self.preview_path == path:
            self.preview_until = now + 30.0
            return
        try:
            img = M_IMG.load(path)
            if img is None:
                return
            w, h = int(img.width()), int(img.height())
            tw, th = 560, 170
            ratio = min(tw / float(max(1, w)), th / float(max(1, h)))
            nw, nh = max(1, int(w * ratio)), max(1, int(h * ratio))
            resized = img.resize(nw, nh)
            self.preview_img = resized if resized is not None else img
        except Exception:
            self.preview_img = None
        self.preview_path = path
        self.preview_until = time.monotonic() + 30.0

    # ------------------------------------------------- 2.0 视图/对话/画面/工具/定时
    def _push_chat(self, role, text, title=""):
        text = str(text or "").strip()
        if not text:
            return
        msgs = self.chat_messages
        msgs.append({
            "role": "user" if role == "user" else "pet",
            "text": text[:600],
            "ts": time.time(),
            "title": str(title or "")[:16],
        })
        if len(msgs) > 80:
            del msgs[: len(msgs) - 80]
        self._chat_layout_key = None
        if role == "user" or self.view == "chat":
            self.chat_scroll = 0

    def _apply_history(self, hist):
        """首次拿到后台对话历史时回填气泡流（之后由事件/结果增量维护）。"""
        if self._history_loaded or not isinstance(hist, list):
            return
        self._history_loaded = True
        if self.chat_messages:
            return
        msgs = []
        for h in hist[-16:]:
            if not isinstance(h, dict):
                continue
            content = str(h.get("content") or "").strip()
            if not content:
                continue
            msgs.append({
                "role": "user" if h.get("role") == "user" else "pet",
                "text": content[:600],
                "ts": float(h.get("ts") or 0),
                "title": "",
            })
        if msgs:
            self.chat_messages = msgs
            self._chat_layout_key = None
            self.chat_scroll = 0

    def _apply_refresh(self, result):
        if not isinstance(result, dict):
            return
        if isinstance(result.get("builtin"), list):
            self.builtin_tools = result["builtin"]
        if isinstance(result.get("tools"), list):
            self.pet["custom_tools"] = result["tools"]
        if isinstance(result.get("external_tools"), list):
            self.external_tools = result["external_tools"]
        if isinstance(result.get("external_servers"), list):
            self.external_servers = result["external_servers"]
        if isinstance(result.get("schedules"), list):
            self.pet["schedules"] = result["schedules"]

    def _last_pet_text(self):
        for m in reversed(self.chat_messages):
            if m.get("role") == "pet" and str(m.get("text") or "").strip():
                return str(m["text"]).strip()
        return (self.last_spoken_text or self.reply or "").strip()

    def _chat_layout(self):
        msgs = self.chat_messages
        key = (id(msgs), len(msgs))
        if self._chat_layout_key == key and self._chat_layout_val is not None:
            return self._chat_layout_val
        items = []
        y = 0
        for m in msgs:
            lines = wrap_lines(str(m.get("text") or ""), 360, font="pet14", max_lines=8)
            tw = max((text_width(ln, "pet14") for ln in lines), default=40)
            bw = max(96, min(400, int(tw) + 24))
            bh = 24 + 19 * len(lines) + 8
            items.append({
                "role": "user" if m.get("role") == "user" else "pet",
                "lines": lines, "w": bw, "h": bh, "y": y,
                "ts": float(m.get("ts") or 0), "title": str(m.get("title") or ""),
            })
            y += bh + 8
        total = max(0, y - 8)
        self._chat_layout_key = key
        self._chat_layout_val = (items, total)
        return items, total

    def _chat_max_scroll(self):
        _items, total = self._chat_layout()
        visible = int(RECTS["chat_panel"][3]) - 16
        return max(0, total - visible)

    @staticmethod
    def _page_start(total, size, page):
        pages = max(1, (int(total) + size - 1) // size)
        page = max(0, min(int(page or 0), pages - 1))
        return page * size

    def _bg_get(self, op, label):
        """静默后台刷新（不占 busy_op，不打断用户操作）。"""
        def _run():
            try:
                res = self.client.pet_action({"op": op, "ui_pid": os.getpid()}, timeout=8.0)
                self._inbox.put(("result", label, res, None))
            except Exception as exc:  # noqa: BLE001
                self._inbox.put(("result", label, None, exc))
        threading.Thread(target=_run, daemon=True).start()

    # ------------------------------------------------- 3.1 底部操作抽屉（弹窗）
    def _sheet_base_model(self, kind, title, subtitle, panel, rows=None, tiles=None):
        px, py, pw, ph = panel
        return {
            "kind": kind, "title": title, "subtitle": subtitle, "panel": panel,
            "close": (px + pw - 54, py + 14, 44, 36),
            "rows": rows or [], "tiles": tiles or [],
            "accent": SHEET_ACCENTS.get(kind, "mint"),
        }

    def _sheet_rows_model(self, kind, title, subtitle, specs, extra=None):
        n = len(specs)
        extra_h = int((extra or {}).get("height") or 0)
        rows_h = n * SHEET_ROW_H + max(0, n - 1) * SHEET_ROW_GAP
        h = SHEET_HEADER_H + rows_h + ((extra_h + 10) if extra_h else 0) + SHEET_PAD_BOTTOM
        panel = sheet_panel_rect(h)
        rects = sheet_row_rects(panel[1], n)
        rows = []
        for sp, r in zip(specs, rects):
            item = dict(sp)
            item["rect"] = r
            rows.append(item)
        model = self._sheet_base_model(kind, title, subtitle, panel, rows=rows)
        if extra_h:
            ex, ey = SHEET_X + 16, panel[1] + SHEET_HEADER_H + rows_h + 10
            model["extra"] = dict(extra or {}, rect=(ex, ey, SHEET_W - 32, extra_h))
        return model

    def _sheet_skill_list(self):
        """把 pet.skills 规整成 [(显示名, 等级), ...]，按固定顺序最多 6 项，供训练抽屉与档案抽屉展示。"""
        skills = (self.pet or {}).get("skills") or {}
        order = ("shell", "file", "vision", "voice", "social", "gpio")
        out = []
        if isinstance(skills, dict):
            for key in order:
                item = skills.get(key)
                if isinstance(item, dict):
                    out.append((str(item.get("label") or key)[:2], int(item.get("lv") or 1)))
            for key, item in skills.items():
                if key not in order and isinstance(item, dict):
                    out.append((str(item.get("label") or key)[:2], int(item.get("lv") or 1)))
        return out[:6]

    def _sheet_model(self, kind):
        """构建底部操作抽屉的布局与内容模型：渲染与触摸共用，全部基于当前 self.pet 快照动态生成。"""
        kind = str(kind or "")
        if kind not in SHEET_KINDS:
            return None
        pet = self.pet or {}
        satiety = int(pet.get("satiety") or 0)
        mood = int(pet.get("mood") or 0)
        energy = int(pet.get("energy") or 0)
        nuts = int(pet.get("nuts") or 0)
        resting = bool(pet.get("resting"))
        unread = int(pet.get("unread") or 0)
        peer = self._peer_id()
        link_ok = bool((self.bridge or {}).get("link_online"))

        def row(rid, title, desc, icon, accent, tag="", tone="dim", primary=False):
            return {"id": rid, "title": title, "desc": desc, "icon": icon, "accent": accent,
                    "tag": tag, "tone": tone, "primary": bool(primary)}

        if kind == "feed":
            specs = [
                row("feed_nut", "松子", "饱食 +22 · 心情 +5 · 免费，25 秒冷却", "feed", "amber", "免费", "ok", primary=satiety < 96),
                row("feed_cake", "蜂蜜蛋糕", "饱食 +40 · 心情 +12 · 亲密 +3", "cake", "pink",
                    "8 松果币" if nuts >= 8 else "松果币不足", "ok" if nuts >= 8 else "warn"),
            ]
            sub = f"饱食 {satiety}/100 · 松果币 {nuts} 枚" + (" · 肚子已经圆滚滚啦" if satiety >= 96 else "")
            return self._sheet_rows_model(kind, "喂食", sub, specs)

        if kind == "play":
            theme = self._scene_theme()
            season = theme.split("_", 1)[0]
            sinfo = self._season_play_info()
            winter = season == "winter"
            peer_title = "打雪仗 · 联机" if winter else "找对端小伙伴玩"
            peer_desc = f"和对端 {peer} 隔空打雪仗，双方都开心" if winter else f"跨板玩耍 · 对端 {peer}"
            peer_tag = ("冬季限定" if winter else "跨板") if link_ok else "对端离线"
            specs = [
                row("play_pat", "贴贴 · 摸摸头", "心情 +5 · 亲密 +3 · 不耗精力", "heart", "pink", "免费", "ok"),
                row("play_local", sinfo["title"], sinfo["desc"], sinfo["icon"], "green", sinfo["tag"], "ok",
                    primary=energy >= 12 and satiety >= 10),
                row("play_peer", peer_title, peer_desc, "social", "orange",
                    peer_tag, "ok" if link_ok else "warn"),
            ]
            sub = f"心情 {mood} · 精力 {energy} · 场景 {SCENE_THEME_LABELS.get(theme, theme)}"
            return self._sheet_rows_model(kind, "玩耍", sub, specs)

        if kind == "train":
            specs = [
                row("train_start", "开始特训", "轮换一项本领 +12 熟练度 · 精力 -12 · 松果币 +2", "train", "purple",
                    "精力 -12", "ok" if energy >= 15 else "warn", primary=energy >= 15),
                row("train_delegate", "让对端陪练出题", f"委派对端 {peer} 出一道训练题并给我鼓励", "delegate", "sky",
                    "跨板" if link_ok else "对端离线", "ok" if link_ok else "warn"),
            ]
            sub = f"精力 {energy} · 每次特训消耗 12 精力"
            return self._sheet_rows_model(kind, "训练", sub, specs, extra={"height": 44})

        if kind == "sleep":
            specs = [
                row("sleep_go", "盖被子睡觉", "进入睡眠 · 精力慢慢恢复，醒来更精神", "moon", "sky",
                    "正在睡" if resting else "哄睡", "dim" if resting else "ok", primary=not resting),
                row("wake_up", "叫醒果仔", "伸个懒腰起床 · 心情 +4", "sun", "amber",
                    "醒着呢" if not resting else "叫醒", "dim" if not resting else "ok", primary=resting),
            ]
            sub = f"精力 {energy}/100 · " + ("正在呼呼大睡 Zzz" if resting else "精神还不错，也可以睡一会儿")
            return self._sheet_rows_model(kind, "睡觉", sub, specs)

        if kind == "social":
            gift_ok = nuts >= 10
            specs = [
                row("social_visit", "去串门", f"带果仔去对端 {peer} 家看看小伙伴在干嘛", "social", "orange", "visit", "ok"),
                row("social_play", "一起玩", "隔空邀请对端一起玩，两边都开心", "play", "green", "play", "ok"),
                row("social_gift", "送松果礼", "送出 10 枚松果币表达心意", "gift", "pink",
                    "10 松果币" if gift_ok else "松果币不足", "ok" if gift_ok else "warn"),
                row("social_praise", "夸夸对端", "送上一句真诚的夸奖", "heart", "amber", "praise", "ok"),
            ]
            sub = f"对端 {peer} · 松果币 {nuts} 枚 · 传话请说「给对端传话：…」"
            return self._sheet_rows_model(kind, "串门社交", sub, specs)

        if kind == "delegate":
            specs = [
                row("del_status", "问问对端在干嘛", "让对端灵宠用一句话介绍它现在的状态和心情", "delegate", "sky", "轻任务", "ok"),
                row("del_joke", "让对端讲个笑话", "对端灵宠讲一个简短的笑话", "play", "amber", "轻任务", "ok"),
                row("del_cheer", "求一句鼓励", "让对端夸夸你，给今天加加油", "heart", "pink", "轻任务", "ok"),
            ]
            sub = f"委派给对端 {peer} · 仅白名单只读工具 · 写操作默认拒绝"
            return self._sheet_rows_model(kind, "委派对端", sub, specs)

        if kind == "more":
            ai = self.ai_info or {}
            ai_ok = bool(ai.get("configured"))
            ai_setup = self._ai_setup if isinstance(self._ai_setup, dict) else None
            ai_active = bool(ai_setup and ai_setup.get("active") and float(ai_setup.get("deadline") or 0) > time.monotonic())
            ai_tag = "待扫码" if ai_active else ("云端已连" if ai_ok else "本地规则")
            remote = self.remote_info or {}
            remote_cfg = bool(remote.get("configured") or remote.get("server"))
            remote_online = bool(remote.get("online"))
            remote_setup = self._remote_setup if isinstance(self._remote_setup, dict) else None
            remote_active = bool(
                remote_setup and remote_setup.get("active") and float(remote_setup.get("deadline") or 0) > time.monotonic()
            )
            remote_tag = "待扫码" if remote_active else ("已注册" if remote_online else ("重试中" if remote_cfg else "未配置"))
            rows = [
                row("t_call", "AI 通话", "实时语音对话 · 能打断 · 边聊边动手", "call", "mint",
                    "已配置" if ai_ok else "本地规则", "ok" if ai_ok else "warn", primary=ai_ok),
                row("t_ai", "AI 设置", "云端模型 Key 扫码配对 · 仅存本板", "ai", "mint",
                    ai_tag, "ok" if ai_ok or ai_active else "warn", primary=not ai_ok),
                row("t_remote", "远端配置", "远端域名/IP · 设备 ID 与名称服务器端唯一", "remote", "sky",
                    remote_tag, "ok" if remote_online or remote_active else "warn", primary=False),
            ]
            scene_ai = self._scene_ai()
            if self._ai_scene_active():
                ai_scene_desc = "展示中 · 换一张"
            elif str(scene_ai.get("status") or "") == "generating":
                ai_scene_desc = "云端绘制中…"
            elif str(scene_ai.get("status") or "") == "error":
                ai_scene_desc = "上次失败 · 重试"
            else:
                ai_scene_desc = "云端导演画面"
            tiles = [
                {"id": "t_photo", "title": "拍照", "desc": "本机拍一张", "icon": "photo", "accent": "sky"},
                {"id": "t_vision", "title": "识图", "desc": "云端看图", "icon": "vision", "accent": "mint"},
                {"id": "t_social", "title": "串门社交", "desc": "串门 · 送礼", "icon": "social", "accent": "orange"},
                {"id": "t_inbox", "title": "好友来信", "desc": f"未读 {unread} 条" if unread > 0 else "暂无未读", "icon": "mail", "accent": "amber"},
                {"id": "t_delegate", "title": "委派对端", "desc": "让对端帮忙", "icon": "delegate", "accent": "purple"},
                {"id": "t_aiscene", "title": "AI 场景", "desc": ai_scene_desc, "icon": "ai", "accent": "purple"},
                {"id": "t_speak", "title": "朗读", "desc": "念最近一句", "icon": "speak", "accent": "mint"},
                {"id": "t_exit", "title": "退出应用", "desc": "回到桌面", "icon": "exit", "accent": "red"},
            ]
            rows_h = len(rows) * SHEET_ROW_H + max(0, len(rows) - 1) * SHEET_ROW_GAP
            tile_cols = 4
            tile_rows = (len(tiles) + tile_cols - 1) // tile_cols
            h = SHEET_HEADER_H + rows_h + tile_rows * SHEET_TILE_H + max(0, tile_rows - 1) * SHEET_TILE_GAP + SHEET_PAD_BOTTOM
            panel = sheet_panel_rect(h)
            for item, rect in zip(rows, sheet_row_rects(panel[1], len(rows))):
                item["rect"] = rect
            tile_start_y = panel[1] + SHEET_HEADER_H + rows_h
            for tile, rect in zip(tiles, sheet_tile_rects(tile_start_y - SHEET_HEADER_H, len(tiles), cols=tile_cols)):
                tile["rect"] = rect
            return self._sheet_base_model(kind, "更多操作", "AI 通话、AI 场景、远端配置、拍照、识图、社交、委派、来信和 AI 设置都在这里；退出应用也在这里", panel, rows=rows, tiles=tiles)

        if kind == "aiscene":
            ai_state = self._scene_ai()
            ai = self.ai_info or {}
            configured = bool(ai.get("configured"))
            image_model = str(ai.get("image_model") or "")
            ready = configured and bool(image_model)
            status = str(ai_state.get("status") or "idle")
            active = self._ai_scene_active()
            try:
                remaining = int(ai_state.get("remaining") if ai_state.get("remaining") is not None else 10)
            except (TypeError, ValueError):
                remaining = 10
            try:
                daily_cap = int(ai_state.get("daily_cap") or 10)
            except (TypeError, ValueError):
                daily_cap = 10
            if not configured:
                sub = "先在「AI 设置」配置个人 API Key，才能使用云端 AI 场景"
            elif not image_model:
                sub = "已连接对话模型，但还没填生图模型 · 去 AI 设置补上即可"
            elif status == "generating":
                sub = f"云端导演正在画「{str(ai_state.get('idea') or '新场景')[:12]}」… 今日剩余 {remaining} 次"
            elif active:
                mins = max(1, int(ai_state.get("remaining_s") or 0) // 60)
                sub = f"展示中「{str(ai_state.get('title') or 'AI 场景')[:12]}」· 约 {mins} 分钟后回本地季节 · 还剩 {remaining} 次"
            elif status == "error" and ai_state.get("error"):
                sub = f"上次失败：{str(ai_state.get('error'))[:24]} · 今日还剩 {remaining}/{daily_cap} 次"
            else:
                sub = f"选个灵感或即兴一张 · 云端导演实时生成整幅场景 · 今日还剩 {remaining}/{daily_cap} 次"
            specs = []
            if not ready:
                specs.append(row("aiscene_ai_settings", "去 AI 设置", "配置 API Key 与生图模型（如 seedream-3.0 / gpt-image-1）", "ai", "mint",
                                 "未配置" if not configured else "缺生图模型", "warn", primary=True))
                specs.append(row("aiscene_close", "先不用 AI 场景", "继续使用本地四季动态场景", "info", "sky", "返回", "dim"))
            else:
                if status == "generating":
                    specs.append(row("aiscene_busy", "正在绘制…", "云端 AI 正在导演画面，稍等几秒会自动出现", "ai", "purple", "绘制中", "warn", primary=True))
                else:
                    specs.append(row("aiscene_random", "AI 即兴来一张", "按当前季节和我的心情，让云端导演自由发挥", "ai", "purple",
                                     f"剩 {remaining} 次", "ok" if remaining > 0 else "warn", primary=True))
                specs.append(row("aiscene_preset_snow", "雪夜小木屋", "大雪松林、暖灯木屋，我在雪地里打滚", "play", "sky", "冬夜", "ok"))
                specs.append(row("aiscene_preset_spring", "樱花树下野餐", "春日花瓣雨，我抱着松果在树下野餐", "heart", "pink", "春日", "ok"))
                specs.append(row("aiscene_preset_night", "夏夜萤火虫", "清凉夏夜，小溪边追着萤火虫跑", "vision", "green", "夏夜", "ok"))
                specs.append(row("aiscene_clear", "收起 AI 场景" if (active or status == "generating") else "关闭",
                                 "回到本地季节主题画面", "power", "red",
                                 "展示中" if active else ("绘制中" if status == "generating" else "关闭"),
                                 "warn" if (active or status == "generating") else "dim"))
            rows_h = len(specs) * SHEET_ROW_H + max(0, len(specs) - 1) * SHEET_ROW_GAP
            panel = sheet_panel_rect(SHEET_HEADER_H + rows_h + SHEET_PAD_BOTTOM)
            for item, rect in zip(specs, sheet_row_rects(panel[1], len(specs))):
                item["rect"] = rect
            return self._sheet_base_model(kind, "AI 场景导演", sub, panel, rows=specs)

        if kind == "ai":
            panel = (SHEET_X, 60, SHEET_W, 414)
            ai = self.ai_info or {}
            configured = bool(ai.get("configured"))
            ai_setup = self._ai_setup if isinstance(self._ai_setup, dict) else None
            active = bool(ai_setup and ai_setup.get("active") and float(ai_setup.get("deadline") or 0) > time.monotonic())
            expired = bool(ai_setup and not active)
            model_name = str(ai.get("model") or "MiniCPM5-1B")[:22]
            image_model = str(ai.get("image_model") or "")
            if active:
                sub = "一次性二维码 · 5 分钟内有效 · 关闭抽屉即取消"
            elif configured:
                sub = f"对话 {model_name} · 生图 {image_model[:14] if image_model else '未配'} · 可换 Key"
            elif expired:
                sub = "二维码已过期 · 请重新生成"
            else:
                sub = "未配置 Key：仅本地规则模式（离线可用）· 扫码后切换云端模型"
            specs = [
                row("ai_begin", "重新生成二维码" if (configured or active) else "生成配对二维码",
                    "更换 API Key 或模型 · 5 分钟内有效" if configured else "手机扫码填写 · 5 分钟内有效",
                    "qr", "mint",
                    "云端已连" if configured and not active else ("待扫码" if active else ("已过期" if expired else "未配置")),
                    "ok" if configured or active else "warn", primary=not configured and not active),
                row("ai_clear", "清除 API Key", "删除本机 Key · 回到仅本地规则模式" if configured else "当前未配置 API Key",
                    "power", "red", "已配置" if configured else "无", "dim", primary=False),
            ]
            r1 = (SHEET_X + 16, panel[1] + 268, SHEET_W - 32, SHEET_ROW_H)
            r2 = (SHEET_X + 16, panel[1] + 332, SHEET_W - 32, SHEET_ROW_H)
            for item, rect in zip(specs, (r1, r2)):
                item["rect"] = rect
            model = self._sheet_base_model(kind, "AI 设置", sub, panel, rows=specs)
            # 3.4 云端全链路自检：右栏空白处放一个小按钮，不占行位
            model["probe_rect"] = (SHEET_X + SHEET_W - 170, panel[1] + 208, 154, 32)
            return model

        if kind == "remote":
            panel = (SHEET_X, 60, SHEET_W, 414)
            remote = self.remote_info or {}
            configured = bool(remote.get("configured") or remote.get("server"))
            registered = bool(remote.get("registered"))
            online = bool(remote.get("online"))
            setup = self._remote_setup if isinstance(self._remote_setup, dict) else None
            active = bool(setup and setup.get("active") and float(setup.get("deadline") or 0) > time.monotonic())
            expired = bool(setup and not active)
            server = re.sub(r"^https?://", "", str(remote.get("server") or "").strip(), flags=re.I).rstrip("/")
            err_code = str(remote.get("last_error_code") or "")
            if active:
                sub = "一次性二维码 · 5 分钟内有效 · 关闭抽屉即取消"
            elif online:
                sub = f"已注册在线 · {server or '远端服务器'} · 每 30 秒自动心跳"
            elif configured and registered:
                sub = "已注册 · 等待下一次心跳确认在线"
            elif configured:
                sub = "尚未注册成功 · 板端会自动重试 · 可扫描二维码修改"
            elif expired:
                sub = "二维码已过期 · 请重新生成"
            else:
                sub = "手机扫码配置远端域名/IP、设备 ID 与唯一名称"
            specs = [
                row("remote_begin", "重新生成二维码" if (configured or active) else "生成配置二维码",
                    "修改远端服务器地址 / 设备 ID / 名称 · 5 分钟内有效" if configured else "手机扫码填写 · 保存后立即注册",
                    "qr", "sky",
                    "待扫码" if active else ("已注册" if registered else ("重试中" if configured else ("已过期" if expired else "未配置"))),
                    "ok" if registered or active else "warn", primary=not registered and not active),
                row("remote_clear", "清除远端配置", "停止向远端注册 · 恢复本地默认 Hub 地址" if configured else "当前未配置远端服务器",
                    "power", "red", "已配置" if configured else "无", "dim", primary=False),
            ]
            r1 = (SHEET_X + 16, panel[1] + 268, SHEET_W - 32, SHEET_ROW_H)
            r2 = (SHEET_X + 16, panel[1] + 332, SHEET_W - 32, SHEET_ROW_H)
            for item, rect in zip(specs, (r1, r2)):
                item["rect"] = rect
            return self._sheet_base_model(kind, "远端配置", sub, panel, rows=specs)

        if kind == "extcap":
            panel = (SHEET_X, 60, SHEET_W, 414)
            setup = self._ext_setup if isinstance(self._ext_setup, dict) else None
            active = bool(setup and setup.get("active") and float(setup.get("deadline") or 0) > time.monotonic())
            expired = bool(setup and not active)
            if active:
                sub = "一次性二维码 · 5 分钟内有效 · 关闭抽屉即取消"
            elif expired:
                sub = "二维码已过期 · 请重新生成"
            else:
                sub = "手机扫码管理 HTTP 工具与 MCP 服务 · token 只存本板"
            specs = [
                row("extcap_begin", "重新生成二维码" if active else "生成配置二维码",
                    "手机扫码添加 / 停用 / 删除 HTTP 工具与 MCP 服务",
                    "qr", "mint",
                    "待扫码" if active else ("已过期" if expired else "未开启"),
                    "ok" if active else "warn", primary=not active),
                row("extcap_close", "关闭配置页", "作废二维码并关闭临时端口，回到工具页" if active else "当前没有进行中的配置页",
                    "power", "red", "关闭" if active else "无", "dim", primary=False),
            ]
            r1 = (SHEET_X + 16, panel[1] + 268, SHEET_W - 32, SHEET_ROW_H)
            r2 = (SHEET_X + 16, panel[1] + 332, SHEET_W - 32, SHEET_ROW_H)
            for item, rect in zip(specs, (r1, r2)):
                item["rect"] = rect
            return self._sheet_base_model(kind, "添加能力", sub, panel, rows=specs)

        if kind == "dossier":
            panel = (SHEET_X, 88, SHEET_W, 386)
            form = max(1, min(4, int(pet.get("form") or 1)))
            sub = f"{str(pet.get('name') or '果仔')} · {str(pet.get('stage_name') or '松果崽')} · Lv.{int(pet.get('level') or 1)} · 形态 {form}/4"
            model = self._sheet_base_model(kind, "灵宠档案", sub, panel)
            model["rename_rect"] = (26, panel[1] + 326, 148, 44)
            model["diary_rect"] = (184, panel[1] + 326, 130, 44)
            model["achv_rect"] = (322, panel[1] + 326, 130, 44)
            model["report_rect"] = (460, panel[1] + 326, 130, 44)
            return model

        if kind == "inbox":
            panel = (SHEET_X, 144, SHEET_W, 330)
            model = self._sheet_base_model(kind, "好友来信", f"未读 {unread} 条 · 最多显示最近 3 条", panel)
            model["action_rect"] = (26, panel[1] + 268, 200, 44) if unread > 0 else None
            return model

        if kind == "diary":
            panel = (SHEET_X, 88, SHEET_W, 386)
            sub = f"已记下 {int(pet.get('diary_count') or 0)} 篇 · 连续陪伴 {int(pet.get('streak') or 0)} 天" if self.diary else "还没有日记，点下面让我写一篇"
            model = self._sheet_base_model(kind, "今日与我", sub, panel)
            model["write_rect"] = (26, panel[1] + 322, 180, 44)
            return model

        if kind == "achv":
            panel = (SHEET_X, 88, SHEET_W, 386)
            got = int(pet.get("achievement_got") or 0)
            total = int(pet.get("achievement_total") or 0)
            model = self._sheet_base_model(kind, "成就图鉴", f"已解锁 {got}/{total} 个 · 进度来自真实陪伴数据", panel)
            model["refresh_rect"] = (26, panel[1] + 322, 180, 44)
            return model

        if kind == "report":
            panel = (SHEET_X, 88, SHEET_W, 386)
            model = self._sheet_base_model(kind, "成长周报", "最近 7 天 · 数据来自每天的真实互动", panel)
            model["export_rect"] = (26, panel[1] + 322, 180, 44)
            return model

        if kind == "tooladd":
            existing = {str(t.get("name") or "") for t in (pet.get("custom_tools") or [])}
            specs = []
            for idx, (name, desc, command) in enumerate(TOOL_PRESETS):
                exists = name in existing
                specs.append(row(
                    f"tooladd_{idx}", name,
                    f"{desc} · {command}",
                    "train", "sky" if exists else "mint",
                    "已有" if exists else "添加",
                    "ok" if exists else "warn",
                    primary=not exists,
                ))
            rows_h = len(specs) * SHEET_ROW_H + max(0, len(specs) - 1) * SHEET_ROW_GAP
            panel = sheet_panel_rect(SHEET_HEADER_H + rows_h + SHEET_PAD_BOTTOM)
            for item, rect in zip(specs, sheet_row_rects(panel[1], len(specs))):
                item["rect"] = rect
            return self._sheet_base_model(kind, "添加常用工具", "点一下即可添加 · 其他 HTTP / MCP 能力请用「扫码加能力」", panel, rows=specs)

        if kind == "toolmgr":
            tools = list(pet.get("custom_tools") or [])
            per_page = 4
            pages = max(1, (len(tools) + per_page - 1) // per_page)
            page = max(0, min(int(self.tool_mgr_page or 0), pages - 1))
            self.tool_mgr_page = page
            shown = tools[page * per_page:(page + 1) * per_page]
            specs = []
            for t in shown:
                tid = str(t.get("id") or t.get("name") or "")
                name = str(t.get("name") or tid)
                desc = str(t.get("description") or "").strip()
                cmd = str(t.get("command") or "").strip()
                summary = (desc + " · " + cmd) if desc and cmd else (desc or cmd)
                specs.append(row(
                    f"toolmgr_del_{tid}", name, summary or "点按删除这个工具",
                    "power", "red", "删除", "dim", primary=False,
                ))
            if not specs:
                specs.append(row("toolmgr_none", "还没有自定义工具", "先用「添加常用」或扫码加能力登记一个再做管理", "info", "mint", "空", "dim", primary=False))
            elif pages > 1:
                specs.append(row("toolmgr_page", "下一页" if page < pages - 1 else "回到第一页",
                                 f"第 {page + 1}/{pages} 页 · 点按切换", "more", "sky",
                                 f"{page + 1}/{pages}", "dim", primary=False))
            # 固定面板高度，翻页时行位不跳动
            row_slots = 5
            panel_h = SHEET_HEADER_H + row_slots * SHEET_ROW_H + (row_slots - 1) * SHEET_ROW_GAP + SHEET_PAD_BOTTOM
            panel = sheet_panel_rect(panel_h)
            for item, rect in zip(specs, sheet_row_rects(panel[1], len(specs))):
                item["rect"] = rect
            return self._sheet_base_model(kind, "管理工具", f"共 {len(tools)} 个 · 第 {page + 1}/{pages} 页 · 点按行删除", panel, rows=specs)
        return None

    def _quiet_cancel_ai_setup(self):
        try:
            self.client.pet_action({"op": "ai_setup_cancel"}, timeout=4.0)
        except Exception:
            pass

    def _leave_ai_sheet(self):
        """离开 AI 抽屉时取消后台一次性配对会话，避免临时端口继续暴露。"""
        self._leave_ext_setup()
        setup = self._ai_setup
        self._ai_setup = None
        was_ai = isinstance(self.sheet, dict) and self.sheet.get("kind") == "ai"
        if was_ai or (isinstance(setup, dict) and setup.get("active")):
            threading.Thread(target=self._quiet_cancel_ai_setup, daemon=True).start()

    def _close_sheet(self):
        self._leave_ai_sheet()
        self.sheet = None

    def _open_ai_sheet(self):
        self._leave_ext_setup()
        self._leave_remote_sheet()
        self.sheet = {"kind": "ai"}
        ai = self.ai_info or {}
        if bool(ai.get("configured")):
            return
        setup = self._ai_setup if isinstance(self._ai_setup, dict) else None
        if setup and setup.get("active") and float(setup.get("deadline") or 0) > time.monotonic() and setup.get("qr_rows"):
            return
        self._ai_begin_setup()

    def _ai_begin_setup(self):
        if self.busy_op is not None:
            return
        self._worker_call(
            "AI配对",
            lambda: self.client.pet_action({"op": "ai_setup_begin", "ui_pid": os.getpid()}, timeout=12.0),
            kind="ai",
        )

    def _ai_clear_key(self):
        if self.busy_op is not None:
            return
        ai = self.ai_info or {}
        if not ai.get("configured"):
            self.set_dialog("AI 设置", "这台板子还没有配置 AI Key，不需要清除。", "还没配 Key 呢")
            return
        self._worker_call(
            "清除AI Key",
            lambda: self.client.pet_action({"op": "ai_clear_key", "ui_pid": os.getpid()}, timeout=8.0),
            kind="ai",
        )

    def _handle_ai_result(self, label, result, err):
        if label == "取消AI配对":
            return
        if err is not None:
            msg = str(getattr(err, "args", [err])[0] if getattr(err, "args", None) else err)
            self.set_dialog("AI 设置没成功", (msg or f"执行失败：{type(err).__name__}")[:140])
            return
        if not isinstance(result, dict):
            return
        if label == "AI配对":
            if not result.get("ok"):
                self.set_dialog("AI 设置没成功", str(result.get("reply") or result.get("error") or "配对页没启动，请重试")[:140])
                return
            rows = result.get("qr_rows") if isinstance(result.get("qr_rows"), list) else []
            if isinstance(result.get("ai"), dict):
                self.ai_info = dict(result["ai"])
            if isinstance(self.sheet, dict) and self.sheet.get("kind") == "ai" and rows:
                expires_in = max(10, int(result.get("expires_in") or 300))
                self._ai_setup = {
                    "active": True,
                    "code": str(result.get("code") or ""),
                    "url": str(result.get("url") or ""),
                    "port": int(result.get("port") or 0),
                    "qr_size": int(result.get("qr_size") or len(rows)),
                    "qr_rows": [str(r) for r in rows],
                    "deadline": time.monotonic() + expires_in,
                    "expires_in": expires_in,
                }
            else:
                threading.Thread(target=self._quiet_cancel_ai_setup, daemon=True).start()
            return
        if label == "清除AI Key":
            if isinstance(result.get("ai"), dict):
                self.ai_info = dict(result["ai"])
            self._ai_setup = None
            self.set_dialog("AI 设置", str(result.get("reply") or "已清除本机 AI Key。")[:140], "仅本地规则模式")

    def _quiet_cancel_remote_setup(self, expected_code=""):
        try:
            payload = {"op": "remote_setup_cancel"}
            if expected_code:
                payload["expected_code"] = str(expected_code)
            self.client.pet_action(payload, timeout=4.0)
        except Exception:
            pass

    def _leave_remote_sheet(self):
        """离开远端配置抽屉时取消后台一次性配置会话，避免临时端口继续暴露。"""
        setup = self._remote_setup
        self._remote_setup = None
        self._remote_auto_pending = False
        was_remote = isinstance(self.sheet, dict) and self.sheet.get("kind") == "remote"
        code = str(setup.get("code") or "") if isinstance(setup, dict) else ""
        if code or (isinstance(setup, dict) and setup.get("active")):
            threading.Thread(target=self._quiet_cancel_remote_setup, args=(code,), daemon=True).start()
        elif was_remote:
            # 若后台结果还在路上，_handle_remote_result 会因抽屉已关而按该次结果的 code 精确取消
            pass

    def _close_sheet(self):
        self._leave_ai_sheet()
        self._leave_remote_sheet()
        self.sheet = None

    def _open_remote_sheet(self):
        self._leave_ai_sheet()
        self.sheet = {"kind": "remote"}
        remote = self.remote_info or {}
        if bool(remote.get("configured") or remote.get("server")):
            return
        setup = self._remote_setup if isinstance(self._remote_setup, dict) else None
        if setup and setup.get("active") and float(setup.get("deadline") or 0) > time.monotonic() and setup.get("qr_rows"):
            return
        self._remote_auto_pending = True
        self._remote_begin_setup()

    def _remote_begin_setup(self):
        if self.busy_op is not None:
            return
        started = self._worker_call(
            "远端配置码",
            lambda: self.client.pet_action({"op": "remote_setup_begin", "ui_pid": os.getpid()}, timeout=12.0),
            kind="remote",
        )
        if started:
            self._remote_auto_pending = False

    def _remote_clear(self):
        if self.busy_op is not None:
            return
        remote = self.remote_info or {}
        if not (remote.get("configured") or remote.get("server")):
            self.set_dialog("远端配置", "这台板子还没有配置远端服务器，不需要清除。", "还没配远端呢")
            return
        self._worker_call(
            "清除远端配置",
            lambda: self.client.pet_action({"op": "remote_clear", "ui_pid": os.getpid()}, timeout=8.0),
            kind="remote",
        )

    def _handle_remote_result(self, label, result, err):
        if label == "取消远端配置码":
            return
        if err is not None:
            msg = str(getattr(err, "args", [err])[0] if getattr(err, "args", None) else err)
            self.set_dialog("远端配置没成功", (msg or f"执行失败：{type(err).__name__}")[:140])
            return
        if not isinstance(result, dict):
            return
        if label == "远端配置码":
            if not result.get("ok"):
                self.set_dialog("远端配置没成功", str(result.get("reply") or result.get("error") or "配置页没启动，请重试")[:140])
                return
            rows = result.get("qr_rows") if isinstance(result.get("qr_rows"), list) else []
            if isinstance(result.get("remote"), dict):
                self.remote_info = dict(result["remote"])
            if isinstance(self.sheet, dict) and self.sheet.get("kind") == "remote" and rows:
                expires_in = max(10, int(result.get("expires_in") or 300))
                self._remote_setup = {
                    "active": True,
                    "code": str(result.get("code") or ""),
                    "url": str(result.get("url") or ""),
                    "port": int(result.get("port") or 0),
                    "qr_size": int(result.get("qr_size") or len(rows)),
                    "qr_rows": [str(r) for r in rows],
                    "deadline": time.monotonic() + expires_in,
                    "expires_in": expires_in,
                }
            else:
                threading.Thread(target=self._quiet_cancel_remote_setup, args=(str(result.get("code") or ""),), daemon=True).start()
            return
        if label == "清除远端配置":
            if isinstance(result.get("remote"), dict):
                self.remote_info = dict(result["remote"])
            self._remote_setup = None
            self.set_dialog("远端配置", str(result.get("reply") or "已清除远端配置。")[:140], "已停止远端注册")

    # ------------------------------------------------- 3.9 能力配置页（HTTP / MCP）
    def _quiet_cancel_ext_setup(self, expected_code=""):
        try:
            payload = {"op": "ext_setup_cancel"}
            if expected_code:
                payload["expected_code"] = str(expected_code)
            self.client.pet_action(payload, timeout=4.0)
        except Exception:
            pass

    def _leave_ext_setup(self):
        """离开能力配置抽屉时取消后台一次性配置会话，避免临时端口继续暴露。"""
        setup = self._ext_setup
        self._ext_setup = None
        self._ext_auto_pending = False
        code = str(setup.get("code") or "") if isinstance(setup, dict) else ""
        if code or (isinstance(setup, dict) and setup.get("active")):
            threading.Thread(target=self._quiet_cancel_ext_setup, args=(code,), daemon=True).start()

    def _open_ext_setup_sheet(self):
        if self.busy_op is not None:
            self.set_dialog("请稍等一下", f"我正在忙「{self.busy_label}」，马上就能打开能力配置页～", "等我一下下嘛")
            return
        self._leave_ai_sheet()
        self._leave_remote_sheet()
        self.sheet = {"kind": "extcap"}
        self._ext_auto_pending = True
        self._ext_begin_setup()

    def _ext_begin_setup(self):
        if self.busy_op is not None:
            return
        started = self._worker_call(
            "能力配置码",
            lambda: self.client.pet_action({"op": "ext_setup_begin", "ui_pid": os.getpid()}, timeout=12.0),
            kind="extcap",
        )
        if started:
            self._ext_auto_pending = False

    def _handle_ext_setup_result(self, label, result, err):
        if label == "取消能力配置码":
            return
        if err is not None:
            msg = str(getattr(err, "args", [err])[0] if getattr(err, "args", None) else err)
            self.set_dialog("能力配置没启动", (msg or f"执行失败：{type(err).__name__}")[:140])
            return
        if not isinstance(result, dict):
            return
        if label == "能力配置码":
            if not result.get("ok"):
                self.set_dialog("能力配置没启动", str(result.get("reply") or result.get("error") or "配置页没启动，请重试")[:140])
                return
            rows = result.get("qr_rows") if isinstance(result.get("qr_rows"), list) else []
            snap = result.get("snapshot") if isinstance(result.get("snapshot"), dict) else None
            if snap and isinstance(snap.get("mcp_servers"), list):
                self.external_servers = list(snap["mcp_servers"])
            if isinstance(self.sheet, dict) and self.sheet.get("kind") == "extcap" and rows:
                expires_in = max(10, int(result.get("expires_in") or 300))
                self._ext_setup = {
                    "active": True,
                    "code": str(result.get("code") or ""),
                    "url": str(result.get("url") or ""),
                    "port": int(result.get("port") or 0),
                    "qr_size": int(result.get("qr_size") or len(rows)),
                    "qr_rows": [str(r) for r in rows],
                    "deadline": time.monotonic() + expires_in,
                    "expires_in": expires_in,
                }
            else:
                threading.Thread(target=self._quiet_cancel_ext_setup, args=(str(result.get("code") or ""),), daemon=True).start()

    def _sheet_touch(self, x, y):
        """抽屉打开时独占触摸：点面板外/× 关闭，点行/瓦片/底部按钮执行对应操作。"""
        sheet = self.sheet
        if not isinstance(sheet, dict):
            self._close_sheet()
            return
        model = self._sheet_model(sheet.get("kind"))
        if model is None:
            self._close_sheet()
            return
        if hit_rect(x, y, model["close"]) or not hit_rect(x, y, model["panel"]):
            self._close_sheet()
            return
        for row in model.get("rows") or []:
            if hit_rect(x, y, row["rect"]):
                self._sheet_choose(row["id"])
                return
        for tile in model.get("tiles") or []:
            if hit_rect(x, y, tile["rect"]):
                self._sheet_choose(tile["id"])
                return
        ar = model.get("action_rect")
        if ar and hit_rect(x, y, ar):
            self._sheet_choose("inbox_read_all")
            return
        rr = model.get("rename_rect")
        if rr and hit_rect(x, y, rr):
            self._sheet_choose("dossier_rename")
            return
        # 3.4 成长入口：档案 › 日记/成就/周报，各抽屉内的一键操作
        for key, rid in (("diary_rect", "growth_diary"), ("achv_rect", "growth_achv"),
                         ("report_rect", "growth_report"), ("write_rect", "growth_diary_write"),
                         ("refresh_rect", "growth_achv_refresh"), ("export_rect", "growth_export"),
                         ("probe_rect", "ai_probe")):
            box = model.get(key)
            if box and hit_rect(x, y, box):
                self._sheet_choose(rid)
                return

    def _read_inbox(self):
        """读完好友来信：回放最新一条，并让后台把未读清零。"""
        inbox = (self.pet or {}).get("inbox") or []
        latest = inbox[0] if inbox and isinstance(inbox[0], dict) else {}
        kind_names = {"visit": "串门", "play": "玩耍", "gift": "送礼", "message": "传话", "praise": "夸夸"}
        txt = f"{latest.get('from_pet') or '好友'}给你寄来了「{kind_names.get(latest.get('kind'), '互动')}」：{latest.get('text') or '祝你今天开心！'}"
        self.set_dialog("好友消息", txt)
        self._worker_call("已读好友消息", lambda: self.client.pet_action({"op": "read_inbox", "ui_pid": os.getpid()}, timeout=8.0))

    # ------------------------------------------------- 3.4 成长沉淀（抽屉入口）
    def _growth_fetch(self, what):
        """拉日记/成就/周报：回包后原地重绘抽屉，开关抽屉时也顺带刷新。"""
        if what == "diary":
            return self._worker_call("看日记", lambda: self.client.pet_action({"op": "diary_list"}, timeout=8.0))
        if what == "achv":
            return self._worker_call("看成就", lambda: self.client.pet_action({"op": "achievements"}, timeout=8.0))
        return self._worker_call("看周报", lambda: self.client.pet_action({"op": "growth_report"}, timeout=8.0))

    def _open_growth_sheet(self, kind):
        self._leave_ai_sheet()
        self._leave_remote_sheet()
        self.sheet = {"kind": kind}
        self._growth_fetch(kind)

    def _growth_write_diary(self):
        if self._worker_call("写日记", lambda: self.client.pet_action({"op": "diary_write", "force": True}, timeout=40.0)):
            self.set_dialog("回想今天", "让我把今天的事写进日记…", "我想想今天～")

    def _growth_export(self):
        if self._worker_call("导出数据", lambda: self.client.pet_action({"op": "export"}, timeout=12.0)):
            self.set_dialog("正在导出", "把成长数据打包成 JSON 存到本机…", "打包中～")

    def _ai_probe(self):
        if self._worker_call("AI自检", lambda: self.client.pet_action({"op": "ai_probe"}, timeout=90.0), kind="probe"):
            self.set_dialog("云端自检", "真实发一次对话和一次朗读，大约十几秒…", "让我试试云端通不通～")

    def _handle_growth_result(self, label, result, err):
        """日记/成就/周报/导出/自检：结果回填缓存并原地重绘，不打断主界面。"""
        if err is not None:
            msg = str(getattr(err, "args", [err])[0] if getattr(err, "args", None) else err)
            self.set_dialog("没办成", msg[:140] if msg else "后台没有响应")
            return
        result = result if isinstance(result, dict) else {}
        self._apply_refresh(result)
        if label == "看日记":
            self.diary = list(result.get("diary") or [])
            return
        if label == "看成就":
            if result.get("achievements") is not None:
                self.achv = result
            return
        if label == "看周报":
            self.report = result.get("report") or self.report
            return
        if label == "写日记":
            entry = result.get("entry") if isinstance(result.get("entry"), dict) else {}
            self.diary = list(result.get("diary") or self.diary)
            txt = str((entry or {}).get("text") or result.get("reply") or "写好啦～")
            if result.get("ok") is False:
                self.set_dialog("再等等", txt)
                return
            self.set_dialog("📔 日记", txt)
            self._push_chat("pet", txt, title="📔 日记")
            self._growth_fetch("diary")
            return
        if label == "导出数据":
            path = str(result.get("path") or "")
            txt = str(result.get("reply") or "导出完成。")
            self.set_dialog("成长档案", txt + (f"\n{path}" if path else ""))
            return
        if label == "AI自检":
            self.probe = result
            self._show_probe_result(result)

    def _show_probe_result(self, result):
        checks = result.get("checks") or []
        mark = {"ok": "✅", "fail": "❌", "skipped": "－", "manual": "✋"}
        lines = []
        for c in checks[:3]:
            lines.append(f"{mark.get(str(c.get('state')), '·')} {c.get('label') or c.get('id')}：{c.get('detail') or c.get('state')}")
        head = "云端链路可用" if result.get("configured") and all(str(c.get("state")) != "fail" for c in checks) else (
            "还没配置 Key" if not result.get("configured") else "有环节没通")
        body = head + ("\n" + "\n".join(lines) if lines else "")
        self.set_dialog("AI 全链路自检", body, head)

    def _sheet_choose(self, rid):
        """处理抽屉里的选项：二级抽屉原地切换，动作类选项先收起抽屉再下发。"""
        rid = str(rid or "")
        if rid == "t_ai":
            self._open_ai_sheet()
            return
        if rid == "t_remote":
            self._open_remote_sheet()
            return
        if rid == "ai_begin":
            self._ai_begin_setup()
            return
        if rid == "ai_clear":
            self._ai_clear_key()
            return
        if rid == "remote_begin":
            self._remote_begin_setup()
            return
        if rid == "remote_clear":
            self._remote_clear()
            return
        if rid == "extcap_begin":
            self._ext_begin_setup()
            return
        if rid == "extcap_close":
            self._close_sheet()
            return
        if rid.startswith("tooladd_"):
            try:
                name, desc, command = TOOL_PRESETS[int(rid[len("tooladd_"):])]
            except (ValueError, IndexError):
                return
            self._close_sheet()
            if any(str(t.get("name") or "") == name for t in (self.pet.get("custom_tools") or [])):
                self.tool_result = {"title": "已有同名工具", "ok": True, "text": f"工具页里已经有「{name}」了，直接点卡片就能运行；想重新添加可先去「管理工具」删掉它。", "meta": "", "ts": time.monotonic()}
                return
            if self.busy_op is not None:
                self.tool_result = {"title": "稍等一下", "ok": False, "text": f"正在执行「{self.busy_label}」，完成后再点一次～", "meta": "", "ts": time.monotonic()}
                return
            self.tool_result = None
            self._worker_call(
                "添加工具",
                lambda name=name, desc=desc, command=command: self.client.pet_action(
                    {"op": "tool_add", "name": name, "description": desc, "command": command, "ui_pid": os.getpid()}, timeout=12.0
                ),
            )
            return
        if rid == "toolmgr_page":
            tools = list(self.pet.get("custom_tools") or [])
            pages = max(1, (len(tools) + 3) // 4)
            self.tool_mgr_page = (int(self.tool_mgr_page or 0) + 1) % pages
            return
        if rid.startswith("toolmgr_del_"):
            tid = rid[len("toolmgr_del_"):]
            self._close_sheet()
            if not tid:
                return
            if self.busy_op is not None:
                self.tool_result = {"title": "稍等一下", "ok": False, "text": f"正在执行「{self.busy_label}」，完成后再点一次～", "meta": "", "ts": time.monotonic()}
                return
            self.tool_result = None
            self._worker_call(
                "删除工具",
                lambda tid=tid: self.client.pet_action(
                    {"op": "tool_remove", "name": tid, "ui_pid": os.getpid()}, timeout=10.0
                ),
            )
            return
        if rid == "toolmgr_none":
            return
        if rid == "t_social":
            self._leave_ai_sheet()
            self._leave_remote_sheet()
            self.sheet = {"kind": "social"}
            return
        if rid == "t_delegate":
            self._leave_ai_sheet()
            self._leave_remote_sheet()
            self.sheet = {"kind": "delegate"}
            return
        if rid == "t_inbox":
            self._leave_ai_sheet()
            self._leave_remote_sheet()
            self.sheet = {"kind": "inbox"}
            return
        if rid == "t_probe":
            self._close_sheet()
            self._ai_probe()
            return
        if rid == "growth_diary":
            self._open_growth_sheet("diary")
            return
        if rid == "growth_achv":
            self._open_growth_sheet("achv")
            return
        if rid == "growth_report":
            self._open_growth_sheet("report")
            return
        if rid == "growth_diary_write":
            self._growth_write_diary()
            return
        if rid == "growth_achv_refresh":
            self._growth_fetch("achv")
            return
        if rid == "growth_export":
            self._close_sheet()
            self._growth_export()
            return
        if rid == "ai_probe":
            self._close_sheet()
            self._ai_probe()
            return
        if rid == "inbox_read_all":
            self._close_sheet()
            self._read_inbox()
            return
        if rid == "t_aiscene":
            self._leave_ai_sheet()
            self._leave_remote_sheet()
            self.sheet = {"kind": "aiscene"}
            return
        if rid == "aiscene_ai_settings":
            self._open_ai_sheet()
            return
        if rid == "aiscene_close":
            self._close_sheet()
            return
        if rid == "aiscene_busy":
            return
        if rid == "aiscene_random":
            self._close_sheet()
            self.execute_intent({"kind": "scene", "action": "ai_scene", "idea": "", "source": "drawer"})
            return
        if rid in AI_SCENE_PRESETS:
            _title, idea = AI_SCENE_PRESETS[rid]
            self._close_sheet()
            self.execute_intent({"kind": "scene", "action": "ai_scene", "idea": idea, "source": "drawer"})
            return
        if rid == "aiscene_clear":
            self._close_sheet()
            self.execute_intent({"kind": "scene", "action": "clear_ai"})
            return
        self._close_sheet()
        if rid == "t_call":
            self.start_call()
        elif rid == "t_exit":
            # 3.5 退出应用：顶栏不再放退出按钮，统一收进「更多」抽屉
            self.handle_touch_quit()
        elif rid == "feed_nut":
            self._do_care("feed", "nut", "喂食 · 松子")
        elif rid == "feed_cake":
            self._do_care("feed", "cake", "喂食 · 蜂蜜蛋糕")
        elif rid == "play_pat":
            self._spawn_anim("heart", 5)
            self._do_care("pat", "nut", "抚摸 · 贴贴")
        elif rid == "play_local":
            sinfo = self._season_play_info()
            self._pending_play_scene = sinfo.get("scene") or ""
            self._do_care("play", "nut", f"玩耍 · {sinfo['title']}")
        elif rid == "train_start":
            self._do_care("train", "nut", "训练 · 特训")
        elif rid == "sleep_go":
            self._do_care("sleep", "nut", "睡觉")
        elif rid == "wake_up":
            self._do_care("wake", "nut", "起床")
        elif rid == "play_peer":
            winter = self._scene_theme().startswith("winter_")
            if winter and self.bridge.get("link_online"):
                self._trigger_scene_fx("snowball_throw")
            self.execute_intent({"kind": "social", "social_kind": "play",
                                 "text": "来打雪仗！" if winter else ""})
        elif rid == "train_delegate":
            self.execute_intent({"kind": "delegate", "task": "请给我出一道适合训练的小题目，并用一句话鼓励我。"})
        elif rid == "t_photo":
            self.execute_intent({"kind": "photo"})
        elif rid == "t_vision":
            self.execute_intent({"kind": "vision_start"})
        elif rid == "t_speak":
            self.speak_text(self._last_pet_text())
        elif rid == "social_visit":
            self.execute_intent({"kind": "social", "social_kind": "visit"})
        elif rid == "social_play":
            winter = self._scene_theme().startswith("winter_")
            if winter and self.bridge.get("link_online"):
                self._trigger_scene_fx("snowball_throw")
            self.execute_intent({"kind": "social", "social_kind": "play",
                                 "text": "来打雪仗！" if winter else ""})
        elif rid == "social_gift":
            self.execute_intent({"kind": "social", "social_kind": "gift", "nuts": 10})
        elif rid == "social_praise":
            self.execute_intent({"kind": "social", "social_kind": "praise"})
        elif rid == "del_status":
            self.execute_intent({"kind": "delegate", "task": "请用一句话介绍一下你现在正在做什么、心情怎么样。"})
        elif rid == "del_joke":
            self.execute_intent({"kind": "delegate", "task": "请讲一个简短好笑的笑话。"})
        elif rid == "del_cheer":
            self.execute_intent({"kind": "delegate", "task": "请用一句话夸夸我的主人，给点鼓励。"})
        elif rid == "dossier_rename":
            self.execute_intent({"kind": "cycle_name"})

    def switch_view(self, view):
        view = str(view or "home")
        if view not in PAGE_LABELS:
            view = "home"
        if view == self.view:
            if view == "chat":
                self.chat_scroll = 0
            return
        self._close_sheet()
        if self.recording:
            self.finish_recording()
        if self.view == "tools" and view != "tools":
            self.tool_result = None
        if self.view == "live":
            self._close_camera()
        self.view = view
        if view == "live":
            self.live_note = ""
            self._open_camera()
        elif view == "chat":
            self.chat_scroll = 0
        elif view == "tools":
            self.tools_page = 0
            if not self.builtin_tools:
                self._bg_get("tool_list", "刷新工具")
        elif view == "sched":
            self.sched_page = 0

    # ------------------------------------------------------- 实时画面（相机）
    def _open_camera(self):
        self._close_camera()
        self.live_err = ""
        cam_mod = M_CAMERA
        if cam_mod is None:
            self.live_err = "摄像头模块未就绪"
            return False
        try:
            self.live_cam = cam_mod.Camera(480, 320)
            self._live_fail_count = 0
            self._live_last_ts = 0.0
            self.live_fps = 0.0
            return True
        except Exception as first_exc:  # noqa: BLE001
            try:
                self.live_cam = cam_mod.Camera(640, 480)
                self._live_fail_count = 0
                self._live_last_ts = 0.0
                self.live_fps = 0.0
                return True
            except Exception:  # noqa: BLE001
                self.live_cam = None
                self.live_err = f"摄像头暂不可用：{type(first_exc).__name__}（可能有别的应用在占用）"
                return False

    def _close_camera(self):
        cam = self.live_cam
        self.live_cam = None
        self.live_frame = None
        self._live_snap_path = ""
        self._live_snap_ts = 0.0
        self._live_fail_count = 0
        if cam is not None:
            with contextlib.suppress(Exception):
                cam.close()

    def _poll_live_frame(self):
        cam = self.live_cam
        if cam is None:
            return
        try:
            try:
                item = cam.read(block=False)
            except TypeError:
                item = cam.read()
        except Exception as exc:  # noqa: BLE001
            self._live_fail_count += 1
            if self._live_fail_count >= 5:
                self.live_err = f"取景中断：{type(exc).__name__}"
                self._close_camera()
            return
        if item is None:
            return
        self._live_fail_count = 0
        frame = item
        if hasattr(item, "copy"):
            with contextlib.suppress(Exception):
                frame = item.copy()
        try:
            iw, ih = int(frame.width()), int(frame.height())
            if (iw, ih) != (480, 320):
                resized = frame.resize(480, 320)
                if resized is not None:
                    frame = resized
        except Exception:
            pass
        now = time.monotonic()
        if self._live_last_ts > 0:
            dt = now - self._live_last_ts
            if dt > 0.001:
                inst = min(45.0, 1.0 / dt)
                self.live_fps = inst if self.live_fps <= 0 else (self.live_fps * 0.75 + inst * 0.25)
        self._live_last_ts = now
        self.live_frame = frame

    def _snap_live_frame(self):
        self._poll_live_frame()
        frame = self.live_frame
        if frame is None:
            self.live_note = "画面还没准备好，稍等一下再拍"
            self.live_note_until = time.monotonic() + 3.0
            return ""
        stamp = int(time.time() * 1000)
        path = f"{CAPTURE_DIR}/live_{stamp}.jpg"
        try:
            os.makedirs(os.path.dirname(path), exist_ok=True)
        except OSError:
            pass
        saved = False
        try:
            frame.save(path)
            saved = True
        except Exception:
            try:
                data = frame.to_jpeg()
                with open(path, "wb") as fh:
                    fh.write(bytes(data))
                saved = bool(data)
            except Exception:
                saved = False
        if not saved:
            self.live_note = "这一帧保存失败，再拍一次试试"
            self.live_note_until = time.monotonic() + 3.0
            return ""
        self._live_snap_path = path
        self._live_snap_ts = time.monotonic()
        self.live_note = "已存本机 · 点「问问宠物」让我看看这张"
        self.live_note_until = time.monotonic() + 4.5
        return path

    def _live_ask(self):
        path = self._live_snap_path
        if not path or (time.monotonic() - self._live_snap_ts) > 1.5:
            path = self._snap_live_frame()
        if not path:
            return

        def _job():
            return self.client.pet_action(
                {"op": "vision_frame", "photo_path": path, "question": "你看到了什么？请简洁描述画面内容。", "ui_pid": os.getpid()},
                timeout=30.0,
            )
        if self._worker_call("画面提问", _job):
            self.live_note = "已抓帧 · 请在弹出的确认框里确认后上传"
            self.live_note_until = time.monotonic() + 5.0

    # --------------------------------------------------------- audio & voice
    def _stop_audio(self):
        proc = self._audio_proc
        self._audio_proc = None
        if proc is not None:
            with contextlib.suppress(Exception):
                proc.terminate()
            with contextlib.suppress(Exception):
                proc.kill()
            with contextlib.suppress(Exception):
                proc.wait(timeout=1.0)

    def _play_pcm_async(self, pcm_path, rate, channels):
        # 在后台线程启动 aplay，不阻塞 30fps 界面
        def _run():
            try:
                self._stop_audio()
                with open(pcm_path, "rb") as fh:
                    proc = subprocess.Popen(
                        ["aplay", "-q", "-D", "plughw:0,1", "-t", "raw", "-f", "S16_LE", "-r", str(rate), "-c", str(channels)],
                        stdin=fh, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True,
                    )
                    self._audio_proc = proc
                    self._audio_deadline = time.monotonic() + 25.0
                    try:
                        proc.wait(timeout=22)
                    finally:
                        if self._audio_proc is proc:
                            self._audio_proc = None
            except Exception as exc:  # noqa: BLE001
                self._inbox.put(("tts_fail", f"喇叭播放失败：{type(exc).__name__}（请确认系统未独占音频）"))

        threading.Thread(target=_run, daemon=True).start()

    def start_recording(self):
        if self.recording:
            return
        if self.call.get("on"):
            # 实时 AI 通话正占用麦克风：不打断通话
            return
        # 即使模型正在思考/朗读也允许先说：松手后若上一件事还没做完，会自动排队，忙完接着处理（不再直接吞掉）
        self._stop_audio()
        if self.voice.state == "loading":
            self.set_dialog("语音加载中", f"离线语音模型还需约 {max(1, 20 - self.voice.loading_seconds())} 秒，可先用下方按钮。")
            return
        if self.voice.state != "ready":
            self.set_dialog("语音暂不可用", (self.voice.error or "正在初始化") + "；可以直接点下方按钮，或稍后再试。")
            return
        if self.recorder is None:
            self.set_dialog("麦克风不可用", (self.audio_error or "音频输入初始化失败") + "，请使用下方按钮。")
            return
        try:
            self.recorder.reset(True)
        except Exception as exc:  # noqa: BLE001
            self.set_dialog("录音启动失败", f"{type(exc).__name__}: {exc}"[:90])
            return
        self.pcm = bytearray()
        self._rec_stop.clear()
        self.record_started = time.monotonic()
        self.recording = True
        self._rec_thread = threading.Thread(target=self._record_loop, daemon=True)
        self._rec_thread.start()

    def _record_loop(self):
        """独立录音线程持续排空 ALSA 缓冲，避免界面渲染帧率波动导致丢音。"""
        rec = self.recorder
        while self.recording and not self._rec_stop.is_set():
            if rec is None:
                break
            try:
                raw = rec.record(20)
                if raw:
                    with self._pcm_lock:
                        self.pcm.extend(bytes(raw))
                else:
                    time.sleep(0.005)
            except Exception as exc:  # noqa: BLE001
                if not self._rec_stop.is_set():
                    with contextlib.suppress(Exception):
                        self._inbox.put_nowait(("rec_err", f"{type(exc).__name__}: {exc}"[:80]))
                break
            if time.monotonic() - self.record_started >= MAX_RECORD_SECONDS:
                with contextlib.suppress(Exception):
                    self._inbox.put_nowait(("rec_max",))
                break

    def record_step(self):
        # 兜底超时检查；PCM 采集由 _record_loop 实时完成
        if self.recording and time.monotonic() - self.record_started >= MAX_RECORD_SECONDS + 0.5:
            self.finish_recording()

    def finish_recording(self):
        if not self.recording:
            return
        self.recording = False
        self._rec_stop.set()
        th = self._rec_thread
        self._rec_thread = None
        if th is not None and th is not threading.current_thread():
            with contextlib.suppress(Exception):
                th.join(timeout=0.6)

        pcm_buf = bytearray()
        rec = self.recorder
        if rec is not None:
            for _ in range(4):
                try:
                    tail = rec.record(0)
                except Exception:  # noqa: BLE001
                    break
                if not tail:
                    break
                pcm_buf.extend(bytes(tail))
        with self._pcm_lock:
            pcm_buf.extend(self.pcm)
            self.pcm = bytearray()
        pcm = bytes(pcm_buf)
        duration = len(pcm) / float(SAMPLE_RATE * 2)
        if duration < MIN_RECORD_SECONDS:
            self.set_dialog("说话时间太短", "按住「按住说话」卡片，说完一句再松开～")
            return
        self.set_dialog("正在听你说…", "离线语音识别中…")

        def _asr():
            try:
                text = self.voice.transcribe(pcm)
                self._inbox.put(("asr_done", text))
            except Exception as exc:  # noqa: BLE001
                with contextlib.suppress(Exception):
                    self._inbox.put(("asr_err", str(exc)[:80]))

        self._asr_thread = threading.Thread(target=_asr, daemon=True)
        self._asr_thread.start()

    # ------------------------------------------------------------- actions
    def request_switch(self, target):
        if self.stop:
            return
        self.next_app = str(target)
        self.stop = True

    def _do_care(self, op, food="nut", label="照顾"):
        body = {"op": op, "ui_pid": os.getpid()}
        if food != "nut":
            body["food"] = food
        self._worker_call(label, lambda: self.client.pet_action(body, timeout=15.0), kind="care")

    def execute_intent(self, intent, from_voice=False):
        kind = intent.get("kind")
        self._close_sheet()   # 任何语音/文本指令都先收起抽屉弹窗，避免遮挡与误触
        if kind == "exit":
            if from_voice:
                now = time.monotonic()
                if now < self.voice_exit_deadline:
                    self.stop = True
                else:
                    self.voice_exit_deadline = now + 7.0
                    self.set_dialog("再确认一次", "七秒内再对我说一次“退出”，我就回到桌面（后台继续成长）～")
            else:
                self.stop = True
            return

        if kind == "switch_bridge":
            self.switch_view("bridge")
            self.set_dialog("设备桥", "设备桥已经并进松果灵宠啦：底部「设备」页就能测试连通、对端拍照、补光灯和 AI 互聊。", "设备页在这儿～")
            return

        if kind == "open_sheet":
            sheet_kind = str(intent.get("sheet") or "")
            if sheet_kind in SHEET_KINDS:
                if self.view != "home":
                    self.switch_view("home")
                if sheet_kind == "ai":
                    self._open_ai_sheet()
                elif sheet_kind == "remote":
                    self._open_remote_sheet()
                elif sheet_kind == "extcap":
                    self._open_ext_setup_sheet()
                else:
                    self.sheet = {"kind": sheet_kind}
            return

        if kind == "bridge":
            action = str(intent.get("action") or "refresh")
            if action == "refresh":
                self._refresh_bridge_status()
            elif action == "ai_chat" and not str(intent.get("text") or "").strip():
                self._bridge_call("ai_chat", text="你好，请用一句话介绍一下你自己。")
            else:
                self._bridge_call(action, text=str(intent.get("text") or ""))
            return

        if kind == "call":
            self.start_call()
            return

        if kind == "care":
            labels = {"feed": "喂食", "play": "玩耍", "train": "训练", "sleep": "睡觉", "wake": "起床", "pat": "抚摸"}
            op = intent.get("op")
            label = labels.get(op, "照顾")
            self._do_care(op, intent.get("food") or "nut", label)
            return

        if kind == "photo":
            def _job():
                return self.client.pet_action({"op": "capture", "width": 320, "quality": 75, "ui_pid": os.getpid()}, timeout=30.0)
            self._worker_call("拍照", _job)
            return

        if kind == "vision_start":
            def _job():
                return self.client.pet_action({"op": "vision_start", "ui_pid": os.getpid()}, timeout=10.0)
            self._worker_call("云端看图准备", _job)
            return

        if kind == "speak":
            text = (self.last_spoken_text or self.reply or "").strip()
            self.speak_text(text)
            return

        if kind == "cycle_name":
            def _job():
                return self.client.pet_action({"op": "cycle_name", "ui_pid": os.getpid()}, timeout=10.0)
            self._worker_call("改名字", _job)
            return

        if kind == "social":
            body = {
                "op": "social", "kind": intent.get("social_kind") or "visit",
                "text": intent.get("text") or "", "ui_pid": os.getpid(),
            }
            if intent.get("nuts") is not None:
                body["nuts"] = int(intent["nuts"])
            if self.target_peer:
                body["peer"] = self.target_peer

            def _job():
                return self.client.pet_action(body, timeout=20.0)
            self._worker_call("跨板串门/社交", _job)
            return

        if kind == "scene":
            action = str(intent.get("action") or "status")
            body = {"op": "scene", "action": action, "ui_pid": os.getpid()}
            if intent.get("idea"):
                body["idea"] = str(intent.get("idea"))
            if intent.get("source"):
                body["source"] = str(intent.get("source"))

            def _job():
                return self.client.pet_action(body, timeout=12.0)
            self._worker_call("场景控制", _job)
            return

        if kind == "delegate":
            def _job():
                return self.client.pet_action({"op": "delegate_peer", "task": intent.get("task") or "", "peer": self.target_peer, "ui_pid": os.getpid()}, timeout=52.0)
            self._worker_call("给对端委派任务", _job)
            return

        # 默认 chat -> 宠物大脑（root 工具 + Function Calling / 本地反射）
        text = str(intent.get("text") or "").strip()
        if not text:
            return
        self._start_chat(text, from_voice=from_voice)

    def _start_chat(self, text, from_voice=False):
        """发起一次宠物大脑对话：模型在忙时不丢话，先排队（只留最新一条），忙完自动执行。"""
        text = str(text or "").strip()
        if not text:
            return False
        if self.busy_op is not None:
            self.queued_chat = text
            self.set_dialog("等我一下下", f"我正忙着「{self.busy_op}」，忙完马上处理：“{text[:26]}”")
            return False

        def _chat():
            return self.client.pet_action({"op": "chat", "text": text, "ui_pid": os.getpid()}, timeout=58.0)
        self.set_dialog("收到你的话", f"“{text}”\n让我想一想怎么帮你…")
        self.bubble = "思考中…"
        self.bubble_until = time.monotonic() + 30.0
        if self._worker_call("思考与执行", _chat):
            self._push_chat("user", text)
            return True
        return False

    def _drain_queued_chat(self):
        """上一件事办完了：把忙的时候排进来的那句语音/文字接上处理。"""
        if self.stop or self.busy_op is not None or self.recording or self.call.get("on") or not self.queued_chat:
            return
        text = self.queued_chat
        self.queued_chat = ""
        self._start_chat(text, from_voice=True)

    def speak_text(self, text):
        if not text.strip():
            return
        def _job():
            return self.client.pet_action({"op": "tts", "text": text[:180]}, timeout=50.0)
        self._worker_call("语音朗读", _job)

    # ------------------------------------------------------- 实时 AI 通话
    def start_call(self):
        """进入实时通话：Agent 负责连云端，前台只喂麦克风和播喇叭。"""
        if self.call.get("on"):
            return
        ai = self.ai_info or {}
        if not ai.get("configured"):
            self.set_dialog("还没配云端 AI", "先去「更多 → AI 设置」扫码或填 Key，配好再回来通话。")
            return
        self._close_sheet()
        if self.recording:
            self.finish_recording()
        self._stop_audio()
        self.call = {"on": True, "state": "connecting", "started": time.monotonic(), "text": "", "err": "", "muted": False, "units": 0}
        self._call_stop.clear()
        th = threading.Thread(target=self._call_loop, daemon=True)
        self._call_threads = [th]
        th.start()

    def end_call(self):
        if not self.call.get("on"):
            return
        self.call["state"] = "closed"
        self.call["on"] = False
        self._call_stop.set()
        self._kill_call_player()

    def _call_fail(self, msg):
        self.call["err"] = str(msg)[:90]
        self.call["state"] = "error"
        self._call_stop.set()
        self._kill_call_player()

    def _call_loop(self):
        try:
            info = self.client.pet_action({"op": "call_start", "ui_pid": os.getpid()}, timeout=22.0)
            if not info.get("ok"):
                raise AppError(str(info.get("error") or (info.get("call") or {}).get("error") or "通话建立失败"))
        except Exception as exc:  # noqa: BLE001
            self._call_fail(f"建立通话失败：{getattr(exc, 'args', [type(exc).__name__])[0]}")
            return
        self.call["state"] = "listening"
        cap = threading.Thread(target=self._call_capture, daemon=True)
        cap.start()
        self._call_threads.append(cap)
        try:
            while not self._call_stop.is_set():
                self._call_pump()
                time.sleep(0.12)
        finally:
            self._call_release()

    def _call_capture(self):
        rec = self.recorder
        if rec is None:
            self._call_fail("麦克风不可用")
            return
        try:
            rec.reset(True)
        except Exception as exc:  # noqa: BLE001
            self._call_fail(f"麦克风打开失败：{type(exc).__name__}")
            return
        buf = bytearray()
        last_send = 0.0
        while not self._call_stop.is_set():
            try:
                raw = rec.record(20)
            except Exception:
                break
            if raw:
                buf.extend(bytes(raw))
            if len(buf) < 16000:  # 攒够 0.5 秒再发
                time.sleep(0.004)
                continue
            now = time.monotonic()
            chunk = bytes(buf[-16000:])  # 只发最新 0.5 秒，宁可丢旧音频也别积延迟
            buf.clear()
            if now - last_send < 0.45:  # 限速，避免设备回调快于真实时间时灌爆云端
                time.sleep(0.01)
                continue
            if self.call.get("muted") or self.call.get("state") == "speaking":
                continue  # 半双工：模型说话时不把喇叭声喂回去
            last_send = now
            try:
                self.client.pet_action(
                    {"op": "call_feed", "pcm": base64.b64encode(chunk).decode("ascii")}, timeout=8.0,
                )
            except Exception:
                if self._call_stop.is_set():
                    break

    def _call_pump(self):
        try:
            res = self.client.pet_action({"op": "call_take"}, timeout=8.0)
        except Exception:
            return
        if not isinstance(res, dict):
            return
        state = str(res.get("state") or "")
        if state in ("listening", "speaking", "connecting"):
            self.call["state"] = state
        elif state == "error":
            self._call_fail(str(res.get("error") or "云端实时会话出错"))
            return
        for ev in res.get("events") or []:
            et = str(ev.get("type") or "")
            if et == "audio":
                self._call_write_audio(ev.get("pcm_b64") or "")
            elif et == "text":
                self.call["text"] = (str(self.call.get("text") or "") + str(ev.get("text") or ""))[-200:]
            elif et == "turn_end":
                txt = str(ev.get("text") or "").strip()
                if txt:
                    self.call["text"] = txt[-200:]
                    self._push_chat("pet", txt, title="实时通话")
            elif et == "error":
                self._call_fail(str(ev.get("error") or "云端出错"))
                return

    def _call_write_audio(self, pcm_b64):
        if not pcm_b64:
            return
        try:
            pcm = base64.b64decode(str(pcm_b64))
        except (ValueError, TypeError):
            return
        if not pcm:
            return
        with self._call_player_lock:
            proc = self._call_player
            if proc is None or proc.poll() is not None:
                try:
                    proc = subprocess.Popen(
                        ["aplay", "-q", "-D", "plughw:0,1", "-t", "raw", "-f", "S16_LE", "-r", "24000", "-c", "1"],
                        stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True,
                    )
                    self._call_player = proc
                except Exception:
                    return
            try:
                if proc.stdin is not None:
                    proc.stdin.write(pcm)
                    proc.stdin.flush()
            except Exception:
                self._call_player = None

    def _kill_call_player(self):
        with self._call_player_lock:
            proc = self._call_player
            self._call_player = None
        if proc is None:
            return
        with contextlib.suppress(Exception):
            if proc.poll() is None:
                proc.terminate()
            if proc.stdin is not None:
                proc.stdin.close()

    def _call_release(self):
        self._call_stop.set()
        self._kill_call_player()
        with contextlib.suppress(Exception):
            self.client.pet_action({"op": "call_stop"}, timeout=8.0)

    def _call_touch(self, x, y):
        if hit_rect(x, y, CALL_RECT_HANG):
            self.end_call()
            return
        if hit_rect(x, y, CALL_RECT_MUTE):
            self.call["muted"] = not bool(self.call.get("muted"))
            return

    def _tool_hit(self, x, y):
        """3.8 精简工具页：整张卡片都是运行热区（612×96），不再有相邻的小「删」按钮。"""
        tools = self.pet.get("custom_tools") or []
        start = self._page_start(len(tools), TOOLS_PAGE_SIZE, self.tools_page)
        for i in range(min(TOOLS_PAGE_SIZE, max(0, len(tools) - start))):
            cy = TOOL_CARD_Y + i * TOOL_CARD_STEP
            if hit_rect(x, y, (TOOL_CARD_X, cy, TOOL_CARD_W, TOOL_CARD_H)):
                return "run", tools[start + i]
        return None

    def _sched_hit(self, x, y):
        scheds = self.pet.get("schedules") or []
        start = self._page_start(len(scheds), SCHED_PAGE_SIZE, self.sched_page)
        for i in range(min(SCHED_PAGE_SIZE, max(0, len(scheds) - start))):
            cy = 80 + i * 72
            if hit_rect(x, y, (398, cy + 11, 86, 44)):
                return "toggle", scheds[start + i]
            if hit_rect(x, y, (492, cy + 11, 50, 44)):
                return "del", scheds[start + i]
        return None

    def _chat_touch(self, x, y):
        if hit_rect(x, y, RECTS["chat_page_up"]):
            self.chat_scroll = min(self._chat_max_scroll(), self.chat_scroll + 150)
            return
        if hit_rect(x, y, RECTS["chat_page_down"]):
            self.chat_scroll = max(0, self.chat_scroll - 150)
            return
        if hit_rect(x, y, RECTS["chat_clear"]):
            self.chat_messages = []
            self.chat_scroll = 0
            self._chat_layout_key = None
            self.set_dialog("对话已清空", "屏幕上的对话气泡清空啦，后台记忆和工具都还在～")
            return
        if hit_rect(x, y, RECTS["chat_speak"]) or hit_rect(x, y, RECTS["chat_speak_bottom"]):
            self.speak_text(self._last_pet_text()[:180])
            return
        if hit_rect(x, y, RECTS["chat_latest"]):
            self.chat_scroll = 0
            return
        if hit_rect(x, y, RECTS["chip_status"]):
            self.execute_intent({"kind": "chat", "text": "看看系统状态"})
            return
        if hit_rect(x, y, RECTS["chip_photo"]):
            self.execute_intent({"kind": "photo"})
            return
        if hit_rect(x, y, RECTS["chip_social"]):
            self.execute_intent({"kind": "social", "social_kind": "visit"})
            return
        if hit_rect(x, y, RECTS["chip_vision"]):
            self.execute_intent({"kind": "vision_start"})
            return

    def _live_touch(self, x, y):
        if hit_rect(x, y, RECTS["live_snap"]):
            self._snap_live_frame()
            return
        if hit_rect(x, y, RECTS["live_ask"]):
            self._live_ask()
            return
        if hit_rect(x, y, RECTS["live_close"]):
            self.switch_view("home")
            return

    def _tools_touch(self, x, y):
        if self.tool_result and hit_rect(x, y, TOOLS_RESULT_RECT):
            self.tool_result = None
            return
        if hit_rect(x, y, RECTS["tools_manage"]):
            self.tool_result = None
            self.tool_mgr_page = 0
            self.sheet = {"kind": "toolmgr"}
            return
        tools = list(self.pet.get("custom_tools") or [])
        pages = max(1, (len(tools) + TOOLS_PAGE_SIZE - 1) // TOOLS_PAGE_SIZE)
        if hit_rect(x, y, RECTS["tools_page_up"]):
            self.tool_result = None
            self.tools_page = max(0, min(self.tools_page, pages - 1) - 1)
            return
        if hit_rect(x, y, RECTS["tools_page_down"]):
            self.tool_result = None
            self.tools_page = min(pages - 1, min(self.tools_page, pages - 1) + 1)
            return
        if hit_rect(x, y, RECTS["tool_add_preset"]):
            self.tool_result = None
            self.sheet = {"kind": "tooladd"}
            return
        if hit_rect(x, y, RECTS["tools_add_ext"]):
            self.tool_result = None
            self._open_ext_setup_sheet()
            return
        hit = self._tool_hit(x, y)
        if not hit:
            return
        _act, tool = hit
        name = str(tool.get("name") or "")
        tid = str(tool.get("id") or name)
        self.tool_result = None
        if self.busy_op is not None:
            self.tool_result = {
                "title": "稍等一下",
                "ok": False,
                "text": f"正在执行「{self.busy_label}」，完成后再点一次～",
                "ts": time.monotonic(),
            }
            return
        self._tool_running = {"id": tid, "name": name, "since": time.monotonic()}
        started = self._worker_call(
            "运行工具",
            lambda tid=tid: self.client.pet_action({"op": "tool_run", "name": tid, "ui_pid": os.getpid()}, timeout=30.0),
        )
        if not started:
            self._tool_running = None

    def _sched_touch(self, x, y):
        scheds = list(self.pet.get("schedules") or [])
        pages = max(1, (len(scheds) + SCHED_PAGE_SIZE - 1) // SCHED_PAGE_SIZE)
        if hit_rect(x, y, RECTS["sched_page_up"]):
            self.sched_page = max(0, min(self.sched_page, pages - 1) - 1)
            return
        if hit_rect(x, y, RECTS["sched_page_down"]):
            self.sched_page = min(pages - 1, min(self.sched_page, pages - 1) + 1)
            return
        if hit_rect(x, y, RECTS["sched_chip1"]):
            self._worker_call("添加任务", lambda: self.client.pet_action({"op": "schedule_add", "kind": "daily", "time": "08:00", "title": "每天汇报状态", "prompt": "用一句话汇报当前设备温度、内存和链路状态。", "ui_pid": os.getpid()}, timeout=12.0))
            return
        if hit_rect(x, y, RECTS["sched_chip2"]):
            self._worker_call("添加任务", lambda: self.client.pet_action({"op": "schedule_add", "kind": "interval", "every_min": 30, "title": "定时巡检", "prompt": "检查温度和内存；只有温度超过 70℃ 才提醒我，否则只回一句“一切正常”。", "ui_pid": os.getpid()}, timeout=12.0))
            return
        if hit_rect(x, y, RECTS["sched_chip3"]):
            self._worker_call("添加任务", lambda: self.client.pet_action({"op": "schedule_add", "kind": "daily", "time": "21:30", "title": "提醒休息", "prompt": "提醒主人喝水、起来活动一下、准备休息。", "ui_pid": os.getpid()}, timeout=12.0))
            return
        hit = self._sched_hit(x, y)
        if not hit:
            return
        act, s = hit
        sid = str(s.get("id") or s.get("title") or "")
        if act == "toggle":
            new_val = not bool(s.get("enabled", True))
            self._worker_call("定时开关", lambda: self.client.pet_action({"op": "schedule_toggle", "id": sid, "enabled": new_val, "ui_pid": os.getpid()}, timeout=10.0))
        elif act == "del":
            self._worker_call("删除定时", lambda: self.client.pet_action({"op": "schedule_remove", "id": sid, "ui_pid": os.getpid()}, timeout=10.0))

    # --------------------------------------------------- 3.0 设备桥（并入「设备」Tab）
    def _peer_id(self):
        peers = self.bridge.get("peers") or []
        if peers:
            return str(peers[0])
        return str(self.target_peer or "b")

    def _set_bridge_result(self, title, body, ok=True):
        self.bridge_result = {"title": str(title or "")[:30], "body": str(body or "")[:160], "ok": bool(ok), "ts": time.time()}

    def _bridge_call(self, action, text=""):
        """从「设备」页按钮或语音意图触发一次跨板桥接动作（worker 互斥，结果经 _inbox 回到主线程）。"""
        peer = self._peer_id()
        labels = {
            "ping": "桥·测试连通", "info": "桥·系统信息", "capture": "桥·对端拍照",
            "led_toggle": "桥·补光灯", "ai_auto": "桥·AI 互聊", "ai_chat": "桥·问对端AI",
        }
        label = labels.get(action)
        if not label:
            return

        if action == "ai_auto":
            def _job():
                return self._ai_auto_job(peer)
        elif action == "ai_chat":
            prompt = " ".join(str(text or "").split()).strip()[:300]
            if not prompt:
                self.set_dialog("要问对端 AI 什么？", "说「问对端AI：你好」或在对话页输入；点按钮会先问一句自我介绍。")
                return

            def _job():
                payload, elapsed = self.client.call_peer(peer, "ai.chat", {"message": prompt})
                if isinstance(payload, dict):
                    reply = " ".join(str(payload.get("reply") or "").split())
                else:
                    reply = " ".join(str(payload or "").split())
                return {
                    "ok": True, "title": f"对端 {peer} 的 AI 回复",
                    "body": reply[:400] or "对端 AI 返回了空内容，请重试。", "elapsed": elapsed, "peer": peer,
                }
        else:
            spec = {
                "ping": ("ping", {"message": "pineapet"}),
                "info": ("sys.info", {}),
                "capture": ("camera.capture", {"width": 320, "quality": 72, "inline": True}),
                "led_toggle": ("led.set", {"on": not self.led_on}),
            }[action]
            tool, args = spec
            if action == "led_toggle":
                self.led_on = not self.led_on  # 乐观切换；失败/未启动时回滚

            def _job():
                payload, elapsed = self.client.call_peer(peer, tool, args)
                return {"ok": True, "payload": payload, "elapsed": elapsed, "peer": peer}

        if not self._worker_call(label, _job, kind="bridge"):
            if action == "led_toggle":
                self.led_on = not self.led_on  # 没抢到 worker，回滚乐观切换
            return
        if action == "led_toggle":
            self._set_bridge_result("正在切换补光灯", f"对端 {peer} · 请求已发出…", ok=True)

    def _ai_auto_job(self, peer, rounds=2):
        """本端 AI ⇄ 对端 AI 交替对话若干轮（与 DeviceBridge 2.x AI 互聊一致）。"""
        local_history = []
        peer_history = []
        lines = []
        for idx in range(1, max(1, min(int(rounds), 4)) + 1):
            prompt = (
                "请主动向对端设备的 AI 助手打个招呼，并提出一个轻松的话题开始对话。只输出你要对对方说的话，简短自然，不超过40字。"
                if idx == 1 else "请简短回应对方刚才的话，并继续对话。只输出你要对对方说的话，简短自然，不超过40字。"
            )
            try:
                lp = self.client.local_ai_chat(prompt, history=local_history)
            except PeerError as exc:
                raise AppError(local_ai_error_text(exc.raw)) from None
            local_text = " ".join(str((lp or {}).get("reply") or "").split())[:200] if isinstance(lp, dict) else " ".join(str(lp or "").split())[:200]
            if not local_text:
                raise AppError("本端 AI 返回空内容，请重试。")
            payload, _elapsed = self.client.call_peer(peer, "ai.chat", {"message": local_text, "history": peer_history})
            if isinstance(payload, dict):
                peer_text = " ".join(str(payload.get("reply") or "").split())[:200]
            else:
                peer_text = " ".join(str(payload or "").split())[:200]
            if not peer_text:
                raise AppError("对端 AI 返回空内容，请重试。")
            lines.append(f"我：{local_text}\n对端：{peer_text}")
            local_history.extend([{"role": "assistant", "content": local_text}, {"role": "user", "content": peer_text}])
            peer_history.extend([{"role": "user", "content": local_text}, {"role": "assistant", "content": peer_text}])
            local_history = local_history[-8:]
            peer_history = peer_history[-8:]
        return {"ok": True, "title": f"AI 互聊完成 · 对端 {peer}", "body": "\n\n".join(lines)[:900], "peer": peer}

    def _refresh_bridge_status(self):
        def _job():
            self.client.ensure_agent()
            st = self.client.pet_get(f"/pet/status?pid={os.getpid()}", timeout=4.0)
            info = self.client.health(0.8) or {}
            return {"ok": True, "status": st, "harness": list(info.get("harness_tools") or [])}
        self._worker_call("桥·刷新", _job, kind="bridge")

    def _handle_bridge_result(self, label, result, err):
        action = {
            "桥·测试连通": "ping", "桥·系统信息": "info", "桥·对端拍照": "capture",
            "桥·补光灯": "led_toggle", "桥·AI 互聊": "ai_auto", "桥·问对端AI": "ai_chat",
        }.get(label, "")
        mode = str(self.bridge.get("mode") or "hub")
        if err is not None:
            title, body = format_peer_error(err, mode)
            if action == "led_toggle":
                self.led_on = not self.led_on  # 对端未确认执行，回滚乐观切换
            self._set_bridge_result(title, body, ok=False)
            self.set_dialog(title, body, title[:16])
            return
        if not isinstance(result, dict):
            return

        if label == "桥·刷新":
            st = result.get("status")
            if isinstance(st, dict) and st.get("ok") and isinstance(st.get("pet"), dict):
                self.pet = st["pet"]
                self.bridge = st.get("bridge") or {}
                self.ai_info = st.get("ai") or {}
                self.remote_info = st.get("remote") or {}
                self.connected = True
                self.status_error = ""
                peers = self.bridge.get("peers") or []
                if peers and self.target_peer not in peers:
                    self.target_peer = str(peers[0])
            link_ok = bool(self.bridge.get("link_online"))
            mode_txt = "直连" if str(self.bridge.get("mode") or "hub") == "direct" else "中继"
            peers_txt = "、".join(str(p) for p in (self.bridge.get("peers") or [])) or "未配置"
            dev = str(self.bridge.get("device_id") or "?")
            body = f"{mode_txt} · 链路{'在线' if link_ok else '离线'} · 对端 {peers_txt} · 可调用 {len(result.get('harness') or [])} 项"
            self._set_bridge_result(f"状态已刷新 · 本机 {dev}", body, ok=link_ok)
            return

        peer = str(result.get("peer") or self._peer_id())
        if action in ("ping", "info", "capture", "led_toggle"):
            title, body = format_bridge_result(action, result.get("payload"), peer=peer, elapsed_ms=result.get("elapsed"))
            payload = result.get("payload")
            if action == "led_toggle" and isinstance(payload, dict) and "on" in payload:
                self.led_on = bool(payload.get("on"))
        else:
            title = str(result.get("title") or "操作完成")
            body = str(result.get("body") or "")

        self._set_bridge_result(title, body, ok=True)
        self.set_dialog(title, body[:120], title[:16])
        self._push_chat("pet", f"{title}\n{body}"[:500], title="设备桥")

        if action == "capture":
            payload = result.get("payload") if isinstance(result.get("payload"), dict) else {}
            encoded = payload.get("image_base64")
            if isinstance(encoded, str) and encoded:
                try:
                    jpg = base64.b64decode(encoded, validate=True)
                    if jpg[:2] == b"\xff\xd8" and jpg[-2:] == b"\xff\xd9" and len(jpg) <= 4 * 1024 * 1024:
                        Path(BRIDGE_PREVIEW_PATH).write_bytes(jpg)
                        self._load_preview(BRIDGE_PREVIEW_PATH)
                except Exception as exc:  # noqa: BLE001
                    print(f"[bridge] peer capture decode failed: {type(exc).__name__}", flush=True)
            if self.preview_img is not None and self.preview_path == BRIDGE_PREVIEW_PATH:
                self._spawn_anim("star", 8)
                self.switch_view("home")  # 复用陪伴页舞台预览对端照片

    def _bridge_touch(self, x, y):
        if hit_rect(x, y, RECTS["b_ping"]):
            self._bridge_call("ping")
            return
        if hit_rect(x, y, RECTS["b_info"]):
            self._bridge_call("info")
            return
        if hit_rect(x, y, RECTS["b_capture"]):
            self._bridge_call("capture")
            return
        if hit_rect(x, y, RECTS["b_led"]):
            self._bridge_call("led_toggle")
            return
        if hit_rect(x, y, RECTS["b_ai_auto"]):
            self._bridge_call("ai_auto")
            return
        if hit_rect(x, y, RECTS["b_ai_chat"]):
            self._bridge_call("ai_chat", text="你好，请用一句话介绍一下你自己。")
            return
        if hit_rect(x, y, RECTS["b_refresh"]):
            self._refresh_bridge_status()
            return

    def handle_touch(self, x, y, down, pressed, released):
        # 确认弹窗模态：只响应弹窗内按钮，避免误触底层按钮绕过确认
        if self.pending:
            if pressed:
                top = self.pending[0]
                cid = str(top.get("confirm_id") or "")
                if hit_rect(x, y, MODAL_APPROVE) and cid:
                    ok_start = self._worker_call("确认执行", lambda cid=cid: self.client.pet_action({"op": "approve", "confirm_id": cid, "ui_pid": os.getpid()}, timeout=58.0))
                    if ok_start:
                        self.pending = [p for p in self.pending if str(p.get("confirm_id") or "") != cid]
                elif hit_rect(x, y, MODAL_REJECT) and cid:
                    ok_start = self._worker_call("取消确认", lambda cid=cid: self.client.pet_action({"op": "reject", "confirm_id": cid, "ui_pid": os.getpid()}, timeout=10.0))
                    if ok_start:
                        self.pending = [p for p in self.pending if str(p.get("confirm_id") or "") != cid]
            return

        # 实时通话浮层模态：只响应挂断/静音，避免误触底层按钮
        if self.call.get("on"):
            if pressed:
                self._call_touch(x, y)
            return

        # 3.1 抽屉弹窗模态：只响应抽屉内选项，点面板外或 × 关闭
        if self.sheet:
            if pressed:
                self._sheet_touch(x, y)
            return

        if released and self.recording:
            self.finish_recording()
            return

        # 3.5 左右滑动翻页：按下时在非控件区域记录起点，松手时按位移判定翻页（与点按互不干扰）
        if released:
            self._finish_swipe()
            return

        if not pressed:
            return

        now = time.monotonic()
        if self._swipe_begin(x, y, now):
            # 起点位于空白/非控件区域：本次按下只作为滑动候选，不触发任何控件动作
            return
        if now < self.swipe_lock_until:
            # 刚滑动切页后的 200ms 内屏蔽点按，防止手指抬起瞬间误触新页面按钮
            return

        # 底部滑动指示条：左右箭头（点按切上一页/下一页；主路径仍是左右滑动）
        if hit_rect(x, y, SWIPE_PREV_RECT):
            self._swipe_page(-1)
            return
        if hit_rect(x, y, SWIPE_NEXT_RECT):
            self._swipe_page(1)
            return

        # 按住说话（陪伴页 mic / 对话页 chat_mic）
        if self.view == "home" and hit_rect(x, y, RECTS["mic"]):
            self.start_recording()
            return
        if self.view == "chat" and hit_rect(x, y, RECTS["chat_mic"]):
            self.start_recording()
            return

        if self.view == "chat":
            self._chat_touch(x, y)
            return
        if self.view == "live":
            self._live_touch(x, y)
            return
        if self.view == "tools":
            self._tools_touch(x, y)
            return
        if self.view == "sched":
            self._sched_touch(x, y)
            return
        if self.view == "bridge":
            self._bridge_touch(x, y)
            return

        # ---------- 陪伴（Home）视图 ----------
        if self.preview_img is not None and hit_rect(x, y, RECTS["close_preview"]):
            self.preview_img = None
            self.preview_until = 0.0
            return
        if hit_rect(x, y, RECTS["inbox_btn"]) and int(self.pet.get("unread") or 0) > 0:
            self.sheet = {"kind": "inbox"}
            return
        if self.preview_img is None and hit_rect(x, y, RECTS["more_btn"]):
            self.sheet = {"kind": "more"}
            return
        if self.preview_img is None and hit_rect(x, y, RECTS["dossier_btn"]):
            self.sheet = {"kind": "dossier"}
            return

        # 悬浮 Dock 上 4 个圆形照顾键：点击只弹底部操作抽屉，具体动作在抽屉里选（喂食 / 玩耍 / 训练 / 睡觉）
        for key in ("feed", "play", "train", "sleep"):
            if hit_rect(x, y, RECTS[key]):
                self.sheet = {"kind": key}
                return
        if self.preview_img is None and pet_hit_test(x, y):
            self._do_care("pat", "nut", "抚摸")
            self._spawn_anim("heart", 5)
            return

    # ------------------------------------------------- 3.5 左右滑动翻页
    def track_touch(self, x, y, down):
        """主循环每帧调用：按住期间的坐标持续记录，松手帧坐标不可靠时仍能拿到真实终点。"""
        if down and self._swipe_from is not None:
            self._swipe_last = (int(x), int(y))

    def _swipe_start_allowed(self, x, y):
        """按下位置是否适合作为滑动起点：避开顶栏、滑动条箭头、当前页所有可点控件和宠物身体。"""
        if y < 46:
            return False
        if hit_rect(x, y, SWIPE_PREV_RECT) or hit_rect(x, y, SWIPE_NEXT_RECT):
            return False
        view = self.view if self.view in PAGE_LABELS else "home"
        for key in VIEW_RECTS.get(view, ()):
            if key == "stats_card":
                continue  # 状态条只是展示，没有点击动作，允许从这里起滑
            if hit_rect(x, y, RECTS[key]):
                return False
        if view == "tools":
            # 工具页：大卡片整卡可点运行，结果浮层也可点按关闭；都要排除，避免被当成滑动起点
            for i in range(TOOLS_PAGE_SIZE):
                if hit_rect(x, y, (TOOL_CARD_X, TOOL_CARD_Y + i * TOOL_CARD_STEP, TOOL_CARD_W, TOOL_CARD_H)):
                    return False
            if self.tool_result and hit_rect(x, y, TOOLS_RESULT_RECT):
                return False
        if view == "sched":
            # 列表卡片上的动态按钮（开关/删除）不在 RECTS 里，整卡排除以免按下被吞掉
            for i in range(SCHED_PAGE_SIZE):
                if hit_rect(x, y, (14, 80 + i * 72, 552, 66)):
                    return False
        if view == "home" and self.preview_img is None and pet_hit_test(x, y):
            return False  # 宠物身体热区按下即抚摸，不作为滑动起点以免同时触发
        return True

    def _swipe_begin(self, x, y, now):
        self._swipe_from = None
        self._swipe_last = None
        if not self._swipe_start_allowed(x, y):
            return False
        self._swipe_from = (int(x), int(y), float(now))
        self._swipe_last = (int(x), int(y))
        return True

    def _finish_swipe(self):
        start = self._swipe_from
        last = self._swipe_last
        self._swipe_from = None
        self._swipe_last = None
        if not start or not last:
            return False
        x0, y0, t0 = start
        dx, dy = last[0] - x0, last[1] - y0
        if time.monotonic() - t0 > SWIPE_MAX_SEC:
            return False
        if abs(dx) < SWIPE_MIN_DX or abs(dx) <= SWIPE_SLOPE * abs(dy):
            return False
        return self._swipe_page(-1 if dx > 0 else 1)

    def _swipe_page(self, step):
        """按页面顺序切到上一页(-1)/下一页(+1)；到边界不循环。切页后 200ms 内屏蔽点按防误触。"""
        view = self.view if self.view in PAGE_LABELS else "home"
        idx = PAGE_ORDER.index(view) + int(step)
        if idx < 0 or idx >= len(PAGE_ORDER):
            return False
        self.switch_view(PAGE_ORDER[idx])
        self.swipe_lock_until = time.monotonic() + 0.2
        return True

    def handle_touch_quit(self):
        self.stop = True

    # ------------------------------------------------------------- advance
    def advance(self):
        now = time.monotonic()
        processed = 0
        while processed < 80:
            try:
                item = self._inbox.get_nowait()
            except queue.Empty:
                break
            processed += 1
            try:
                if not isinstance(item, tuple) or not item:
                    continue
                if item[0] == "asr_done":
                    heard = str(item[1] or "").strip()
                    if heard:
                        self.execute_intent(parse_pet_command(heard), from_voice=True)
                    else:
                        # 没识别出文字不能静默吞掉（否则用户以为说了没反应）
                        self.set_dialog("没听清", "刚刚没听清，再说一次试试～可以说“打开应用商店”“每天早上7点叫我起床”。")
                elif item[0] == "asr_err":
                    self.set_dialog("没听清，再试一次吧", str(item[1])[:80])
                elif item[0] == "rec_err":
                    self.recording = False
                    self._rec_stop.set()
                    self.set_dialog("录音中断", str(item[1])[:80])
                elif item[0] == "rec_max":
                    self.finish_recording()
                elif item[0] == "tts_fail":
                    self.set_dialog("声音播放提示", item[1])
                else:
                    self._process_item(item)
            except Exception as exc:
                self.status_error = f"事件处理异常: {type(exc).__name__}"[:60]
            if self.stop:
                break

        # 粒子与预览超时清理
        self.particles = [p for p in self.particles if now - p["born"] < p["life"]]
        self._pump_bubble()
        if self.preview_img is not None and now > self.preview_until:
            self.preview_img = None
        if self._audio_proc is not None and now > self._audio_deadline:
            self._stop_audio()
        if self.live_note and now > self.live_note_until:
            self.live_note = ""
        if self.view == "live" and self.live_cam is not None:
            self._poll_live_frame()

        if isinstance(self.tool_result, dict) and now - float(self.tool_result.get("ts") or 0) > 90.0:
            self.tool_result = None
        if self.busy_op is not None and now - self.busy_since > 62.0:
            # 超时保护：worker 仍在后台时允许界面恢复可操作（结果回来时忽略旧 busy）
            self.busy_op = None
            self.busy_label = ""
            self.set_dialog("等得有点久", "上一步响应超时了，你可以再试一次或先做别的互动。")
        # 忙的时候排进来的那句话，等上一件事结束后自动接上处理
        self._drain_queued_chat()

    # ------------------------------------------------------------- render
    # ------------------------------------------------------------ render
    def _scene_state(self):
        sc = self.pet.get("scene") if isinstance(self.pet, dict) else None
        return sc if isinstance(sc, dict) else {}

    def _scene_ai(self):
        ai = self._scene_state().get("ai")
        return ai if isinstance(ai, dict) else {}

    def _ai_scene_active(self):
        """当前是否有可展示的云端 AI 场景（状态 ready + 路径 + 未过期）。"""
        ai = self._scene_ai()
        if str(ai.get("status") or "") != "ready":
            return False
        path = str(ai.get("path") or "")
        if not path:
            return False
        try:
            exp = float(ai.get("expires_ts") or 0)
        except (TypeError, ValueError):
            exp = 0.0
        return not (exp > 0 and time.time() >= exp)

    def _ai_scene_image(self):
        """按 path 懒加载整幅 AI 场景图为 612×340；加载失败/过期返回 None（自动回退本地季节主题）。"""
        if not self._ai_scene_active() or M_IMG is None:
            return None
        path = str(self._scene_ai().get("path") or "")
        if not path:
            return None
        if self._ai_scene_img_key == path and self._ai_scene_img is not None:
            return self._ai_scene_img
        now = time.monotonic()
        if self._ai_scene_img_tried_path == path and (now - self._ai_scene_img_tried_ts) < 4.0:
            return None
        self._ai_scene_img_tried_path = path
        self._ai_scene_img_tried_ts = now
        try:
            img = M_IMG.load(path)
            if img is None:
                raise ValueError("load failed")
            sw, sh = int(RECTS["stage"][2]), int(RECTS["stage"][3])
            try:
                img = img.resize(sw, sh)
            except Exception:
                pass
            self._ai_scene_img = img
            self._ai_scene_img_key = path
            return img
        except Exception:
            self._ai_scene_img = None
            self._ai_scene_img_key = ""
            return None

    def _reset_ai_scene_cache(self):
        self._ai_scene_img = None
        self._ai_scene_img_key = ""
        self._ai_scene_img_tried_path = ""
        self._ai_scene_img_tried_ts = 0.0

    def _patch_scene_ai(self, patch):
        """把 scene 事件里的 AI 场景字段写回本地快照（同时更新 scene 主题等）。"""
        if not isinstance(self.pet, dict):
            return
        sc = self.pet.get("scene")
        if not isinstance(sc, dict):
            sc = {}
            self.pet["scene"] = sc
        ai = sc.get("ai")
        if not isinstance(ai, dict):
            ai = {}
            sc["ai"] = ai
        old_path = str(ai.get("path") or "")
        ai.update(patch or {})
        new_path = str(ai.get("path") or "")
        if new_path != old_path:
            self._reset_ai_scene_cache()

    def _scene_theme(self, ts=None):
        return resolve_scene_theme(self._scene_state().get("theme_override"), ts)

    def _snowman_built(self, theme=None):
        ts = float(self._scene_state().get("snowman") or 0)
        if ts <= 0:
            return False
        # 雪人只在冬季主题显示，换到春夏秋自动隐藏（不破坏已存记录，切回冬天还能看到）
        return str(theme or self._scene_theme()).startswith("winter_")

    def _season_play_info(self):
        """按当前场景主题给出「玩耍」抽屉里的季节限定玩法（仍复用 play 动作，不新增照顾 op）。"""
        theme = self._scene_theme()
        parts = theme.split("_", 1)
        season = parts[0]
        daypart = parts[1] if len(parts) > 1 else "day"
        if season == "winter":
            return {"title": "堆雪人", "desc": "滚雪球堆个雪人 · 心情 +14 · 精力 -8 · 松果币 +1",
                    "tag": "冬季限定", "scene": "snowman", "icon": "play"}
        if season == "spring":
            return {"title": "追花瓣", "desc": "在花瓣雨里转圈圈 · 心情 +14 · 精力 -8 · 松果币 +1",
                    "tag": "春季限定", "scene": "petals", "icon": "play"}
        if season == "summer":
            night = daypart in ("night", "dusk")
            return {"title": "扑萤火虫" if night else "追蝴蝶",
                    "desc": ("和萤火虫捉迷藏 · 心情 +14 · 精力 -8 · 松果币 +1" if night
                             else "在花丛边追蝴蝶 · 心情 +14 · 精力 -8 · 松果币 +1"),
                    "tag": "夏夜限定" if night else "夏季限定",
                    "scene": "fireflies" if night else "butterflies", "icon": "play"}
        return {"title": "扫落叶", "desc": "踩着落叶堆打滚 · 心情 +14 · 精力 -8 · 松果币 +1",
                "tag": "秋季限定", "scene": "leaves", "icon": "play"}

    def _scene_face(self, t):
        if self.recording:
            return "listening"
        fx = self.scene_fx if isinstance(self.scene_fx, dict) else None
        if fx and t < float(fx.get("start") or 0) + float(fx.get("dur") or 0):
            if fx.get("kind") == "snowball_hit":
                return "tired"
            if fx.get("kind") == "snowball_throw":
                return "excited"
        cheering = (self.cheer_until - t) > 0
        chewing = (self.chewing_until - t) > 0
        if chewing:
            return "hungry"
        face = str(self.pet.get("mood_face") or "happy")
        face = _SCENE_ALIASES.get(face, face)
        life_face = str((self.life or {}).get("face") or "")
        if life_face in _SCENE_FACES and t < float((self.life or {}).get("until") or 0):
            face = life_face
        if cheering and face not in ("sleepy", "tired"):
            face = "excited"
        if face not in _SCENE_FACES:
            face = "happy" if not self.pet.get("resting") else "sleepy"
        if face in ("happy", "calm") and (t % 4.2) < 0.13:
            face = "blink"
        return face

    def _base_signature(self, t):
        return (
            str(self.pet.get("name")), int(self.pet.get("level") or 1),
            str(self.pet.get("stage_name")), int(self.pet.get("nuts") or 0),
            int(self.pet.get("satiety") or 0), int(self.pet.get("mood") or 0),
            int(self.pet.get("energy") or 0), int(self.pet.get("affection") or 0),
            int(self.pet.get("xp") or 0), int(self.pet.get("xp_need") or 0),
            round(float(self.pet.get("xp_ratio") or 0), 4),
            bool(self.pet.get("resting")), int(self.pet.get("form") or 1),
            self._scene_theme(),
            str(self._scene_ai().get("status") or ""), self._ai_scene_active(),
            str(self._scene_ai().get("path") or ""),
            int(self.pet.get("friend_count") or 0), str(self.pet.get("top_skill")),
            str(self.pet.get("next_stage")), str(self.pet.get("mood_label")),
            bool(self.connected), bool(self.bridge.get("link_online")),
            str(self.bridge.get("mode")), str(self.target_peer or ""),
            len(self.bridge.get("peers") or []), bool(self.ai_info.get("configured")),
            str(self.voice.state), int(self.voice.loading_seconds()) if self.voice.state == "loading" else -1,
            bool(self.recorder is None),
            bool(self.recording),
            str(self.busy_op or ""), str(self.busy_label or ""),
            int(t - self.busy_since) if self.busy_op else -1,
            self.title[:26], self.reply, bool(self.pending),
        )

    def _paint_background(self, dst, p):
        bg_img = _asset_single("bg.jpg")
        if bg_img is not None:
            try:
                dst.draw_image(0, 0, bg_img)
                return
            except Exception:
                pass
        dst.draw_rect(0, 0, SCREEN_W, SCREEN_H, p["bg"], -1)

    def _paint_base_canvas(self, g, p, t):
        """陪伴页静态底板：背景 + 顶栏 + 舞台卡片/静态信息/状态条/悬浮 Dock + 底部滑动指示条；动态层（精灵、气泡）另画。"""
        self._paint_background(g, p)
        self._render_header(g, p)
        self._render_home_body(g, p, t)
        self._render_swipe_bar(g, p)

    def _paint_screen(self, dst, p, t):
        """直绘整屏（任意视图）；默认视图为 home。"""
        self._paint_background(dst, p)
        self._render_header(dst, p)
        view = self.view if self.view in PAGE_LABELS else "home"
        if view == "chat":
            self._render_chat_view(dst, p, t)
        elif view == "live":
            self._render_live_view(dst, p, t)
        elif view == "tools":
            self._render_tools_view(dst, p, t)
        elif view == "sched":
            self._render_sched_view(dst, p, t)
        elif view == "bridge":
            self._render_bridge_view(dst, p, t)
        else:
            self._render_home_body(dst, p, t)
            if self.preview_img is None:
                self._render_stage_live(dst, p, t)
                self._render_stage_badges(dst, p, time.monotonic())
        self._render_swipe_bar(dst, p)

    def _get_cached_base(self, dst, p, t):
        cache_img = getattr(self, "_base_cache_img", None)
        if cache_img is None:
            try:
                fmt = getattr(M_IMG, "FMT_RGB888", None)
                cache_img = M_IMG.Image(SCREEN_W, SCREEN_H, fmt) if fmt is not None else M_IMG.Image(SCREEN_W, SCREEN_H)
                cache_img.draw_rect(0, 0, SCREEN_W, SCREEN_H, p["bg"], -1)
                self._base_cache_img = cache_img
                self._base_cache_sig = None
            except Exception:
                self._base_cache_img = False
                return None
        if not cache_img:
            return None
        sig = self._base_signature(t)
        if sig != getattr(self, "_base_cache_sig", None):
            self._paint_base_canvas(cache_img, p, t)
            self._base_cache_sig = sig
        return cache_img

    def render(self, dst):
        p = pal()
        t = time.monotonic()
        # 仅在陪伴页、真机画布、非录音/非照片预览时启用静态底板缓存；其余视图保持全量直绘。
        if hasattr(dst, "to_jpeg") and self.view == "home" and not self.recording and self.preview_img is None:
            base = self._get_cached_base(dst, p, t)
            if base is not None:
                try:
                    dst.draw_image(0, 0, base)
                    self._render_stage_live(dst, p, t)
                    self._render_stage_badges(dst, p, time.monotonic())
                    if self.call.get("on"):
                        self._render_call(dst, p, t)
                    elif self.pending:
                        self._render_modal(dst, p)
                    elif self.sheet:
                        self._render_sheet(dst, p)
                    return
                except Exception:
                    self._base_cache_img = False

        self._paint_screen(dst, p, t)
        if self.call.get("on"):
            self._render_call(dst, p, t)
        elif self.pending:
            self._render_modal(dst, p)
        elif self.sheet:
            self._render_sheet(dst, p)

    def _render_call(self, dst, p, t):
        round_rect(dst, 0, 0, 640, 480, 0, p["deep"])
        st = str(self.call.get("state") or "connecting")
        label = {
            "connecting": "正在接通…",
            "listening": "我在听",
            "speaking": "我在说",
            "closed": "已挂断",
            "error": "出错了",
        }.get(st, st)
        accent = p["mint"] if st == "listening" else (p["amber"] if st == "speaking" else p["sky"])
        if st == "error":
            accent = p["red"]
        elapsed = int(max(0.0, t - float(self.call.get("started") or t)))
        draw_center(dst, 320, 40, "实时 AI 通话", p["text"], "pet18")
        draw_center(dst, 320, 66, f"{elapsed // 60:02d}:{elapsed % 60:02d} · {label}", accent, "pet14")

        # 呼吸圈 + 宠物头像
        pulse = 1.0 + 0.06 * math.sin(t * 3.2)
        radius = int(78 * pulse)
        acc_rgb = PALETTE_RGB.get(st and {"listening": "mint", "speaking": "amber", "error": None}.get(st) or "sky", PALETTE_RGB["sky"])
        dst.draw_circle(320, 186, radius + 10, accent, 3)
        dst.draw_circle(320, 186, radius + 20, pal_color(mix_rgb(acc_rgb, (0, 0, 0), 0.55)), 1)
        # scale 0.82：保证高形态宠物脚下的能量环也落在呼吸圈内，不压到下方字幕卡
        draw_pet_character(dst, p, 320, 186, form=max(1, min(4, int((self.pet or {}).get("form") or 1))),
                           face="happy" if st != "error" else "sleepy", t=t, scale=0.82)

        text = str(self.call.get("text") or "").strip()
        if st == "error":
            text = str(self.call.get("err") or "云端实时会话断了")
        if text:
            draw_card(dst, 40, 292, 560, 64, 14, p["panel"], p["border_soft"], 1)
            draw_text(dst, 58, 308, text[:34], p["text"], "pet14")
            if len(text) > 34:
                draw_text(dst, 58, 330, text[34:68], p["muted"], "pet14")
        else:
            hint = {"listening": "直接说话就行，我一开口你就打断我～",
                    "speaking": "我在说，随时打断我",
                    "connecting": "稍等一下…"}.get(st, "稍等一下…")
            draw_center(dst, 320, 306, hint, p["muted"], "pet14")

        muted = bool(self.call.get("muted"))
        draw_button(dst, CALL_RECT_MUTE, "已静音" if muted else "静音", p,
                    fill=p["amber"] if muted else p["panel"], border=p["border_soft"])
        draw_button(dst, CALL_RECT_HANG, "挂断", p, fill=p["red"], border=p["red"], label_color=p["white"])

    def _render_header(self, dst, p):
        """3.5 轻量顶栏（36px 高）：徽章 + 名字 + Lv 胶囊 + 阶段名（小字）｜右侧 松果币 + 在线状态。
        设备桥与退出不再占顶栏：设备是第 6 个滑动页（或语音说「打开设备桥」），退出收进「更多」抽屉。"""
        x, y, w, h = 8, 6, 624, 36
        draw_shadow_card(dst, x, y, w, h, 12, p["panel"], p["border_soft"], shadow=True, shadow_dy=2)
        badge = _asset_single("badge.png")
        drew_badge = False
        if badge is not None:
            try:
                dst.draw_image(10, 6, badge)
                drew_badge = True
            except Exception:
                drew_badge = False
        if not drew_badge:
            dst.draw_circle(28, 24, 14, p["gold"], -1)
            draw_center(dst, 28, 16, "果", p["orange_dark"], "pet14")

        name = str(self.pet.get("name") or "果仔")[:3]
        lv = int(self.pet.get("level") or 1)
        stage_name = str(self.pet.get("stage_name") or "松果崽")[:4]
        draw_text(dst, 52, 12, name, p["text"], "pet18")
        cx = 52 + min(54, int(text_width(name, "pet18"))) + 6
        # Lv 胶囊（琥珀实色 + 深色字）
        draw_card(dst, cx, 11, 44, 26, 9, p["amber"], p["amber"], 0)
        draw_center(dst, cx + 22, 17, f"Lv.{lv}"[:5], p["deep"], "pet14")
        cx += 50
        draw_text(dst, cx, 15, stage_name, p["amber"], "pet14")

        # 右侧：松果币 + 跨板链路状态（右对齐，和左侧信息拉开呼吸感）
        # 这里只表示「跨板/对端链路」：在线=至少一个对端可达；单机=对端未配置或不可达；连接中=本机后台 Agent 尚未连上。
        # 云端模型是否已配置由「更多 → AI 设置」单独显示（云端模型已连接 / 未配置走本地规则），两者不再混用同一个词。
        link_ok = bool(self.bridge.get("link_online"))
        if not self.connected:
            dot_c, link_s = p["amber"], "连接中"
        elif link_ok:
            dot_c, link_s = p["green"], "跨板在线"
        else:
            dot_c, link_s = p["dim"], "未连跨板"
        lx = x + w - 10 - 78
        draw_pill(dst, lx, 11, 78, 26, link_s, p["muted"], p["panel_dark"], p["border_soft"], dot_col=dot_c, font="pet12")
        nuts = int(self.pet.get("nuts") or 0)
        nx = lx - 8 - 76
        draw_pill(dst, nx, 11, 76, 26, str(nuts)[:6], p["cream"], p["panel_dark"], p["border_soft"], icon="feed", icon_col=p["amber"], font="pet12")

    def _render_home_body(self, dst, p, t):
        """陪伴页主体：大舞台（含宠物与悬浮 Dock）→ 照片预览 → 状态条。"""
        self._render_home_stage_base(dst, p)
        if self.preview_img is not None:
            self._render_preview(dst, p)
        self._render_stats(dst, p)
        self._render_home_controls(dst, p, t)

    def _render_home_stage_base(self, dst, p):
        sx, sy, sw, sh = RECTS["stage"]
        draw_shadow_card(dst, sx, sy, sw, sh, 14, p["panel"], p["border"], shadow=True, shadow_dy=3)
        # 3.6 全舞台场景底图（612×340，四季×时段 16 主题）：铺满整块舞台替代空置面板；
        # 图内已烘焙圆角与 1px 描边；素材缺失时自动退回上面的纯色卡片。精灵图与底图同主题同源裁切、像素对齐。
        theme = self._scene_theme()
        stage_bg = _asset_stage_bg(int(self.pet.get("form") or 1), theme)
        if stage_bg is not None:
            try:
                dst.draw_image(sx, sy, stage_bg)
            except Exception:
                pass
        # 3.7 云端 AI 场景：整幅图（含宠物与天气）覆盖舞台底图；加载失败/过期/收起时自动露出上面的本地季节底图
        ai_img = self._ai_scene_image()
        if ai_img is not None:
            try:
                dst.draw_image(sx, sy, ai_img)
            except Exception:
                pass
        # 经验细线贴在舞台底缘内侧（3px 高），不再占状态条位置
        ratio = float(self.pet.get("xp_ratio") or 0)
        draw_bar(dst, sx + 14, sy + sh - 8, sw - 28, 4, ratio, p["mint"], p["panel_dark"])

    def _render_preview(self, dst, p):
        sx, sy, sw, sh = [int(v) for v in RECTS["stage"]]
        draw_card(dst, sx + 10, sy + 8, sw - 20, sh - 16, 10, p["deep"], p["border_soft"], 1)
        img = self.preview_img
        try:
            iw, ih = int(img.width()), int(img.height())
        except Exception:
            iw, ih = 0, 0
        inner_x, inner_y, inner_w, inner_h = sx + 14, sy + 12, sw - 28, sh - 24
        if 0 < iw <= inner_w and 0 < ih <= inner_h:
            px = int(inner_x + max(0, (inner_w - iw) // 2))
            py = int(inner_y + max(0, (inner_h - ih) // 2))
            try:
                dst.draw_image(px, py, img)
            except Exception:
                pass
        peer_preview = (self.preview_path == BRIDGE_PREVIEW_PATH)
        draw_pill(dst, 24, 62, 138, 28, "对端照片 · 未上传" if peer_preview else "本机照片 · 未上传", p["mint"], p["panel_dark"], p["mint"], dot_col=p["green"], font="pet12")
        cx, cy, cw, ch = [int(v) for v in RECTS["close_preview"]]
        draw_card(dst, cx, cy, cw, ch, 9, p["panel_dark"], p["red"], 1)
        draw_center(dst, cx + cw // 2, cy + 6, "×", p["text"], "pet18")
        draw_center(dst, sx + sw // 2, sy + sh - 24, "点 × 关闭预览 · 云端识图须确认后才上传 · 照片仅保存在本机", p["muted"], "pet12")

    # ------------------------------------------------- 3.1 底部操作抽屉渲染
    def _render_sheet(self, dst, p):
        """底部抽屉（弹窗）总入口：圆角浮层 + 拖拽把手 + 标题/副标题 + 关闭按钮 + 各类内容。"""
        kind = str((self.sheet or {}).get("kind") or "")
        model = self._sheet_model(kind)
        if model is None:
            return
        px, py, pw, ph = [int(v) for v in model["panel"]]
        acc_key = str(model.get("accent") or "mint")
        acc_col = p.get(acc_key, p["mint"])
        border = pal_color(mix_rgb(PALETTE_RGB["border"], PALETTE_RGB.get(acc_key, PALETTE_RGB["mint"]), 0.62))
        round_rect(dst, px, py + 5, pw, ph, 20, pal_color(PALETTE_RGB["shadow"]))
        draw_card(dst, px, py, pw, ph, 20, p["panel"], border, 2)
        round_rect(dst, px + pw // 2 - 24, py + 8, 48, 4, 2, p["border"])
        draw_card(dst, px + 20, py + 21, 4, 18, 2, acc_col, acc_col, 0)
        draw_text(dst, px + 32, py + 17, str(model.get("title") or ""), p["text"], "pet20")
        sub = str(model.get("subtitle") or "")
        if sub:
            draw_text(dst, px + 32, py + 45, wrap_lines(sub, pw - 110, font="pet12", max_lines=1)[0], p["muted"], "pet12")
        cx, cy, cw, ch = [int(v) for v in model["close"]]
        draw_card(dst, cx, cy, cw, ch, 10, p["panel2"], p["border"], 1)
        draw_center(dst, cx + cw // 2, cy + 7, "×", p["text"], "pet18")
        if kind == "dossier":
            self._render_sheet_dossier(dst, p, model)
        elif kind == "inbox":
            self._render_sheet_inbox(dst, p, model)
        elif kind == "ai":
            self._render_sheet_ai(dst, p, model)
        elif kind == "remote":
            self._render_sheet_remote(dst, p, model)
        elif kind == "extcap":
            self._render_sheet_extcap(dst, p, model)
        elif kind == "diary":
            self._render_sheet_diary(dst, p, model)
        elif kind == "achv":
            self._render_sheet_achv(dst, p, model)
        elif kind == "report":
            self._render_sheet_report(dst, p, model)
        else:
            for row in model.get("rows") or []:
                self._render_sheet_row(dst, p, row)
            for tile in model.get("tiles") or []:
                self._render_sheet_tile(dst, p, tile)
            extra = model.get("extra")
            if extra:
                self._render_sheet_extra(dst, p, extra)

    def _render_sheet_row(self, dst, p, row):
        rx, ry, rw, rh = [int(v) for v in row["rect"]]
        acc_key = str(row.get("accent") or "mint")
        acc_rgb = PALETTE_RGB.get(acc_key, PALETTE_RGB["mint"])
        acc_col = p.get(acc_key, p["mint"])
        primary = bool(row.get("primary"))
        fill = p["panel2"] if not primary else pal_color(mix_rgb(PALETTE_RGB["panel2"], acc_rgb, 0.16))
        border = pal_color(mix_rgb(PALETTE_RGB["border"], acc_rgb, 0.62 if primary else 0.4))
        draw_card(dst, rx, ry, rw, rh, 12, fill, border, 2 if primary else 1)
        chip = pal_color(mix_rgb(PALETTE_RGB["panel2"], acc_rgb, 0.22))
        draw_card(dst, rx + 10, ry + 10, 36, 36, 10, chip, chip, 0)
        draw_icon(dst, str(row.get("icon") or "info"), rx + 28, ry + 28, acc_col, chip)
        tag = str(row.get("tag") or "")
        text_right = rx + rw - 12
        if tag:
            tone = str(row.get("tone") or "dim")
            if tone == "ok":
                fg = p["mint"]
                bg = pal_color(mix_rgb(PALETTE_RGB["panel_dark"], PALETTE_RGB["mint"], 0.16))
                bd = p["mint"]
            elif tone == "warn":
                fg = p["amber"]
                bg = pal_color(mix_rgb(PALETTE_RGB["panel_dark"], PALETTE_RGB["amber"], 0.14))
                bd = p["amber"]
            else:
                fg, bg, bd = p["muted"], p["panel_dark"], p["border"]
            tw = max(44, int(text_width(tag, "pet12")) + 20)
            draw_pill(dst, rx + rw - 12 - tw, ry + 16, tw, 24, tag, fg, bg, bd, font="pet12")
            text_right = rx + rw - 12 - tw - 8
        max_w = max(80, text_right - (rx + 56))
        title = wrap_lines(str(row.get("title") or ""), max_w, font="pet18", max_lines=1)[0]
        desc = wrap_lines(str(row.get("desc") or ""), max_w, font="pet12", max_lines=1)[0]
        draw_text(dst, rx + 56, ry + 7, title, p["text"], "pet18")
        draw_text(dst, rx + 56, ry + 31, desc, p["muted"], "pet12")

    def _render_sheet_tile(self, dst, p, tile):
        tx, ty, tw, th = [int(v) for v in tile["rect"]]
        acc_key = str(tile.get("accent") or "mint")
        acc_rgb = PALETTE_RGB.get(acc_key, PALETTE_RGB["mint"])
        acc_col = p.get(acc_key, p["mint"])
        border = pal_color(mix_rgb(PALETTE_RGB["border"], acc_rgb, 0.42))
        draw_card(dst, tx, ty, tw, th, 12, p["panel2"], border, 1)
        chip = pal_color(mix_rgb(PALETTE_RGB["panel2"], acc_rgb, 0.22))
        draw_card(dst, tx + 10, ty + 13, 32, 32, 9, chip, chip, 0)
        draw_icon(dst, str(tile.get("icon") or "info"), tx + 26, ty + 29, acc_col, chip)
        max_w = tw - 58
        title = wrap_lines(str(tile.get("title") or ""), max_w, font="pet16", max_lines=1)[0]
        desc = wrap_lines(str(tile.get("desc") or ""), max_w, font="pet12", max_lines=1)[0]
        draw_text(dst, tx + 50, ty + 8, title, p["text"], "pet16")
        draw_text(dst, tx + 50, ty + 31, desc, p["muted"], "pet12")

    def _render_sheet_extra(self, dst, p, extra):
        """训练抽屉底部的本领熟练度横条（6 个小胶囊）。"""
        ex, ey, ew, eh = [int(v) for v in extra["rect"]]
        draw_card(dst, ex, ey, ew, eh, 10, p["panel_dark"], p["border_soft"], 1)
        draw_text(dst, ex + 12, ey + 15, "本领熟练度", p["dim"], "pet12")
        skills = self._sheet_skill_list()
        if skills:
            for i, (label, lv) in enumerate(skills[:6]):
                sx = ex + 96 + i * 81
                draw_pill(dst, sx, ey + 11, 78, 22, f"{label} Lv.{lv}", p["text"], p["panel2"], p["border"], font="pet12")
        else:
            draw_text(dst, ex + 104, ey + 15, str((self.pet or {}).get("top_skill") or "—")[:18], p["mint"], "pet12")

    def _render_sheet_dossier(self, dst, p, model):
        """灵宠档案抽屉：四维状态 / 成长进化 / 本领 / 社交与成就 + 换名字。"""
        px, py, pw, ph = [int(v) for v in model["panel"]]
        pet = self.pet or {}
        lv = int(pet.get("level") or 1)
        # A. 四维状态
        ax, ay, aw, ah = 26, py + 68, 588, 46
        draw_card(dst, ax, ay, aw, ah, 10, p["panel2"], p["border_soft"], 1)
        items = [
            ("饱食", int(pet.get("satiety") or 0), p["mint"]),
            ("心情", int(pet.get("mood") or 0), p["amber"]),
            ("精力", int(pet.get("energy") or 0), p["sky"]),
            ("亲密", int(pet.get("affection") or 0), p["pink"]),
        ]
        for i, (label, val, col) in enumerate(items):
            cx = ax + 12 + i * 144
            v = max(0, min(100, val))
            draw_text(dst, cx, ay + 6, label, p["muted"], "pet12")
            draw_text(dst, cx + 96, ay + 6, str(v), p["text"], "pet12")
            draw_bar(dst, cx, ay + 26, 126, 8, v / 100.0, col, p["panel_dark"])
        # B. 成长与进化
        bx, by, bw, bh = 26, py + 120, 588, 48
        draw_card(dst, bx, by, bw, bh, 10, p["panel2"], p["border_soft"], 1)
        xp = int(pet.get("xp") or 0)
        need = max(1, int(pet.get("xp_need") or 60))
        ratio = float(pet.get("xp_ratio") or 0) if pet.get("xp_ratio") is not None else min(1.0, xp / float(need))
        draw_text(dst, bx + 12, by + 6, "成长", p["mint"], "pet12")
        draw_text(dst, bx + 48, by + 6, f"EXP {xp}/{need}", p["text"], "pet12")
        draw_bar(dst, bx + 12, by + 28, 180, 8, ratio, p["mint"], p["panel_dark"])
        next_st = pet.get("next_stage") or {}
        if isinstance(next_st, dict) and next_st:
            nxt_lv = int(next_st.get("level") or 5)
            gap = max(0, nxt_lv - lv)
            draw_text(dst, bx + 220, by + 6, f"距进化 Lv.{nxt_lv} {str(next_st.get('name') or '')[:5]}", p["amber"], "pet12")
            draw_text(dst, bx + 220, by + 26, f"还差 {gap} 级" if gap > 0 else "即将进化！", p["muted"], "pet12")
        else:
            draw_text(dst, bx + 220, by + 6, "已满级 · 万象松灵", p["amber"], "pet12")
            draw_text(dst, bx + 220, by + 26, "继续陪伴，收集更多记忆吧", p["muted"], "pet12")
        # C. 本领熟练度
        cx0, cy0, cw0, ch0 = 26, py + 174, 588, 84
        draw_card(dst, cx0, cy0, cw0, ch0, 10, p["panel2"], p["border_soft"], 1)
        draw_text(dst, cx0 + 12, cy0 + 8, "本领熟练度", p["dim"], "pet12")
        draw_text(dst, cx0 + 92, cy0 + 8, f"擅长 {str(pet.get('top_skill') or '—')[:14]}", p["mint"], "pet12")
        skills = self._sheet_skill_list()
        if skills:
            for i, (label, slv) in enumerate(skills[:6]):
                col, row = i % 3, i // 3
                draw_pill(dst, cx0 + 12 + col * 190, cy0 + 32 + row * 24, 180, 21, f"{label}  Lv.{slv}", p["text"], p["panel_dark"], p["border_soft"], font="pet12")
        else:
            draw_text(dst, cx0 + 12, cy0 + 40, "还没有本领记录，去训练试试吧", p["muted"], "pet12")
        # D. 社交与成就
        dx0, dy0, dw0, dh0 = 26, py + 264, 588, 54
        draw_card(dst, dx0, dy0, dw0, dh0, 10, p["panel2"], p["border_soft"], 1)
        line1 = (f"好友 {int(pet.get('friend_count') or 0)} 位 · 未读来信 {int(pet.get('unread') or 0)} 条 · "
                 f"记忆 {int(pet.get('memory_count') or 0)} 条 · 松果币 {int(pet.get('nuts') or 0)} 枚")
        badges = [str(b) for b in (pet.get("badges") or []) if str(b).strip()]
        line2 = ("成就：" + " · ".join(badges[:4])) if badges else "成就：还没有，多陪我互动解锁徽章吧"
        draw_text(dst, dx0 + 12, dy0 + 7, wrap_lines(line1, dw0 - 24, font="pet12", max_lines=1)[0], p["text"], "pet12")
        draw_text(dst, dx0 + 12, dy0 + 29, wrap_lines(line2, dw0 - 24, font="pet12", max_lines=1)[0], p["amber"] if badges else p["muted"], "pet12")
        # 底部：换名字 + 三个成长沉淀入口（日记 / 成就 / 周报）
        rx, ry, rw, rh = [int(v) for v in model["rename_rect"]]
        draw_button(dst, (rx, ry, rw, rh), "换个名字", p, border=pal_color(mix_rgb(PALETTE_RGB["border"], PALETTE_RGB["amber"], 0.5)), fill=p["panel2"], font="pet16", label_color=p["amber"])
        for key, label, accent in (("diary_rect", f"日记 {int(pet.get('diary_count') or 0)}", "mint"),
                                   ("achv_rect", f"成就 {int(pet.get('achievement_got') or 0)}/{int(pet.get('achievement_total') or 0)}", "amber"),
                                   ("report_rect", f"周报 · {int(pet.get('streak') or 0)}天", "sky")):
            box = model.get(key)
            if not box:
                continue
            bx, by, bw, bh = [int(v) for v in box]
            rgb = PALETTE_RGB.get(accent, PALETTE_RGB["mint"])
            draw_button(dst, (bx, by, bw, bh), label, p, border=pal_color(mix_rgb(PALETTE_RGB["border"], rgb, 0.5)),
                        fill=pal_color(mix_rgb(PALETTE_RGB["panel2"], rgb, 0.14)), font="pet16",
                        label_color=p.get(accent, p["mint"]))

    def _render_sheet_inbox(self, dst, p, model):
        """好友来信抽屉：最近 3 条 + 全部已读。"""
        px, py, pw, ph = [int(v) for v in model["panel"]]
        inbox = [m for m in ((self.pet or {}).get("inbox") or []) if isinstance(m, dict)][:3]
        kind_names = {"visit": "串门", "play": "玩耍", "gift": "送礼", "message": "传话", "praise": "夸夸"}
        if not inbox:
            draw_text(dst, px + 32, py + 86, "还没有好友来信", p["text"], "pet18")
            draw_text(dst, px + 32, py + 114, "去「更多 › 串门社交」和别的小灵宠打个招呼吧～", p["muted"], "pet12")
        for i, msg in enumerate(inbox):
            rx, ry, rw, rh = 26, py + 72 + i * 64, 588, 56
            unread_msg = not bool(msg.get("read"))
            border = pal_color(mix_rgb(PALETTE_RGB["border"], PALETTE_RGB["amber"], 0.5 if unread_msg else 0.15))
            draw_card(dst, rx, ry, rw, rh, 12, p["panel2"], border, 1)
            chip = pal_color(mix_rgb(PALETTE_RGB["panel2"], PALETTE_RGB["amber"], 0.2))
            draw_card(dst, rx + 10, ry + 10, 36, 36, 10, chip, chip, 0)
            draw_icon(dst, "mail", rx + 28, ry + 28, p["amber"], chip)
            flag = "未读" if unread_msg else "已读"
            tw = max(40, int(text_width(flag, "pet12")) + 20)
            draw_pill(dst, rx + rw - 12 - tw, ry + 16, tw, 24, flag, p["amber"] if unread_msg else p["muted"],
                      p["panel_dark"], p["amber"] if unread_msg else p["border"], font="pet12")
            max_w = rw - 56 - 12 - tw - 10
            src = str(msg.get("from_pet") or "好友")[:8]
            kname = kind_names.get(str(msg.get("kind") or ""), "互动")
            draw_text(dst, rx + 56, ry + 7, f"{src} · {kname}"[:16], p["text"], "pet18")
            desc = wrap_lines(str(msg.get("text") or "祝你今天开心！"), max_w, font="pet12", max_lines=1)[0]
            draw_text(dst, rx + 56, ry + 31, desc, p["muted"], "pet12")
        ar = model.get("action_rect")
        if ar:
            ax, ay, aw, ah = [int(v) for v in ar]
            draw_button(dst, (ax, ay, aw, ah), "全部已读", p,
                        border=p["mint"], fill=pal_color(mix_rgb(PALETTE_RGB["panel2"], PALETTE_RGB["mint"], 0.2)),
                        font="pet16", icon="mail", icon_col=p["mint"])
            draw_text(dst, ax + aw + 16, ay + 15, "回放最新一条来信，并清掉红点", p["dim"], "pet12")
        else:
            draw_text(dst, 26, py + 282, "读过的来信不会丢，新的来信会再亮起红点。", p["dim"], "pet12")

    def _render_sheet_diary(self, dst, p, model):
        """日记抽屉：最近 3 篇 + 一键「写今天的日记」。"""
        px, py, pw, ph = [int(v) for v in model["panel"]]
        entries = [e for e in (self.diary or []) if isinstance(e, dict)][:3]
        if not entries:
            draw_text(dst, px + 32, py + 86, "今天的日记还没写", p["text"], "pet18")
            draw_text(dst, px + 32, py + 114, "点下面按钮，我先按真实数据记一篇，再让它用自己的口吻重写。", p["muted"], "pet12")
        for i, entry in enumerate(entries):
            rx, ry, rw, rh = 26, py + 72 + i * 70, 588, 62
            draw_card(dst, rx, ry, rw, rh, 12, p["panel2"], p["border_soft"], 1)
            day = str(entry.get("day") or "")[-5:]
            draw_pill(dst, rx + 10, ry + 8, 64, 24, day, p["mint"], p["panel_dark"], p["mint"], font="pet12")
            stats = entry.get("stats") if isinstance(entry.get("stats"), dict) else {}
            tail = f"EXP {int(stats.get('xp') or 0)}" if stats else ""
            if tail:
                draw_text(dst, rx + 82, ry + 8, tail, p["dim"], "pet12")
            body = wrap_lines(str(entry.get("text") or ""), rw - 96, font="pet12", max_lines=2)
            for li, seg in enumerate(body[:2]):
                draw_text(dst, rx + 82, ry + 28 + li * 18, seg, p["text"] if li == 0 else p["muted"], "pet12")
        wr = model.get("write_rect")
        if wr:
            wx, wy, ww, wh = [int(v) for v in wr]
            draw_button(dst, (wx, wy, ww, wh), "写今天的日记", p, border=p["mint"],
                        fill=pal_color(mix_rgb(PALETTE_RGB["panel2"], PALETTE_RGB["mint"], 0.2)),
                        font="pet16", label_color=p["mint"])
            draw_text(dst, wx + ww + 16, wy + 15, "先写真实数据，未配置 Key 也能记", p["dim"], "pet12")

    def _render_sheet_achv(self, dst, p, model):
        """成就抽屉：2 列 × 3 行，进度条来自真实累计计数。"""
        px, py, pw, ph = [int(v) for v in model["panel"]]
        items = []
        if isinstance(self.achv, dict):
            items = [a for a in (self.achv.get("achievements") or []) if isinstance(a, dict)]
        if not items:
            draw_text(dst, px + 32, py + 86, "正在读成就" if self.achv is None else "还没有成就数据", p["text"], "pet18")
            draw_text(dst, px + 32, py + 114, "多陪它互动，进度会自己攒起来。", p["muted"], "pet12")
        for i, item in enumerate(items[:6]):
            col, row = i % 2, i // 2
            rx, ry, rw, rh = 26 + col * 300, py + 72 + row * 72, 288, 64
            got = bool(item.get("got"))
            acc = PALETTE_RGB["amber"] if got else PALETTE_RGB["mint"]
            border = pal_color(mix_rgb(PALETTE_RGB["border"], acc, 0.55 if got else 0.25))
            draw_card(dst, rx, ry, rw, rh, 12, p["panel2"], border, 1)
            name = wrap_lines(str(item.get("name") or ""), rw - 100, font="pet16", max_lines=1)[0]
            draw_text(dst, rx + 12, ry + 6, name, p["amber"] if got else p["text"], "pet16")
            tag = "已拿到" if got else f"{int(item.get('cur') or 0)}/{int(item.get('target') or 1)}"
            tw = max(52, int(text_width(tag, "pet12")) + 18)
            draw_pill(dst, rx + rw - 10 - tw, ry + 6, tw, 22, tag, p["mint"] if got else p["muted"],
                      p["panel_dark"], p["mint"] if got else p["border"], font="pet12")
            ratio = 1.0 if got else min(1.0, float(item.get("cur") or 0) / float(max(1, int(item.get("target") or 1))))
            draw_bar(dst, rx + 12, ry + 34, rw - 100, 8, ratio, p["amber"] if got else p["mint"], p["panel_dark"])
            desc = wrap_lines(str(item.get("desc") or ""), rw - 100, font="pet12", max_lines=1)[0]
            draw_text(dst, rx + 12, ry + 46, desc, p["dim"], "pet12")
            draw_text(dst, rx + rw - 74, ry + 34, f"+{int(item.get('reward') or 0)}币", p["amber"], "pet12")
        rr = model.get("refresh_rect")
        if rr:
            bx, by, bw, bh = [int(v) for v in rr]
            draw_button(dst, (bx, by, bw, bh), "刷新进度", p, border=p["mint"],
                        fill=pal_color(mix_rgb(PALETTE_RGB["panel2"], PALETTE_RGB["mint"], 0.16)),
                        font="pet16", label_color=p["mint"])
            draw_text(dst, bx + bw + 16, by + 15, "成就与松果币奖励由后台自动结算", p["dim"], "pet12")

    def _render_sheet_report(self, dst, p, model):
        """成长周报：7 天 EXP 柱状 + 五维汇总 + 导出。"""
        px, py, pw, ph = [int(v) for v in model["panel"]]
        rep = self.report if isinstance(self.report, dict) else None
        if not rep:
            draw_text(dst, px + 32, py + 86, "正在统计最近 7 天", p["text"], "pet18")
            draw_text(dst, px + 32, py + 114, "数字全部来自真实互动记录。", p["muted"], "pet12")
            er = model.get("export_rect")
            if er:
                ex, ey, ew, eh = [int(v) for v in er]
                draw_button(dst, (ex, ey, ew, eh), "导出成长档案", p, border=p["sky"],
                            fill=pal_color(mix_rgb(PALETTE_RGB["panel2"], PALETTE_RGB["sky"], 0.18)),
                            font="pet16", label_color=p["sky"])
            return
        series = [s for s in (rep.get("series") or []) if isinstance(s, dict)][:7]
        peak = max([int(s.get("xp") or 0) for s in series] + [1])
        bx, by, bw, bh = 26, py + 76, 588, 108
        draw_card(dst, bx, by, bw, bh, 12, p["panel2"], p["border_soft"], 1)
        draw_text(dst, bx + 12, by + 6, "每天的经验值", p["dim"], "pet12")
        draw_text(dst, bx + 96, by + 6, f"共 {int(rep.get('xp') or 0)} EXP · 活跃 {int(rep.get('active_days') or 0)}/7 天", p["mint"], "pet12")
        col_w = (bw - 32) // 7
        for i, s in enumerate(series):
            v = int(s.get("xp") or 0)
            h = max(3, int(round(v / float(peak) * 58)))
            sx = bx + 16 + i * col_w
            draw_card(dst, sx + 8, by + 78 - h, col_w - 20, h, 4,
                      p["mint"] if v else p["panel_dark"], p["mint"] if v else p["border_soft"], 0)
            draw_center(dst, sx + col_w // 2 - 2, by + 84, str(s.get("day") or "")[-2:], p["dim"], "pet12")
        items = [
            ("照顾", int(rep.get("care") or 0), p["mint"]),
            ("干活", int(rep.get("tasks") or 0), p["sky"]),
            ("社交", int(rep.get("social") or 0), p["pink"]),
            ("聊天", int(rep.get("chats") or 0), p["amber"]),
            ("日记", int(rep.get("diary_days") or 0), p["mint"]),
        ]
        for i, (label, val, col) in enumerate(items):
            cx = 26 + i * 119
            draw_card(dst, cx, py + 194, 110, 50, 10, p["panel2"], p["border_soft"], 1)
            draw_text(dst, cx + 12, py + 200, label, p["dim"], "pet12")
            draw_text(dst, cx + 12, py + 218, str(val), col, "pet20")
        info = (f"Lv.{int(rep.get('level') or 1)} {str(rep.get('stage_name') or '')} · 连续 {int(rep.get('streak') or 0)} 天 · "
                f"最擅长 {str(rep.get('top_skill') or '—')} · 累计 {int(rep.get('total_xp') or 0)} EXP")
        draw_text(dst, 26, py + 258, wrap_lines(info, 588, font="pet12", max_lines=1)[0], p["text"], "pet12")
        new_ach = [str(a) for a in (rep.get("achievements") or []) if str(a).strip()]
        draw_text(dst, 26, py + 280, "本周新成就：" + ("、".join(new_ach[:4]) if new_ach else "还没有，继续陪我吧"),
                  p["amber"] if new_ach else p["muted"], "pet12")
        er = model.get("export_rect")
        if er:
            ex, ey, ew, eh = [int(v) for v in er]
            draw_button(dst, (ex, ey, ew, eh), "导出成长档案", p, border=p["sky"],
                        fill=pal_color(mix_rgb(PALETTE_RGB["panel2"], PALETTE_RGB["sky"], 0.18)),
                        font="pet16", label_color=p["sky"])
            draw_text(dst, ex + ew + 16, ey + 15, "JSON 存本机宠物目录，不含 Key", p["dim"], "pet12")

    def _render_sheet_ai(self, dst, p, model):
        """AI 设置抽屉：左侧二维码/状态卡 + 右侧说明/配对码/倒计时 + 底部两行操作。"""
        px, py, pw, ph = [int(v) for v in model["panel"]]
        ai = self.ai_info or {}
        configured = bool(ai.get("configured"))
        model_name = str(ai.get("model") or "MiniCPM5-1B")
        endpoint = str(ai.get("endpoint") or "https://api.modelbest.cn/v1")
        setup = self._ai_setup if isinstance(self._ai_setup, dict) else None
        now = time.monotonic()
        left = int(max(0, round(float(setup.get("deadline") or 0) - now))) if setup else 0
        qr_rows = [str(r) for r in (setup.get("qr_rows") or [])] if setup else []
        qr_size = len(qr_rows)
        active = bool(setup and setup.get("active") and left > 0 and qr_size > 0)
        expired = bool(setup and not active)

        qx, qy, qs = px + 16, py + 68, 186
        rx = qx + qs + 14
        rw = px + pw - 16 - rx

        if active:
            white = pal_color((248, 252, 250))
            draw_card(dst, qx, qy, qs, qs, 16, white, p["mint"], 2)
            pad = 12
            avail = qs - pad * 2
            n = qr_size if all(len(r) == qr_size for r in qr_rows) else 0
            if n > 0:
                qr_col = p["deep"]
                for r_i, row in enumerate(qr_rows):
                    y0 = qy + pad + int(round(r_i * avail / float(n)))
                    y1 = qy + pad + int(round((r_i + 1) * avail / float(n)))
                    if y1 <= y0:
                        continue
                    c_i = 0
                    while c_i < n:
                        if row[c_i] == "1":
                            start = c_i
                            while c_i < n and row[c_i] == "1":
                                c_i += 1
                            x0 = qx + pad + int(round(start * avail / float(n)))
                            x1 = qx + pad + int(round(c_i * avail / float(n)))
                            if x1 > x0:
                                dst.draw_rect(int(x0), int(y0), int(x1 - x0), int(y1 - y0), qr_col, -1)
                        else:
                            c_i += 1
        else:
            card_border = p["mint"] if configured else (p["amber"] if expired else p["border"])
            draw_card(dst, qx, qy, qs, qs, 16, p["panel2"], card_border, 2)
            ccx, ccy = qx + qs // 2, qy + 72
            if configured:
                chip = pal_color(mix_rgb(PALETTE_RGB["panel2"], PALETTE_RGB["mint"], 0.22))
                dst.draw_circle(int(ccx), int(ccy), 34, chip, -1)
                draw_icon(dst, "check", ccx, ccy, p["mint"], chip)
                draw_center(dst, qx + qs // 2, qy + 122, "云端模型已连接", p["mint"], "pet18")
                draw_center(dst, qx + qs // 2, qy + 150, "可随时对话与调用工具", p["muted"], "pet12")
            elif expired:
                chip = pal_color(mix_rgb(PALETTE_RGB["panel2"], PALETTE_RGB["amber"], 0.18))
                dst.draw_circle(int(ccx), int(ccy), 34, chip, -1)
                draw_icon(dst, "qr", ccx, ccy, p["amber"], chip)
                draw_center(dst, qx + qs // 2, qy + 122, "二维码已过期", p["amber"], "pet18")
                draw_center(dst, qx + qs // 2, qy + 150, "点下方按钮重新生成", p["muted"], "pet12")
            else:
                chip = pal_color(mix_rgb(PALETTE_RGB["panel2"], PALETTE_RGB["mint"], 0.12))
                dst.draw_circle(int(ccx), int(ccy), 34, chip, -1)
                draw_icon(dst, "qr", ccx, ccy, p["muted"], chip)
                draw_center(dst, qx + qs // 2, qy + 122, "等待生成二维码", p["text"], "pet18")
                draw_center(dst, qx + qs // 2, qy + 150, "点下方按钮开始配对", p["muted"], "pet12")

        if active:
            status_text, status_col, status_rgb = "等待扫码", p["mint"], PALETTE_RGB["mint"]
        elif configured:
            status_text, status_col, status_rgb = "云端已连接", p["mint"], PALETTE_RGB["mint"]
        elif expired:
            status_text, status_col, status_rgb = "二维码已过期", p["amber"], PALETTE_RGB["amber"]
        else:
            status_text, status_col, status_rgb = "仅本地规则", p["amber"], PALETTE_RGB["amber"]
        sw = max(72, int(text_width(status_text, "pet12")) + 34)
        draw_pill(dst, rx, qy + 2, sw, 28, status_text, status_col,
                  pal_color(mix_rgb(PALETTE_RGB["panel_dark"], status_rgb, 0.14)), status_col,
                  dot_col=status_col, font="pet12")
        draw_text(dst, rx, qy + 36, wrap_lines(model_name, rw, font="pet18", max_lines=1)[0], p["text"], "pet18")
        ep_short = re.sub(r"^https?://", "", endpoint.strip(), flags=re.I).rstrip("/")
        if active:
            pair_host = re.sub(r"^https?://", "", str(setup.get("url") or ""), flags=re.I).split("/")[0]
            if pair_host:
                ep_short = f"{pair_host} · 手机访问"
        draw_text(dst, rx, qy + 62, wrap_lines(ep_short, rw, font="pet12", max_lines=1)[0], p["muted"], "pet12")
        dst.draw_line(int(rx), int(qy + 84), int(rx + rw), int(qy + 84), p["border"], 1)

        if active:
            lines = [
                ("1 手机扫码或打开配对页", p["text"], "pet14"),
                ("2 填服务商 · 模型 · API Key", p["muted"], "pet12"),
                ("3 点「测试并保存」立即生效", p["muted"], "pet12"),
            ]
        elif configured:
            lines = [
                ("云端模型已连接，可直接对话", p["mint"], "pet14"),
                ("支持自然语言、看图与调用工具", p["muted"], "pet12"),
                ("换 Key 或模型点下方重新生成", p["muted"], "pet12"),
            ]
        elif expired:
            lines = [
                ("二维码已过期（5 分钟有效）", p["amber"], "pet14"),
                ("点下方「重新生成二维码」", p["text"], "pet12"),
                ("配对页与一次性码会自动作废", p["muted"], "pet12"),
            ]
        else:
            lines = [
                ("点下方「生成配对二维码」", p["text"], "pet14"),
                ("未配置时：仅本地规则模式（离线可用）", p["muted"], "pet12"),
                ("云端模型需扫码填 Key 后才启用", p["muted"], "pet12"),
            ]
        for idx, (txt, col, font) in enumerate(lines):
            draw_text(dst, rx, qy + 92 + idx * 22, wrap_lines(txt, rw, font=font, max_lines=1)[0], col, font)

        if active:
            code_txt = f"配对码 {str(setup.get('code') or '------')}"
            cw_pill = max(120, int(text_width(code_txt, "pet14")) + 24)
            draw_pill(dst, rx, qy + 158, cw_pill, 28, code_txt, p["amber"],
                      pal_color(mix_rgb(PALETTE_RGB["panel_dark"], PALETTE_RGB["amber"], 0.13)), p["amber"], font="pet14")
            cd_txt = f"剩余 {left // 60}:{left % 60:02d}"
            cd_w = max(96, int(text_width(cd_txt, "pet14")) + 24)
            draw_pill(dst, rx + cw_pill + 8, qy + 158, cd_w, 28, cd_txt, p["mint"],
                      pal_color(mix_rgb(PALETTE_RGB["panel_dark"], PALETTE_RGB["mint"], 0.12)), p["mint"], font="pet14")
        elif configured:
            draw_text(dst, rx, qy + 158, "Key 仅保存在本板 · 权限 0600", p["dim"], "pet12")
        elif expired:
            draw_text(dst, rx, qy + 158, "关闭抽屉再打开也会作废旧码", p["dim"], "pet12")
        else:
            draw_text(dst, rx, qy + 158, "未配对时：仅本地规则模式（离线可用）", p["dim"], "pet12")

        pr = model.get("probe_rect")
        if pr:
            bx, by_, bw_, bh_ = [int(v) for v in pr]
            draw_button(dst, (bx, by_, bw_, bh_), "全链路自检", p, border=p["mint"],
                        fill=pal_color(mix_rgb(PALETTE_RGB["panel2"], PALETTE_RGB["mint"], 0.16)),
                        font="pet14", label_color=p["mint"])
        for row_item in model.get("rows") or []:
            self._render_sheet_row(dst, p, row_item)
        draw_center(dst, px + pw // 2, py + ph - 22, "一次性配对 · 关闭抽屉即取消 · 成功后自动关闭配对页", p["dim"], "pet12")

    def _render_sheet_extcap(self, dst, p, model):
        """能力配置抽屉：左侧二维码/状态卡 + 右侧步骤/配置码/倒计时 + 底部两行操作。"""
        px, py, pw, ph = [int(v) for v in model["panel"]]
        setup = self._ext_setup if isinstance(self._ext_setup, dict) else None
        now = time.monotonic()
        left = int(max(0, round(float(setup.get("deadline") or 0) - now))) if setup else 0
        qr_rows = [str(r) for r in (setup.get("qr_rows") or [])] if setup else []
        qr_size = len(qr_rows)
        active = bool(setup and setup.get("active") and left > 0 and qr_size > 0)
        expired = bool(setup and not active)
        http_n = len([t for t in (self.external_tools or []) if str(t.get("kind") or "") != "mcp"])
        mcp_n = len(self.external_servers or [])

        qx, qy, qs = px + 16, py + 68, 186
        rx = qx + qs + 14
        rw = px + pw - 16 - rx

        if active:
            white = pal_color((248, 252, 250))
            draw_card(dst, qx, qy, qs, qs, 16, white, p["mint"], 2)
            pad = 12
            avail = qs - pad * 2
            n = qr_size if all(len(r) == qr_size for r in qr_rows) else 0
            if n > 0:
                qr_col = p["deep"]
                for r_i, row in enumerate(qr_rows):
                    y0 = qy + pad + int(round(r_i * avail / float(n)))
                    y1 = qy + pad + int(round((r_i + 1) * avail / float(n)))
                    if y1 <= y0:
                        continue
                    c_i = 0
                    while c_i < n:
                        if row[c_i] == "1":
                            start = c_i
                            while c_i < n and row[c_i] == "1":
                                c_i += 1
                            x0 = qx + pad + int(round(start * avail / float(n)))
                            x1 = qx + pad + int(round(c_i * avail / float(n)))
                            if x1 > x0:
                                dst.draw_rect(int(x0), int(y0), int(x1 - x0), int(y1 - y0), qr_col, -1)
                        else:
                            c_i += 1
        elif expired:
            draw_card(dst, qx, qy, qs, qs, 16, p["panel2"], p["amber"], 2)
            ccx, ccy = qx + qs // 2, qy + 72
            chip = pal_color(mix_rgb(PALETTE_RGB["panel2"], PALETTE_RGB["amber"], 0.18))
            dst.draw_circle(int(ccx), int(ccy), 34, chip, -1)
            draw_icon(dst, "qr", ccx, ccy, p["amber"], chip)
            draw_center(dst, qx + qs // 2, qy + 122, "二维码已过期", p["amber"], "pet16")
            draw_center(dst, qx + qs // 2, qy + 150, "点下方按钮重新生成", p["muted"], "pet12")
        else:
            draw_card(dst, qx, qy, qs, qs, 16, p["panel2"], p["border"], 2)
            ccx, ccy = qx + qs // 2, qy + 72
            chip = pal_color(mix_rgb(PALETTE_RGB["panel2"], PALETTE_RGB["mint"], 0.12))
            dst.draw_circle(int(ccx), int(ccy), 34, chip, -1)
            draw_icon(dst, "qr", ccx, ccy, p["muted"], chip)
            draw_center(dst, qx + qs // 2, qy + 122, "等待生成二维码", p["text"], "pet16")
            draw_center(dst, qx + qs // 2, qy + 150, "点下方按钮开启配置页", p["muted"], "pet12")

        if active:
            status_text, status_col, status_rgb = "等待扫码", p["mint"], PALETTE_RGB["mint"]
        elif expired:
            status_text, status_col, status_rgb = "二维码已过期", p["amber"], PALETTE_RGB["amber"]
        else:
            status_text, status_col, status_rgb = "未开启", p["muted"], PALETTE_RGB["muted"]
        sw = max(72, int(text_width(status_text, "pet12")) + 34)
        draw_pill(dst, rx, qy + 2, sw, 28, status_text, status_col,
                  pal_color(mix_rgb(PALETTE_RGB["panel_dark"], status_rgb, 0.14)), status_col,
                  dot_col=status_col, font="pet12")
        draw_text(dst, rx, qy + 36, f"HTTP {http_n} 个 · MCP 服务 {mcp_n} 个", p["text"], "pet18")
        host_txt = "手机与板子需连同一个 Wi-Fi / 局域网"
        if active:
            pair_host = re.sub(r"^https?://", "", str(setup.get("url") or ""), flags=re.I).split("/")[0]
            if pair_host:
                host_txt = f"{pair_host} · 手机浏览器访问"
        draw_text(dst, rx, qy + 62, wrap_lines(host_txt, rw, font="pet12", max_lines=1)[0], p["muted"], "pet12")
        dst.draw_line(int(rx), int(qy + 84), int(rx + rw), int(qy + 84), p["border"], 1)

        if active:
            lines = [
                ("1 手机扫码打开「能力配置页」", p["text"], "pet14"),
                ("2 添加 HTTP 工具或 MCP 服务", p["muted"], "pet12"),
                ("3 测试连接后保存 · 立即生效", p["muted"], "pet12"),
            ]
        elif expired:
            lines = [
                ("二维码已过期（5 分钟有效）", p["amber"], "pet14"),
                ("点下方「重新生成二维码」", p["text"], "pet12"),
                ("旧配置码与临时端口已自动作废", p["muted"], "pet12"),
            ]
        else:
            lines = [
                ("点下方「生成配置二维码」", p["text"], "pet14"),
                ("HTTP 工具：填地址/参数/认证文件路径", p["muted"], "pet12"),
                ("MCP 服务：填 URL · 自动握手发现工具", p["muted"], "pet12"),
            ]
        for idx, (txt, col, font) in enumerate(lines):
            draw_text(dst, rx, qy + 92 + idx * 22, wrap_lines(txt, rw, font=font, max_lines=1)[0], col, font)

        if active:
            code_txt = f"配置码 {str(setup.get('code') or '------')}"
            cw_pill = max(120, int(text_width(code_txt, "pet14")) + 24)
            draw_pill(dst, rx, qy + 158, cw_pill, 28, code_txt, p["amber"],
                      pal_color(mix_rgb(PALETTE_RGB["panel_dark"], PALETTE_RGB["amber"], 0.13)), p["amber"], font="pet14")
            cd_txt = f"剩余 {left // 60}:{left % 60:02d}"
            cd_w = max(96, int(text_width(cd_txt, "pet14")) + 24)
            draw_pill(dst, rx + cw_pill + 8, qy + 158, cd_w, 28, cd_txt, p["mint"],
                      pal_color(mix_rgb(PALETTE_RGB["panel_dark"], PALETTE_RGB["mint"], 0.12)), p["mint"], font="pet14")
        elif expired:
            draw_text(dst, rx, qy + 158, "关闭抽屉再打开也会作废旧码", p["dim"], "pet12")
        else:
            draw_text(dst, rx, qy + 158, "token 只填写板端路径 · 内容不进页面", p["dim"], "pet12")

        for row_item in model.get("rows") or []:
            self._render_sheet_row(dst, p, row_item)
        draw_center(dst, px + pw // 2, py + ph - 22, "一次性配置页 · 关闭抽屉即取消 · 过期自动关闭临时端口", p["dim"], "pet12")

    def _render_sheet_remote(self, dst, p, model):
        """远端配置抽屉：左侧二维码/状态卡 + 右侧服务器与设备摘要 + 底部两行操作。"""
        px, py, pw, ph = [int(v) for v in model["panel"]]
        remote = self.remote_info or {}
        configured = bool(remote.get("configured") or remote.get("server"))
        registered = bool(remote.get("registered"))
        online = bool(remote.get("online"))
        server = str(remote.get("server") or "").strip()
        device_id = str(remote.get("device_id") or (self.bridge or {}).get("device_id") or "")
        device_name = str(remote.get("device_name") or device_id)
        err_code = str(remote.get("last_error_code") or "")
        err_msg = str(remote.get("last_error") or "")
        setup = self._remote_setup if isinstance(self._remote_setup, dict) else None
        now = time.monotonic()
        left = int(max(0, round(float(setup.get("deadline") or 0) - now))) if setup else 0
        qr_rows = [str(r) for r in (setup.get("qr_rows") or [])] if setup else []
        qr_size = len(qr_rows)
        active = bool(setup and setup.get("active") and left > 0 and qr_size > 0)
        expired = bool(setup and not active)

        qx, qy, qs = px + 16, py + 68, 186
        rx = qx + qs + 14
        rw = px + pw - 16 - rx

        if active:
            white = pal_color((248, 252, 250))
            draw_card(dst, qx, qy, qs, qs, 16, white, p["sky"], 2)
            pad = 12
            avail = qs - pad * 2
            n = qr_size if all(len(r) == qr_size for r in qr_rows) else 0
            if n > 0:
                qr_col = p["deep"]
                for r_i, row in enumerate(qr_rows):
                    y0 = qy + pad + int(round(r_i * avail / float(n)))
                    y1 = qy + pad + int(round((r_i + 1) * avail / float(n)))
                    if y1 <= y0:
                        continue
                    c_i = 0
                    while c_i < n:
                        if row[c_i] == "1":
                            start = c_i
                            while c_i < n and row[c_i] == "1":
                                c_i += 1
                            x0 = qx + pad + int(round(start * avail / float(n)))
                            x1 = qx + pad + int(round(c_i * avail / float(n)))
                            if x1 > x0:
                                dst.draw_rect(int(x0), int(y0), int(x1 - x0), int(y1 - y0), qr_col, -1)
                        else:
                            c_i += 1
        else:
            card_border = p["mint"] if registered else (p["amber"] if configured or expired else p["border"])
            draw_card(dst, qx, qy, qs, qs, 16, p["panel2"], card_border, 2)
            ccx, ccy = qx + qs // 2, qy + 72
            if registered:
                chip = pal_color(mix_rgb(PALETTE_RGB["panel2"], PALETTE_RGB["mint"], 0.22))
                dst.draw_circle(int(ccx), int(ccy), 34, chip, -1)
                draw_icon(dst, "check", ccx, ccy, p["mint"], chip)
                draw_center(dst, qx + qs // 2, qy + 122, "远端已注册", p["mint"], "pet18")
                draw_center(dst, qx + qs // 2, qy + 150, "每 30 秒自动心跳", p["muted"], "pet12")
            elif configured:
                chip = pal_color(mix_rgb(PALETTE_RGB["panel2"], PALETTE_RGB["amber"], 0.18))
                dst.draw_circle(int(ccx), int(ccy), 34, chip, -1)
                draw_icon(dst, "remote", ccx, ccy, p["amber"], chip)
                draw_center(dst, qx + qs // 2, qy + 122, "等待注册", p["amber"], "pet18")
                draw_center(dst, qx + qs // 2, qy + 150, "板端会自动重试", p["muted"], "pet12")
            elif expired:
                chip = pal_color(mix_rgb(PALETTE_RGB["panel2"], PALETTE_RGB["amber"], 0.18))
                dst.draw_circle(int(ccx), int(ccy), 34, chip, -1)
                draw_icon(dst, "qr", ccx, ccy, p["amber"], chip)
                draw_center(dst, qx + qs // 2, qy + 122, "二维码已过期", p["amber"], "pet18")
                draw_center(dst, qx + qs // 2, qy + 150, "点下方按钮重新生成", p["muted"], "pet12")
            else:
                chip = pal_color(mix_rgb(PALETTE_RGB["panel2"], PALETTE_RGB["sky"], 0.12))
                dst.draw_circle(int(ccx), int(ccy), 34, chip, -1)
                draw_icon(dst, "remote", ccx, ccy, p["muted"], chip)
                draw_center(dst, qx + qs // 2, qy + 122, "尚未配置远端", p["text"], "pet18")
                draw_center(dst, qx + qs // 2, qy + 150, "点下方生成配置二维码", p["muted"], "pet12")

        if active:
            status_text, status_col, status_rgb = "待扫码", p["sky"], PALETTE_RGB["sky"]
        elif registered and online:
            status_text, status_col, status_rgb = "已注册在线", p["mint"], PALETTE_RGB["mint"]
        elif registered:
            status_text, status_col, status_rgb = "已注册", p["mint"], PALETTE_RGB["mint"]
        elif configured:
            status_text, status_col, status_rgb = "重试中", p["amber"], PALETTE_RGB["amber"]
        elif expired:
            status_text, status_col, status_rgb = "二维码已过期", p["amber"], PALETTE_RGB["amber"]
        else:
            status_text, status_col, status_rgb = "未配置", p["amber"], PALETTE_RGB["amber"]
        sw = max(72, int(text_width(status_text, "pet12")) + 34)
        draw_pill(dst, rx, qy + 2, sw, 28, status_text, status_col,
                  pal_color(mix_rgb(PALETTE_RGB["panel_dark"], status_rgb, 0.14)), status_col,
                  dot_col=status_col, font="pet12")

        server_short = re.sub(r"^https?://", "", server, flags=re.I).rstrip("/") if server else "尚未配置远端服务器"
        draw_text(dst, rx, qy + 36, wrap_lines(server_short, rw, font="pet18", max_lines=1)[0], p["text"], "pet18")
        id_line = f"ID {device_id} · {device_name}" if device_id else device_name
        draw_text(dst, rx, qy + 62, wrap_lines(id_line, rw, font="pet12", max_lines=1)[0], p["muted"], "pet12")
        dst.draw_line(int(rx), int(qy + 84), int(rx + rw), int(qy + 84), p["border"], 1)

        if active:
            lines = [
                ("1 手机扫码或打开配置页", p["text"], "pet14"),
                ("2 填远端域名/IP、设备 ID、名称", p["muted"], "pet12"),
                ("3 点「测试并保存」立即注册", p["muted"], "pet12"),
            ]
        elif registered:
            lines = [
                ("已连接远端服务器并自动心跳", p["mint"], "pet14"),
                ("每 30 秒刷新在线状态", p["muted"], "pet12"),
                ("换服务器点下方重新生成二维码", p["muted"], "pet12"),
            ]
        elif configured:
            short_err = wrap_lines(err_msg or "板端会自动重试注册", rw, font="pet12", max_lines=1)[0]
            lines = [
                ("尚未注册成功，正在重试", p["amber"], "pet14"),
                (short_err, p["muted"], "pet12"),
                ("可重新扫码检查地址或重名", p["muted"], "pet12"),
            ]
        elif expired:
            lines = [
                ("二维码已过期（5 分钟有效）", p["amber"], "pet14"),
                ("点下方「重新生成二维码」", p["text"], "pet12"),
                ("关闭抽屉会让旧码自动作废", p["muted"], "pet12"),
            ]
        else:
            lines = [
                ("点下方「生成配置二维码」", p["text"], "pet14"),
                ("手机填写远端域名/IP 与设备名", p["muted"], "pet12"),
                ("服务器强制设备 ID 与名称唯一", p["muted"], "pet12"),
            ]
        for idx, (txt, col, font) in enumerate(lines):
            draw_text(dst, rx, qy + 92 + idx * 22, wrap_lines(txt, rw, font=font, max_lines=1)[0], col, font)

        if active:
            code_txt = f"配置码 {str(setup.get('code') or '------')}"
            cw_pill = max(120, int(text_width(code_txt, "pet14")) + 24)
            draw_pill(dst, rx, qy + 158, cw_pill, 28, code_txt, p["amber"],
                      pal_color(mix_rgb(PALETTE_RGB["panel_dark"], PALETTE_RGB["amber"], 0.13)), p["amber"], font="pet14")
            cd_txt = f"剩余 {left // 60}:{left % 60:02d}"
            cd_w = max(96, int(text_width(cd_txt, "pet14")) + 24)
            draw_pill(dst, rx + cw_pill + 8, qy + 158, cd_w, 28, cd_txt, p["sky"],
                      pal_color(mix_rgb(PALETTE_RGB["panel_dark"], PALETTE_RGB["sky"], 0.12)), p["sky"], font="pet14")
        elif registered:
            name_short = wrap_lines(device_name, 156, font="pet14", max_lines=1)[0]
            nm_txt = f"设备 {name_short}"
            nm_w = max(120, int(text_width(nm_txt, "pet14")) + 24)
            draw_pill(dst, rx, qy + 158, nm_w, 28, nm_txt, p["mint"],
                      pal_color(mix_rgb(PALETTE_RGB["panel_dark"], PALETTE_RGB["mint"], 0.13)), p["mint"], font="pet14")
        elif configured:
            tag_txt = f"错误码 {err_code or 'retry'}"
            tag_w = max(120, int(text_width(tag_txt, "pet14")) + 24)
            draw_pill(dst, rx, qy + 158, tag_w, 28, tag_txt, p["amber"],
                      pal_color(mix_rgb(PALETTE_RGB["panel_dark"], PALETTE_RGB["amber"], 0.13)), p["amber"], font="pet14")
        elif expired:
            draw_text(dst, rx, qy + 158, "关闭抽屉再打开也会作废旧码", p["dim"], "pet12")
        else:
            draw_text(dst, rx, qy + 158, "远端地址与设备 ID 保存在本板 agent.json", p["dim"], "pet12")

        for row_item in model.get("rows") or []:
            self._render_sheet_row(dst, p, row_item)
        draw_center(dst, px + pw // 2, py + ph - 22, "一次性配置页 · 关闭抽屉即取消 · 服务器端强制 ID 与名称唯一", p["dim"], "pet12")

    def _render_snowman(self, dst, t):
        """3.6 冬季互动雪人：底/中/头三球 + 纽扣、围巾、胡萝卜鼻、树枝手、小帽子；堆建时按进度逐级长出。"""
        cx = 452
        fx = self.scene_fx if isinstance(self.scene_fx, dict) else None
        building = bool(fx and fx.get("kind") == "snowman_build" and t < float(fx.get("start") or 0) + float(fx.get("dur") or 0))
        prog = 1.0
        if building:
            prog = max(0.0, min(1.0, (t - float(fx.get("start") or 0)) / max(0.1, float(fx.get("dur") or 1.0))))
        theme = self._scene_theme()
        daypart = theme.split("_")[-1]
        snow = pal_color((248, 251, 255))
        shadow = pal_color((198, 218, 238))
        edge = pal_color((132, 166, 198))
        dark = pal_color((48, 60, 74))
        # 雪地投影（底部大球后露出一圈，让白球在亮雪地上也有轮廓）
        if prog > 0.03:
            dst.draw_circle(cx, 297, 24, pal_color((168, 194, 220)) if daypart in ("morning", "day") else pal_color((34, 54, 78)), -1)

        def grow(a, b):
            return max(0.0, min(1.0, (prog - a) / (b - a)))

        for cy, r0, seg in ((276, 22, (0.0, 0.35)), (248, 16, (0.32, 0.68)), (226, 12, (0.65, 0.90))):
            f = grow(seg[0], seg[1])
            if f <= 0.0:
                continue
            rr = max(2, int(round(r0 * (0.3 + 0.7 * f))))
            dst.draw_circle(cx, cy, rr, edge, -1)
            dst.draw_circle(cx, cy, max(1, rr - 1), snow, -1)
            dst.draw_circle(cx - max(2, rr // 3), cy - max(1, rr // 4), max(2, rr // 2), shadow, -1)
            dst.draw_circle(cx - max(2, rr // 3), cy - max(1, rr // 4), max(1, rr // 3), pal_color((255, 255, 255)), -1)
        deco = grow(0.86, 1.0)
        if deco > 0.0:
            # 围巾（红围巾 + 金色条纹 + 垂下的一端）
            if deco > 0.15:
                dst.draw_line(cx - 10, 238, cx + 10, 238, pal_color((206, 72, 66)), 4)
                dst.draw_line(cx + 8, 239, cx + 12, 248, pal_color((206, 72, 66)), 3)
                dst.draw_line(cx - 4, 238, cx + 2, 238, pal_color((246, 196, 84)), 1)
            # 纽扣
            if deco > 0.3:
                for by in (243, 251, 259):
                    dst.draw_circle(cx, by, 2, dark, -1)
            # 五官：眼睛 + 胡萝卜鼻 + 微笑
            if deco > 0.45:
                dst.draw_circle(cx - 4, 222, 2, dark, -1)
                dst.draw_circle(cx + 4, 222, 2, dark, -1)
                dst.draw_line(cx, 225, cx + 10, 227, pal_color((240, 132, 44)), 3)
                dst.draw_line(cx - 3, 230, cx + 3, 230, pal_color((150, 84, 60)), 1)
            # 树枝手臂
            if deco > 0.6:
                branch = pal_color((112, 76, 48))
                dst.draw_line(cx - 14, 250, cx - 30, 240, branch, 2)
                dst.draw_line(cx - 26, 242, cx - 30, 234, branch, 2)
                dst.draw_line(cx + 14, 250, cx + 30, 242, branch, 2)
                dst.draw_line(cx + 27, 244, cx + 32, 236, branch, 2)
            # 小帽子（深蓝桶帽 + 金帽带）
            if deco > 0.8:
                hat = pal_color((44, 66, 96))
                dst.draw_rect(cx - 12, 213, 24, 4, hat, -1)
                dst.draw_rect(cx - 8, 203, 16, 11, hat, -1)
                dst.draw_rect(cx - 8, 211, 16, 2, pal_color((246, 196, 84)), -1)
        if building and prog < 0.95:
            # 堆建时飘起的小雪团
            for i in range(6):
                ph = (prog * 2.2 + i / 6.0) % 1.0
                ang = i * 1.047 + prog * 4.0
                pxx = int(cx + 28 * math.cos(ang) * (1.05 - ph * 0.5))
                pyy = int(288 - 42 * ph - 8 * math.sin(ang))
                dst.draw_circle(pxx, pyy, 2, pal_color((240, 248, 255)), -1)

    def _render_burst(self, dst, cx, cy, p, colors, n, radius, drift=0.0, gravity=0.0, size=3):
        for i in range(n):
            ang = i * 2.399963 + 0.7
            sp = radius * (0.45 + 0.55 * ((i * 37) % 100) / 100.0)
            dist = sp * p
            px = int(cx + math.cos(ang) * dist + drift * p * math.sin(i * 1.3))
            py = int(cy + math.sin(ang) * dist * 0.78 - 20 * math.sin(math.pi * p) + gravity * p * p)
            r = max(1, int(size * (1.0 - p * 0.45)))
            col = pal_color(colors[i % len(colors)])
            dst.draw_circle(px, py, r, col, -1)
            if r > 1:
                dst.draw_circle(px - max(1, r // 2), py - max(1, r // 2), max(1, r - 2), pal_color((255, 250, 236)), -1)

    def _render_snowball_throw(self, dst, p):
        x0, y0, x1, y1 = 368, 230, 452, 250
        for i in range(4):
            bp = p * 1.15 - i * 0.14
            if bp < 0.0 or bp > 1.0:
                continue
            px = int(x0 + (x1 - x0) * bp)
            py = int(y0 + (y1 - y0) * bp - 46 * math.sin(math.pi * bp))
            dst.draw_circle(px, py, 5, pal_color((170, 198, 226)), -1)
            dst.draw_circle(px, py, 4, pal_color((248, 252, 255)), -1)
            dst.draw_circle(px - 1, py - 1, 1, pal_color((255, 255, 255)), -1)
        if p > 0.80:
            ip = min(1.0, (p - 0.80) / 0.20)
            rr = int(6 + 16 * ip)
            for k in range(5):
                ang = k * 1.2566 + 0.3
                px = int(x1 + math.cos(ang) * rr)
                py = int(y1 + math.sin(ang) * rr * 0.72)
                dst.draw_circle(px, py, max(1, int(4 * (1.0 - ip * 0.6))), pal_color((240, 248, 255)), -1)

    def _render_scene_fx(self, dst, t):
        """3.6 互动特效：打雪仗抛物线雪球 / 被雪球击中 / 追花瓣 / 扑萤火虫 / 扫落叶 / 追蝴蝶。"""
        fx = self.scene_fx if isinstance(self.scene_fx, dict) else None
        if not fx:
            return
        kind = str(fx.get("kind") or "")
        start = float(fx.get("start") or 0)
        dur = max(0.1, float(fx.get("dur") or 1.0))
        age = t - start
        if age < 0.0 or age >= dur:
            return
        p = age / dur
        if kind == "snowball_throw":
            self._render_snowball_throw(dst, p)
        elif kind == "snowball_hit":
            self._render_burst(dst, 344, 208, p, [(240, 248, 255), (196, 222, 246), (255, 255, 255)], 10, 50, size=4)
        elif kind == "petals":
            self._render_burst(dst, 330, 200, p, [(246, 168, 196), (255, 206, 224), (236, 116, 152)], 14, 92, drift=32, size=3)
        elif kind == "leaves":
            self._render_burst(dst, 330, 204, p, [(232, 150, 52), (246, 196, 84), (204, 104, 44)], 14, 88, drift=20, gravity=70, size=4)
        elif kind == "butterflies":
            for i in range(8):
                ang = i * 1.9 + p * 3.2
                dist = (18 + 58 * p) * (0.6 + 0.4 * ((i * 29) % 100) / 100.0)
                px = int(330 + math.cos(ang) * dist)
                py = int(200 + math.sin(ang) * dist * 0.72 - 26 * p)
                flap = int(2 + 2 * abs(math.sin(p * 15 + i * 1.7)))
                col = (pal_color((250, 206, 112)), pal_color((176, 214, 248)), pal_color((246, 170, 200)))[i % 3]
                dst.draw_circle(px - flap, py, 3, col, -1)
                dst.draw_circle(px + flap, py, 3, col, -1)
                dst.draw_circle(px, py, 1, pal_color((96, 78, 62)), -1)
        elif kind == "fireflies":
            for i in range(14):
                ang = i * 1.7 + p * 2.4
                rad = 24 + 72 * p * (0.5 + 0.5 * ((i * 29) % 100) / 100.0)
                px = int(330 + math.cos(ang) * rad)
                py = int(205 + math.sin(ang) * rad * 0.7 - 36 * p)
                glow = 0.5 + 0.5 * math.sin(p * 14 + i * 1.3)
                dst.draw_circle(px, py, 4, pal_color((150 + int(40 * glow), 190, 72)), -1)
                dst.draw_circle(px, py, 2, pal_color((255, 244, 152)), -1)

    def _render_scene_weather(self, dst, p, t, theme):
        """3.6 季节环境粒子：冬雪 / 春樱花瓣 / 夏夜萤火虫·昼蝴蝶 / 秋落叶；确定性计算位置，不逐帧 random。"""
        bits = str(theme or "winter_day").split("_")
        season = bits[0] if bits else "winter"
        daypart = bits[1] if len(bits) > 1 else "day"
        sx, sy, sw, sh = [int(v) for v in RECTS["stage"]]
        x0 = sx + 8
        w = max(20, sw - 16)
        y0 = sy + 4
        h = 250
        if season == "winter":
            # 白天晨光雪景用蓝灰雪点保证在亮天空上可见；夜晚用亮白雪点
            col = pal_color((118, 154, 190)) if daypart in ("morning", "day") else pal_color((228, 242, 254))
            for i in range(20):
                sp = 16 + 26 * _scene_hash(i, 1)
                drift = 8 + 16 * _scene_hash(i, 2)
                px = x0 + (_scene_hash(i, 3) * w + t * drift + 9 * math.sin(t * 0.8 + i)) % w
                py = y0 + (_scene_hash(i, 4) * h + t * sp) % h
                rr = 2 if _scene_hash(i, 5) > 0.62 else 1
                dst.draw_circle(int(px), int(py), rr, col, -1)
        elif season == "spring":
            cols = [pal_color((246, 168, 196)), pal_color((255, 214, 228)), pal_color((236, 140, 172))]
            for i in range(12):
                sp = 14 + 18 * _scene_hash(i, 11)
                px = x0 + (_scene_hash(i, 12) * w + t * (14 + 16 * _scene_hash(i, 13)) + 18 * math.sin(t * 1.1 + i * 0.9)) % w
                py = y0 + (_scene_hash(i, 14) * h + t * sp) % h
                col = cols[i % 3]
                wob = int(2 * math.sin(t * 3.0 + i))
                xi, yi = int(px), int(py)
                dst.draw_circle(xi, yi, 2, col, -1)
                dst.draw_circle(xi + 2 + wob, yi - 1, 2, col, -1)
                dst.draw_circle(xi + 1, yi, 1, pal_color((255, 238, 244)), -1)
        elif season == "summer":
            if daypart in ("night", "dusk"):
                for i in range(10):
                    base_x = x0 + _scene_hash(i, 21) * w
                    base_y = y0 + 30 + _scene_hash(i, 22) * (h - 60)
                    px = int(base_x + 14 * math.sin(t * 0.6 + i * 1.7))
                    py = int(base_y + 10 * math.cos(t * 0.45 + i * 2.1))
                    glow = 0.5 + 0.5 * math.sin(t * 2.6 + i * 1.9)
                    dst.draw_circle(px, py, 3, pal_color((150 + int(50 * glow), 190 + int(24 * glow), 72)), -1)
                    dst.draw_circle(px, py, 1 + (1 if glow > 0.72 else 0), pal_color((255, 246, 170)), -1)
            else:
                for i in range(7):
                    px = x0 + (_scene_hash(i, 31) * w + 16 * math.sin(t * 0.7 + i * 2.0)) % w
                    py = y0 + 26 + _scene_hash(i, 32) * (h - 70) + 10 * math.sin(t * 1.3 + i)
                    dst.draw_circle(int(px), int(py), 1, pal_color((255, 240, 170)), -1)
                bcols = [pal_color((250, 206, 112)), pal_color((176, 214, 248))]
                for i in range(2):
                    bx = int(sx + 150 + i * 190 + 34 * math.sin(t * 0.55 + i * 2.2))
                    by = int(sy + 122 + 24 * math.sin(t * 0.9 + i * 2.4))
                    flap = int(3 + 3 * abs(math.sin(t * 6.0 + i)))
                    dst.draw_circle(bx - flap, by, 3, bcols[i], -1)
                    dst.draw_circle(bx + flap, by, 3, bcols[i], -1)
                    dst.draw_circle(bx, by, 1, pal_color((90, 74, 60)), -1)
        else:
            cols = [pal_color((232, 150, 52)), pal_color((246, 196, 84)), pal_color((204, 104, 44)), pal_color((224, 116, 58))]
            for i in range(12):
                sp = 16 + 20 * _scene_hash(i, 41)
                px = x0 + (_scene_hash(i, 42) * w + t * (24 + 16 * _scene_hash(i, 43)) + 20 * math.sin(t * 1.2 + i * 1.1)) % w
                py = y0 + (_scene_hash(i, 44) * h + t * sp) % h
                col = cols[i % 4]
                xi, yi = int(px), int(py)
                dst.draw_circle(xi, yi, 3, col, -1)
                dst.draw_circle(xi + 2, yi - 1, 2, cols[(i + 1) % 4], -1)
                dst.draw_line(xi - 2, yi + 1, xi + 3, yi + 1, pal_color((150, 92, 40)), 1)

    def _render_float_particles(self, dst, p, now):
        """动态粒子层（照顾/升级/场景互动产生的星星、松果、爱心），AI 场景覆盖时也保留。"""
        for pt in self.particles:
            age = (now - pt["born"]) / float(pt["life"])
            if age < 0 or age > 1:
                continue
            px = int(pt["x"] + pt["vx"] * (now - pt["born"]))
            py = int(pt["y"] + pt["vy"] * (now - pt["born"]) + 26.0 * (now - pt["born"]) ** 2)
            sz = max(1, int(3 * (1.0 - age * 0.5)))
            if pt["kind"] == "nut":
                dst.draw_circle(px, py, sz + 1, p["amber"], -1)
                dst.draw_circle(px - 1, py - 1, max(1, sz - 2), p["gold"], -1)
            elif pt["kind"] == "star":
                dst.draw_circle(px, py, sz, p["gold"], -1)
                dst.draw_circle(px, py, max(1, sz - 2), p["cream"], -1)
            elif pt["kind"] == "heart":
                dst.draw_circle(px - 2, py - 1, sz + 1, p["pink"], -1)
                dst.draw_circle(px + 2, py - 1, sz + 1, p["pink"], -1)
            else:
                dst.draw_circle(px, py, sz, p["mint"], -1)

    def _render_stage_live(self, dst, p, t):
        """舞台动态层：按当前季节×时段主题取精灵插画 + 动态雪人 + 互动特效 + 季节粒子 + 生活动作。

        3.7：云端 AI 场景激活时，整幅画面已在底板层绘制（含宠物与天气），这里只叠加动态粒子。
        """
        now = time.monotonic()
        if self._ai_scene_image() is not None:
            self._render_float_particles(dst, p, now)
            return
        form = max(1, min(4, int(self.pet.get("form") or 1)))
        theme = self._scene_theme()
        face = self._scene_face(t)
        pose = int(t * 1.7) % 2
        sprite = _asset_scene(form, face, pose, theme)
        life_act = ""
        if t < float((self.life or {}).get("until") or 0):
            life_act = str(self.life.get("act") or "")
        bob = 0
        if life_act == "stroll":
            bob = int(round(2.0 * math.sin(t * 3.4)))
        elif life_act == "stretch":
            bob = -2 if (t % 1.4) < 0.7 else 1
        elif life_act == "hum":
            bob = int(round(1.5 * math.sin(t * 2.2)))
        drawn = False
        if sprite is not None:
            try:
                dst.draw_image(SCENE_VIEW_X, SCENE_VIEW_Y + bob, sprite)
                drawn = True
            except Exception:
                drawn = False
        if not drawn:
            # 3.6 精灵素材缺失时的兜底：直接矢量画在对应主题舞台底图上，不再铺一块遮住背景的纯色矩形
            draw_pet_character(
                dst, p, 320, 160, form=form, face=face, t=t, scale=1.0,
                blink=(face == "blink"), cheering=max(0.0, self.cheer_until - t),
            )
        # 冬季已堆好的雪人（或正在堆建中）常驻场景，位于宠物右侧、木路牌左侧
        fx = self.scene_fx if isinstance(self.scene_fx, dict) else None
        building_snowman = bool(fx and fx.get("kind") == "snowman_build" and t < float(fx.get("start") or 0) + float(fx.get("dur") or 0))
        if self._snowman_built(theme) or building_snowman:
            self._render_snowman(dst, t)
        self._render_scene_fx(dst, t)
        self._render_scene_weather(dst, p, t, theme)
        self._render_float_particles(dst, p, now)

    def _render_stage_badges(self, dst, p, now):
        """舞台浮层：左上状态胶囊 + 对话气泡（动态，不进入静态缓存）。"""
        unread = int(self.pet.get("unread") or 0)
        ix, iy, iw, ih = [int(v) for v in RECTS["inbox_btn"]]
        if unread > 0:
            draw_card(dst, ix, iy, iw, ih, 10, pal_color(mix_rgb(PALETTE_RGB["panel2"], PALETTE_RGB["amber"], 0.18)), p["amber"], 1)
            draw_icon(dst, "social", ix + 15, iy + ih // 2, p["amber"], p["panel2"])
            draw_text(dst, ix + 28, iy + 7, f"来信 {unread} 条", p["amber"], "pet12")
        elif self.recording:
            draw_pill(dst, ix, iy, iw, ih, "正在聆听", p["red"], p["panel_dark"], p["red"], dot_col=p["red"], font="pet12")
        elif self.busy_op:
            draw_pill(dst, ix, iy, iw, ih, "思考中…", p["amber"], p["panel_dark"], p["amber"], dot_col=p["amber"], font="pet12")
        else:
            mood_label = str(self.pet.get("mood_label") or "悠闲自在")[:4]
            badge_col = p["sky"] if self.pet.get("resting") else p["mint"]
            draw_pill(dst, ix, iy, 100, ih, mood_label, badge_col, p["panel_dark"], p["border_soft"], dot_col=badge_col, font="pet12")
        # 右上角「更多」「档案」小胶囊：更多点开 AI 通话/设置/远端/拍照/识图/社交/来信/委派/朗读/退出；档案看四维/成长/本领/成就
        if self.preview_img is None:
            mx, my, mw, mh = [int(v) for v in RECTS["more_btn"]]
            draw_pill(dst, mx, my, mw, mh, "更多", p["muted"], p["panel_dark"], p["border_soft"], icon="more", icon_col=p["mint"], font="pet12")
            unread = int(self.pet.get("unread") or 0)
            if unread > 0:
                dst.draw_circle(mx + mw - 7, my + 5, 5, p["amber"], -1)
            dx, dy, dw, dh = [int(v) for v in RECTS["dossier_btn"]]
            draw_pill(dst, dx, dy, dw, dh, "档案", p["muted"], p["panel_dark"], p["border_soft"], icon="info", icon_col=p["mint"], font="pet12")

        # 3.7 顶栏中部 AI 场景状态胶囊：绘制中 / 展示中（有气泡时气泡会临时盖住它）
        ai_status = str(self._scene_ai().get("status") or "")
        if self.preview_img is None and ai_status == "generating":
            draw_pill(dst, 232, 56, 144, 28, "AI 绘制中…", p["purple"], p["panel_dark"], p["purple"], icon="ai", icon_col=p["purple"], font="pet12")
        elif self.preview_img is None and self._ai_scene_active():
            draw_pill(dst, 250, 56, 108, 28, "AI 场景", p["purple"], p["panel_dark"], p["purple"], icon="ai", icon_col=p["purple"], font="pet12")
        if self.bubble and now < self.bubble_until:
            bx, by, bw, bh = 146, 62, 252, 38
            draw_card(dst, bx, by, bw, bh, 11, p["cream"], p["amber"], 1)
            draw_card(dst, bx + 10, by + bh - 2, 8, 6, 2, p["cream"], p["cream"], 0)
            lines = wrap_lines(self.bubble, bw - 16, font="pet12", max_lines=2)
            draw_text(dst, bx + 8, by + 3, lines[0], p["dark_eye"], "pet12")
            if len(lines) > 1:
                draw_text(dst, bx + 8, by + 20, lines[1], p["dark_eye"], "pet12")

    def _render_stats(self, dst, p):
        """3.5 状态条（30px 高）：4 项四维等宽铺开（标签 + 细条 + 数值）；经验条移到舞台底缘细线。"""
        sx, sy, sw, sh = [int(v) for v in RECTS["stats_card"]]
        draw_shadow_card(dst, sx, sy, sw, sh, 9, p["panel"], p["border_soft"], shadow=True, shadow_dy=2)
        items = [
            ("饱食", int(self.pet.get("satiety") or 0), p["mint"]),
            ("心情", int(self.pet.get("mood") or 0), p["amber"]),
            ("精力", int(self.pet.get("energy") or 0), p["sky"]),
            ("亲密", int(self.pet.get("affection") or 0), p["pink"]),
        ]
        col_w = 147
        for i, (label, val, col) in enumerate(items):
            ix = sx + 8 + i * 151
            v = max(0, min(100, val))
            draw_text(dst, ix, sy + 5, label, p["muted"], "pet12")
            draw_bar(dst, ix + 32, sy + 11, col_w - 32 - 24, 8, v / 100.0, col, p["panel_dark"])
            draw_right(dst, ix + col_w, sy + 5, str(v), p["text"], "pet12")

    def _render_mic_card(self, dst, p, t, rect):
        """按住说话主卡片（陪伴页 286×54 / 对话页 420×50 共用）。"""
        mx, my, mw, mh = [int(v) for v in rect]
        mic_fill = p["panel"]
        mic_border = pal_color(mix_rgb(PALETTE_RGB["border"], PALETTE_RGB["mint"], 0.55))
        if self.recording:
            mic_fill = pal_color(mix_rgb(PALETTE_RGB["panel"], PALETTE_RGB["red"], 0.26 if int(t * 4) % 2 == 0 else 0.12))
            mic_border = p["red"]
        elif self.busy_op:
            mic_border = pal_color(mix_rgb(PALETTE_RGB["border"], PALETTE_RGB["amber"], 0.6))
        draw_shadow_card(dst, mx, my, mw, mh, 13, mic_fill, mic_border, border_w=2, shadow=True, shadow_dy=3)

        icx, icy = mx + 32, my + mh // 2
        ring_col = p["red"] if self.recording else (p["amber"] if self.busy_op else p["mint"])
        dst.draw_circle(int(icx), int(icy), 19, ring_col, 2)
        dst.draw_circle(int(icx), int(icy), 16, p["panel_dark"], -1)
        draw_icon(dst, "mic", icx, icy - 1, ring_col, p["panel_dark"])

        if self.recording:
            for i, base_h in enumerate((9, 17, 13, 20)):
                hh = int(base_h * (0.45 + 0.55 * abs(math.sin(t * 11.0 + i * 1.3))))
                bx_b = mx + mw - 42 + i * 8
                round_rect(dst, bx_b, my + mh // 2 - hh // 2, 4, hh, 2, p["red"])
            draw_text(dst, mx + 60, my + 7, "松开发送", p["text"], "pet18")
            dur = time.monotonic() - self.record_started
            draw_text(dst, mx + 60, my + 31, f"聆听 {dur:.1f}s · 说完松开", p["amber"], "pet12")
        elif self.voice.state == "loading":
            draw_text(dst, mx + 60, my + 7, "语音加载中…", p["amber"], "pet18")
            draw_text(dst, mx + 60, my + 31, f"已等 {self.voice.loading_seconds()}s · 可用下方按钮", p["muted"], "pet12")
        elif self.voice.state == "error" and self.recorder is None:
            draw_text(dst, mx + 60, my + 7, "点下方按钮互动", p["text"], "pet16")
            draw_text(dst, mx + 60, my + 31, "麦克风重试中 · 按钮照常", p["muted"], "pet12")
        else:
            label = f"忙：{self.busy_label}"[:8] if self.busy_op else "按住说话"
            draw_text(dst, mx + 60, my + 7, label, p["amber"] if self.busy_op else p["text"], "pet18")
            sub = f"Agent 执行中 {int(t - self.busy_since)}s" if self.busy_op else "全权限 Agent · 离线识别"
            draw_text(dst, mx + 60, my + 31, sub, p["amber"] if self.busy_op else p["mint"], "pet12")

    def _render_home_controls(self, dst, p, t):
        """3.5 舞台内悬浮 Dock：4 个圆形照顾键（56px，点开抽屉）+ 按住说话长条；不再占底部整行。"""
        resting = bool(self.pet.get("resting"))
        sleep_label = "叫醒" if resting else "睡觉"
        sleep_icon, sleep_rgb, sleep_col = ("sun", PALETTE_RGB["amber"], p["amber"]) if resting else ("sleep", PALETTE_RGB["sky"], p["sky"])
        care = [
            ("feed", "喂食", "feed", PALETTE_RGB["amber"], p["amber"]),
            ("play", "玩耍", "play", PALETTE_RGB["green"], p["green"]),
            ("train", "训练", "train", PALETTE_RGB["purple"], p["purple"]),
            ("sleep", sleep_label, sleep_icon, sleep_rgb, sleep_col),
        ]
        ax, ay, aw, ah = [int(v) for v in RECTS["dock"]]
        draw_shadow_card(dst, ax, ay, aw, ah, 20, pal_color((13, 22, 37)), p["border_soft"], shadow=True, shadow_dy=2)
        for key, label, icon_kind, accent_rgb, accent_col in care:
            cx0, cy0, cw, ch = [int(v) for v in RECTS[key]]
            ccx, ccy = cx0 + cw // 2, cy0 + ch // 2
            border = pal_color(mix_rgb(PALETTE_RGB["border"], accent_rgb, 0.62))
            fill = pal_color(mix_rgb(PALETTE_RGB["panel2"], accent_rgb, 0.16))
            dst.draw_circle(ccx, ccy, cw // 2, border, -1)
            dst.draw_circle(ccx, ccy, cw // 2 - 2, fill, -1)
            draw_icon(dst, icon_kind, ccx, cy0 + 19, accent_col, fill)
            draw_center(dst, ccx, cy0 + 33, label, p["text"] if not resting or key != "sleep" else p["amber"], "pet12")

        self._render_mic_card(dst, p, t, RECTS["mic"])

    def _render_swipe_bar(self, dst, p):
        """3.5 底部滑动指示条（替代原 6 个 Tab）：‹ ● ○ ○ ○ ○ ○ 当前页名 › —— 提示可左右滑动，指示当前页。"""
        sx, sy, sw, sh = SWIPE_STRIP_RECT
        view = self.view if self.view in PAGE_LABELS else "home"
        draw_card(dst, sx, sy, sw, sh, 14, pal_color((14, 24, 40)), p["border"], 1)
        idx = PAGE_ORDER.index(view)
        n = len(PAGE_ORDER)
        # 3.7.1：箭头改用矢量折线并以条带垂直中线 cy 为几何中心（原 pet20 字形墨迹中心比中线高 8px）
        cy = sy + sh // 2
        draw_chevron(dst, sx + 40, cy, -1, p["mint"] if idx > 0 else p["dim"])
        draw_chevron(dst, sx + sw - 40, cy, 1, p["mint"] if idx < n - 1 else p["dim"])
        label = PAGE_LABELS.get(view, "")
        widths = [18 if i == idx else 6 for i in range(n)]
        gaps = 6
        total_w = sum(widths) + gaps * (n - 1) + 8 + text_width(label, "pet14")
        cur = sx + (sw - total_w) // 2
        for i, wdt in enumerate(widths):
            if i == idx:
                round_rect(dst, cur, cy - 3, wdt, 6, 3, p["mint"])
            else:
                dst.draw_circle(cur + 3, cy, 3, p["border"], -1)
            cur += wdt + gaps
        draw_text(dst, cur + 2, sy + 5, label, p["mint"], "pet14")

    def _render_chat_view(self, dst, p, t):
        px, py, pw, ph = [int(v) for v in RECTS["chat_panel"]]
        draw_shadow_card(dst, px, py, pw, ph, 14, p["panel"], p["border"], shadow=True, shadow_dy=3)
        inner_top = py + 8
        inner_bottom = py + ph - 8
        visible = inner_bottom - inner_top
        items, total = self._chat_layout()

        if not items:
            draw_center(dst, px + pw // 2, py + 86, "还没有对话，和我聊聊吧", p["text"], "pet18")
            draw_center(dst, px + pw // 2, py + 122, "点下方快捷指令，或按住说话", p["muted"], "pet14")
            draw_center(dst, px + pw // 2, py + 148, "能对话 · 看实时画面 · 用工具 · 定提醒", p["dim"], "pet14")
        else:
            max_scroll = max(0, total - visible)
            scroll = max(0, min(int(self.chat_scroll), max_scroll))
            self.chat_scroll = scroll
            y_base = inner_bottom + scroll
            for it in reversed(items):
                by = y_base - it["h"]
                if by + it["h"] <= inner_top:
                    break
                if by >= inner_top:
                    if it["role"] == "user":
                        bx = px + pw - 8 - it["w"]
                        fill = pal_color((18, 54, 50))
                        border = pal_color((34, 110, 96))
                        who_col = p["mint"]
                        who = "我"
                    else:
                        bx = px + 8
                        fill = p["panel2"]
                        border = p["border"]
                        who_col = p["amber"]
                        who = str(self.pet.get("name") or "果仔")[:4]
                    draw_card(dst, bx, by, it["w"], it["h"], 12, fill, border, 1)
                    try:
                        tm = time.strftime("%H:%M", time.localtime(it["ts"])) if it["ts"] else ""
                    except Exception:
                        tm = ""
                    head = f"{who}  ·  {tm}" if tm else who
                    draw_text(dst, bx + 10, by + 6, head[:14], who_col, "pet12")
                    ly = by + 24
                    for ln in it["lines"]:
                        draw_text(dst, bx + 10, ly, ln, p["text"], "pet14")
                        ly += 19
                y_base = by - 8
            if max_scroll > 0:
                track_x = px + pw - 8
                track_y = inner_top + 2
                track_h = visible - 4
                round_rect(dst, track_x, track_y, 3, track_h, 1, p["panel_dark"])
                thumb_h = max(18, int(track_h * visible / float(max(1, total))))
                ratio = scroll / float(max_scroll)
                thumb_y = int(track_y + (track_h - thumb_h) * ratio)
                round_rect(dst, track_x, thumb_y, 3, thumb_h, 1, p["border"])

        if self.busy_op:
            draw_pill(dst, px + pw - 128, py + 8, 118, 24, f"思考中 {int(t - self.busy_since)}s", p["amber"], p["panel_dark"], p["panel"], dot_col=p["amber"], font="pet12")

        # 右侧竖排 4 个 46×46 按钮
        for key, ch, sub in (("chat_page_up", "▲", "更早"), ("chat_page_down", "▼", "更新")):
            rx, ry, rw, rh = [int(v) for v in RECTS[key]]
            draw_card(dst, rx, ry, rw, rh, 10, p["panel2"], p["border"])
            draw_center(dst, rx + rw // 2, ry + 5, ch, p["muted"], "pet14")
            draw_center(dst, rx + rw // 2, ry + 24, sub, p["dim"], "pet12")
        rx, ry, rw, rh = [int(v) for v in RECTS["chat_speak"]]
        draw_card(dst, rx, ry, rw, rh, 10, p["panel2"], pal_color(mix_rgb(PALETTE_RGB["border"], PALETTE_RGB["amber"], 0.55)))
        draw_icon(dst, "speak", rx + rw // 2, ry + 15, p["amber"], p["panel2"])
        draw_center(dst, rx + rw // 2, ry + 27, "朗读", p["amber"], "pet12")
        rx, ry, rw, rh = [int(v) for v in RECTS["chat_clear"]]
        draw_card(dst, rx, ry, rw, rh, 10, p["panel2"], pal_color(mix_rgb(PALETTE_RGB["border"], PALETTE_RGB["red"], 0.5)))
        draw_center(dst, rx + rw // 2, ry + 3, "×", p["red"], "pet18")
        draw_center(dst, rx + rw // 2, ry + 27, "清空", p["red"], "pet12")

        # 快捷指令 chips（42 高）
        for key, label in (("chip_status", "看状态"), ("chip_photo", "拍一张"), ("chip_social", "去串门"), ("chip_vision", "云端识图")):
            rx, ry, rw, rh = [int(v) for v in RECTS[key]]
            draw_card(dst, rx, ry, rw, rh, 12, p["panel2"], p["border"])
            draw_center(dst, rx + rw // 2, ry + (rh - 16) // 2 - 2, label, p["sky"], "pet16")

        # 底行：按住说话 / 朗读 / 最新
        self._render_mic_card(dst, p, t, RECTS["chat_mic"])
        draw_button(dst, RECTS["chat_speak_bottom"], "朗读", p, border=pal_color(mix_rgb(PALETTE_RGB["border"], PALETTE_RGB["amber"], 0.55)), fill=p["panel2"], font="pet16", icon="speak", icon_col=p["amber"], label_color=p["amber"])
        at_latest = self.chat_scroll <= 0
        draw_button(dst, RECTS["chat_latest"], "最新", p, border=p["border_soft"] if at_latest else p["mint"], fill=p["panel2"], font="pet16", label_color=p["muted"] if at_latest else p["mint"])

    def _render_pager(self, dst, p, up_rect, down_rect, page, pages):
        for rect, ch, label, enabled in ((up_rect, "▲", "上页", page > 0), (down_rect, "▼", "下页", page < pages - 1)):
            rx, ry, rw, rh = [int(v) for v in rect]
            col = p["muted"] if enabled else p["dim"]
            draw_card(dst, rx, ry, rw, rh, 10, p["panel2"], p["border"])
            draw_center(dst, rx + rw // 2, ry + 5, ch, col, "pet14")
            draw_center(dst, rx + rw // 2, ry + 24, label, p["dim"], "pet12")

    def _render_tools_empty(self, dst, p):
        """3.8 空态：一个完整大卡片 + 三行说明，不再堆小胶囊。"""
        cx, cy, cw, ch = TOOL_CARD_X, TOOL_CARD_Y, TOOL_CARD_W, TOOLS_RESULT_RECT[3]
        draw_card(dst, cx, cy, cw, ch, 14, pal_color(mix_rgb(PALETTE_RGB["panel"], PALETTE_RGB["mint"], 0.08)),
                  pal_color(mix_rgb(PALETTE_RGB["border"], PALETTE_RGB["mint"], 0.45)), 1)
        draw_text(dst, cx + 22, cy + 22, "还没有自定义小工具", p["mint"], "pet20")
        lines = [
            "点下方「＋ 添加常用」一键添加：查温度 / 磁盘占用 / 进程排行",
            "需要 HTTP 工具或 MCP 服务，用「＋ 扫码加能力」手机扫码配置",
            "添加后这里会变成大卡片，点一下卡片就会运行",
        ]
        yy = cy + 66
        for ln in lines:
            for seg in wrap_lines(ln, cw - 44, font="pet14", max_lines=2):
                draw_text(dst, cx + 22, yy, seg, p["muted"], "pet14")
                yy += 23
            yy += 6

    def _render_tools_result(self, dst, p):
        """3.8 工具执行结果浮层：大字号标题 + 原始 stdout/stderr 前 5 行 + 点击关闭提示。"""
        res = self.tool_result if isinstance(self.tool_result, dict) else None
        if not res:
            return
        rx, ry, rw, rh = [int(v) for v in TOOLS_RESULT_RECT]
        ok = bool(res.get("ok"))
        acc_key = "mint" if ok else "red"
        acc = p[acc_key]
        acc_rgb = PALETTE_RGB[acc_key]
        fill = pal_color(mix_rgb(PALETTE_RGB["panel2"], acc_rgb, 0.10))
        border = pal_color(mix_rgb(PALETTE_RGB["border"], acc_rgb, 0.62))
        draw_shadow_card(dst, rx, ry, rw, rh, 14, fill, border, shadow=True, shadow_dy=3)
        draw_card(dst, rx + 16, ry + 18, 6, 26, 3, acc, acc, 0)
        title = wrap_lines(str(res.get("title") or "工具结果"), rw - 180, font="pet20", max_lines=1)[0]
        draw_text(dst, rx + 32, ry + 16, title, acc, "pet20")
        meta = str(res.get("meta") or "")
        if meta:
            mt = int(text_width(meta, "pet12"))
            draw_text(dst, rx + rw - 18 - mt, ry + 25, meta, p["dim"], "pet12")
        dst.draw_line(int(rx + 20), int(ry + 54), int(rx + rw - 20), int(ry + 54), p["border_soft"], 1)
        body = str(res.get("text") or "").strip() or "没有输出"
        lines = wrap_lines(body, rw - 44, font="pet14", max_lines=5)
        yy = ry + 64
        for ln in lines:
            draw_text(dst, rx + 22, yy, ln, p["text"] if ok else pal_color((255, 214, 214)), "pet14")
            yy += 21
        draw_center(dst, rx + rw // 2, ry + rh - 26, "点一下关闭 · 完整结果已存到「对话」页", p["dim"], "pet12")

    def _render_tools_view(self, dst, p, t):
        """3.8 精简工具页：顶栏标题+管理入口 / 两张 612×96 大卡片（整卡点按运行）/ 翻页或提示 / 底部两个大按钮。"""
        tools = list(self.pet.get("custom_tools") or [])
        total = len(tools)
        pages = max(1, (total + TOOLS_PAGE_SIZE - 1) // TOOLS_PAGE_SIZE)
        self.tools_page = max(0, min(int(self.tools_page or 0), pages - 1))
        page = int(self.tools_page)

        # 标题行：只保留标题、数量提示和「管理工具」（删除收进抽屉）
        draw_text(dst, 18, 54, "我的工具", p["text"], "pet20")
        draw_text(dst, 122, 62, f"{total}/{MAX_CUSTOM_TOOLS} · 点卡片运行", p["dim"], "pet12")
        mx, my, mw, mh = [int(v) for v in RECTS["tools_manage"]]
        draw_card(dst, mx, my, mw, mh, 12, p["panel2"], p["border"], 1)
        draw_center(dst, mx + mw // 2, my + 11, "管理工具", p["muted"], "pet14")

        start = self._page_start(total, TOOLS_PAGE_SIZE, page)
        shown = tools[start:start + TOOLS_PAGE_SIZE]
        if total == 0:
            self._render_tools_empty(dst, p)
        for i, tool in enumerate(shown):
            cx, cy, cw, ch = TOOL_CARD_X, TOOL_CARD_Y + i * TOOL_CARD_STEP, TOOL_CARD_W, TOOL_CARD_H
            tid = str(tool.get("id") or tool.get("name") or "")
            running = bool(self._tool_running and str(self._tool_running.get("id") or "") == tid and self.busy_op == "运行工具")
            border = p["amber"] if running else p["border"]
            draw_shadow_card(dst, cx, cy, cw, ch, 14, p["panel"], border, shadow=True, shadow_dy=2)
            draw_card(dst, cx + 12, cy + 18, 4, ch - 36, 2, p["amber"] if running else p["mint"], p["amber"] if running else p["mint"], 0)
            name = str(tool.get("name") or "工具")[:12]
            draw_text(dst, cx + 26, cy + 12, wrap_lines(name, 400, font="pet20", max_lines=1)[0], p["text"], "pet20")
            draw_text(dst, cx + 26, cy + 44, f"已运行 {int(tool.get('run_count') or 0)} 次 · 整张卡片都可点", p["dim"], "pet12")
            desc = str(tool.get("description") or "").strip()
            cmd = str(tool.get("command") or "").strip()
            sub = (desc + " · " + cmd) if desc and cmd else (desc or cmd)
            # 右侧留出 116px 运行按钮，说明文字最多画到按钮左边 12px
            sub_w = max(120, (cx + cw - 12 - 116) - 12 - (cx + 26))
            draw_text(dst, cx + 26, cy + 66, wrap_lines(sub, sub_w, font="pet12", max_lines=1)[0], p["muted"], "pet12")
            bx, by, bw, bh = cx + cw - 12 - 116, cy + (ch - 54) // 2, 116, 54
            if running:
                draw_card(dst, bx, by, bw, bh, 12, pal_color(mix_rgb(PALETTE_RGB["panel2"], PALETTE_RGB["amber"], 0.22)), p["amber"], 2)
                draw_center(dst, bx + bw // 2, by + 17, "运行中…", p["amber"], "pet16")
            else:
                draw_card(dst, bx, by, bw, bh, 12, pal_color(mix_rgb(PALETTE_RGB["panel2"], PALETTE_RGB["mint"], 0.26)), p["mint"], 2)
                draw_center(dst, bx + bw // 2, by + 15, "运行", p["mint"], "pet20")

        # 翻页行（仅多页时出现）；单页时这行显示操作提示或运行状态
        if pages > 1:
            ux, uy, uw, uh = [int(v) for v in RECTS["tools_page_up"]]
            dx2, dy2, dw2, dh2 = [int(v) for v in RECTS["tools_page_down"]]
            col_prev = p["muted"] if page > 0 else p["dim"]
            col_next = p["muted"] if page < pages - 1 else p["dim"]
            draw_card(dst, ux, uy, uw, uh, 12, p["panel2"], p["border"], 1)
            draw_center(dst, ux + uw // 2, uy + 14, "‹ 上一页", col_prev, "pet16")
            draw_card(dst, dx2, dy2, dw2, dh2, 12, p["panel2"], p["border"], 1)
            draw_center(dst, dx2 + dw2 // 2, dy2 + 14, "下一页 ›", col_next, "pet16")
            draw_center(dst, 320, 324, f"{page + 1} / {pages}", p["text"], "pet16")
        else:
            if self.busy_op == "运行工具" and self._tool_running:
                draw_center(dst, 320, 324, f"正在运行「{str(self._tool_running.get('name') or '')[:10]}」…", p["amber"], "pet14")
            elif self.tool_result:
                draw_center(dst, 320, 324, "结果卡片点一下即可关闭", p["dim"], "pet12")
            else:
                draw_center(dst, 320, 326, "点工具卡片即可运行 · 结果会直接显示在工具页", p["dim"], "pet12")

        # 底部两个大按钮（52px 高）：添加常用（打开大行抽屉）/ 扫码加能力（HTTP + MCP）
        http_n = len([x for x in (self.external_tools or []) if str(x.get("kind") or "") != "mcp"])
        mcp_n = len(self.external_servers or [])
        ax, ay, aw, ah = [int(v) for v in RECTS["tool_add_preset"]]
        draw_card(dst, ax, ay, aw, ah, 13, pal_color(mix_rgb(PALETTE_RGB["panel2"], PALETTE_RGB["mint"], 0.14)), p["mint"], 2)
        draw_center(dst, ax + aw // 2, ay + 14, "＋ 添加常用", p["mint"], "pet18")
        ex, ey, ew, eh = [int(v) for v in RECTS["tools_add_ext"]]
        draw_card(dst, ex, ey, ew, eh, 13, pal_color(mix_rgb(PALETTE_RGB["panel2"], PALETTE_RGB["mint"], 0.14)), p["mint"], 2)
        draw_center(dst, ex + ew // 2, ey + 5, "＋ 扫码加能力", p["mint"], "pet16")
        draw_center(dst, ex + ew // 2, ey + 29, f"HTTP {http_n} · MCP 服务 {mcp_n} · 手机扫码配置", p["muted"], "pet12")

        # 结果浮层最后画，覆盖卡片区但不遮住底部按钮和翻页
        if isinstance(self.tool_result, dict):
            self._render_tools_result(dst, p)

    def _render_sched_empty(self, dst, p):
        draw_card(dst, 14, 80, 552, 140, 12, pal_color(mix_rgb(PALETTE_RGB["panel"], PALETTE_RGB["amber"], 0.08)), pal_color(mix_rgb(PALETTE_RGB["border"], PALETTE_RGB["amber"], 0.45)))
        draw_text(dst, 30, 94, "还没有定时任务", p["amber"], "pet18")
        lines = [
            "点下方快捷添加，或者按住说话 / 在对话里说：",
            "「每天 8 点提醒我喝水」 「每 30 分钟提醒我起来活动」",
            "「10 分钟后提醒我收衣服」",
        ]
        yy = 128
        for ln in lines:
            for seg in wrap_lines(ln, 512, font="pet14", max_lines=2):
                draw_text(dst, 30, yy, seg, p["muted"], "pet14")
                yy += 22

    def _render_sched_view(self, dst, p, t):
        scheds = self.pet.get("schedules") or []
        total = len(scheds)
        pages = max(1, (total + SCHED_PAGE_SIZE - 1) // SCHED_PAGE_SIZE)
        self.sched_page = max(0, min(int(self.sched_page or 0), pages - 1))
        enabled_n = sum(1 for s in scheds if s.get("enabled", True))
        draw_text(dst, 18, 54, f"定时任务 ({total}/{MAX_SCHEDULES}) · 启用 {enabled_n}", p["text"], "pet16")
        if not getattr(self, "connected", False):
            # 后台 Agent 不在时列表是空的，很容易被误读成“任务丢了”，这里必须说清楚
            draw_text(dst, 18, 34, "⚠ 后台 Agent 未运行，定时任务此刻不会触发", p["amber"], "pet12")

        start = self._page_start(total, SCHED_PAGE_SIZE, self.sched_page)
        shown = scheds[start:start + SCHED_PAGE_SIZE]
        if total == 0:
            self._render_sched_empty(dst, p)
        now = time.time()
        for i, s in enumerate(shown):
            cy = 80 + i * 72
            enabled = bool(s.get("enabled", True))
            draw_shadow_card(dst, 14, cy, 552, 66, 12, p["panel"], p["border"], shadow=True, shadow_dy=2)
            draw_text(dst, 26, cy + 5, str(s.get("title") or "提醒")[:12], p["text"] if enabled else p["muted"], "pet18")
            # 第二行：计划/下次时间；第三行：上次执行结果（任务记录，正常巡检不进对话也能在这里看到）
            draw_text(dst, 26, cy + 27, wrap_lines(describe_schedule_local(s, now, with_last=False), 366, font="pet12", max_lines=1)[0], p["muted"] if enabled else p["dim"], "pet12")
            last_ts = float(s.get("last_ts") or 0)
            last_res = " ".join(str(s.get("last_result") or "").split())
            if last_ts > 0:
                last_ok = s.get("last_ok")
                tag = "成功" if last_ok is True else ("失败" if last_ok is False else "已响")
                rec = f"上次 {time.strftime('%H:%M', time.localtime(last_ts))} {tag}"
                if last_res:
                    rec += f" · {last_res}"
                rec_col = (p["mint"] if last_ok is True else p["amber"]) if enabled else p["dim"]
                draw_text(dst, 26, cy + 45, wrap_lines(rec, 366, font="pet12", max_lines=1)[0], rec_col, "pet12")
            tx, ty, tw, th = 398, cy + 11, 86, 44
            if enabled:
                draw_card(dst, tx, ty, tw, th, 10, pal_color((16, 52, 46)), p["mint"], 1)
                draw_center(dst, tx + tw // 2, ty + 12, "开", p["mint"], "pet16")
            else:
                draw_card(dst, tx, ty, tw, th, 10, p["panel2"], p["dim"], 1)
                draw_center(dst, tx + tw // 2, ty + 12, "关", p["dim"], "pet16")
            dx, dy, dw, dh = 492, cy + 11, 50, 44
            draw_card(dst, dx, dy, dw, dh, 10, pal_color(mix_rgb(PALETTE_RGB["panel2"], PALETTE_RGB["red"], 0.28)), p["red"], 1)
            draw_center(dst, dx + dw // 2, dy + 12, "删", p["red"], "pet16")

        self._render_pager(dst, p, RECTS["sched_page_up"], RECTS["sched_page_down"], self.sched_page, pages)

        draw_text(dst, 18, 300, "快速添加（点一下就能创建）", p["text"], "pet14")
        for key, label in (("sched_chip1", "每天08:00 · 汇报"), ("sched_chip2", "每30分钟 · 巡检"), ("sched_chip3", "21:30 · 休息提醒")):
            rx, ry, rw, rh = [int(v) for v in RECTS[key]]
            draw_card(dst, rx, ry, rw, rh, 12, p["panel2"], p["border"])
            draw_center(dst, rx + rw // 2, ry + (rh - 16) // 2 - 2, label, p["sky"], "pet16")
        draw_text(dst, 18, 382, "语音说：「每天8点提醒我喝水」「10分钟后提醒我收衣服」", p["dim"], "pet12")
        draw_text(dst, 18, 402, "到点后：正常只记任务行不刷对话；异常或需确认才进对话并提醒", p["dim"], "pet12")

    def _render_live_view(self, dst, p, t):
        vx, vy, vw, vh = [int(v) for v in RECTS["viewfinder"]]
        draw_card(dst, vx - 3, vy - 3, vw + 6, vh + 6, 12, p["panel"], p["border"], 2)
        frame = self.live_frame
        drawn = False
        if frame is not None:
            try:
                dst.draw_image(vx, vy, frame)
                drawn = True
            except Exception:
                drawn = False
        if not drawn:
            draw_card(dst, vx, vy, vw, vh, 8, p["deep"], p["border_soft"], 1)
            if self.live_err:
                draw_center(dst, vx + vw // 2, vy + vh // 2 - 24, "实时画面暂不可用", p["amber"], "pet18")
                for i, seg in enumerate(wrap_lines(self.live_err, vw - 40, font="pet14", max_lines=2)):
                    draw_center(dst, vx + vw // 2, vy + vh // 2 + 4 + i * 22, seg, p["muted"], "pet14")
                draw_center(dst, vx + vw // 2, vy + vh // 2 + 54, "点「关闭」返回，或稍后再进画面页重试", p["dim"], "pet12")
            elif self.live_cam is not None:
                draw_center(dst, vx + vw // 2, vy + vh // 2 - 10, "正在取景…", p["text"], "pet18")
            else:
                draw_center(dst, vx + vw // 2, vy + vh // 2 - 10, "正在启动相机…", p["text"], "pet18")

        draw_pill(dst, vx + 8, vy + 8, 88, 28, "LIVE", p["red"], p["panel_dark"], p["red"], dot_col=p["red"], font="pet14")
        if frame is not None and self.live_fps > 0:
            draw_right(dst, vx + vw - 10, vy + 16, f"{int(round(self.live_fps))} fps · 480×320", p["text"], "pet12")

        note_active = bool(self.live_note and time.monotonic() < self.live_note_until)
        note = self.live_note if note_active else "说「你看到了什么」可直接问宠物 · 实时取景不录像"
        draw_card(dst, vx + 8, vy + vh - 40, vw - 16, 32, 9, p["panel_dark"], p["border"], 1)
        draw_center(dst, vx + vw // 2, vy + vh - 31, note[:30], p["amber"] if note_active else p["muted"], "pet14")

        for key, label, col, accent in (
            ("live_snap", "拍一张", p["sky"], (125, 211, 252)),
            ("live_ask", "问问宠物", p["mint"], PALETTE_RGB["mint"]),
            ("live_close", "关闭", p["red"], PALETTE_RGB["red"]),
        ):
            rx, ry, rw, rh = [int(v) for v in RECTS[key]]
            b_col = pal_color(mix_rgb(PALETTE_RGB["border"], accent, 0.55))
            fill = pal_color(mix_rgb(PALETTE_RGB["panel2"], accent, 0.18)) if key == "live_ask" else p["panel2"]
            draw_card(dst, rx, ry, rw, rh, 12, fill, b_col, 2 if key == "live_ask" else 1)
            draw_center(dst, rx + rw // 2, ry + 15, label, col, "pet18")

    def _render_bridge_view(self, dst, p, t):
        """设备（原 DeviceBridge 前台应用，3.0 并入）：状态条 + 6 个跨板动作 + 刷新 + 最近结果卡。"""
        bridge = self.bridge if isinstance(self.bridge, dict) else {}
        dev = str(bridge.get("device_id") or "本机")[:10]
        mode = "直连" if str(bridge.get("mode") or "hub") == "direct" else "中继"
        link_ok = bool(bridge.get("link_online"))
        peers = "、".join(str(x) for x in (bridge.get("peers") or [])) or "未配置"
        link_txt = f"{mode}·{'在线' if link_ok else '离线'}"

        # 顶部状态条：本机 / 链路 / 对端
        draw_shadow_card(dst, 14, 54, 612, 44, 12, p["panel"], p["border_soft"], shadow=True, shadow_dy=2)
        cols = (
            ("本机", dev, p["mint"], self.connected),
            ("链路", link_txt, p["green"] if link_ok else p["amber"], link_ok),
            ("对端", peers, p["sky"], bool(bridge.get("peers"))),
        )
        for i, (lab, val, col, st_ok) in enumerate(cols):
            cx = 26 + i * 202
            if i > 0:
                dst.draw_rect(cx - 12, 62, 1, 28, p["border_soft"], -1)
            draw_text(dst, cx, 61, lab, p["dim"], "pet12")
            draw_text(dst, cx, 76, str(val)[:10], col if st_ok else p["muted"], "pet16")

        # 6 个跨板动作：2 列 × 3 行，296×54
        items = (
            ("b_ping", "测试连通", "对端 ping 往返 · 看链路通不通", PALETTE_RGB["mint"], p["mint"]),
            ("b_info", "系统信息", "主机 · 内存 · 温度 · 运行时长", (56, 189, 248), p["sky"]),
            ("b_capture", "对端拍照", "抓拍一张并回传预览", (251, 191, 36), p["amber"]),
            ("b_led", "补光灯", f"对端 LED · 当前{'开' if self.led_on else '关'}（点一下切换）", (255, 214, 92), p["gold"]),
            ("b_ai_auto", "AI 互聊", "本端 ⇄ 对端 AI 聊 2 轮", (167, 139, 250), p["purple"]),
            ("b_ai_chat", "问对端 AI", "让对端 AI 回你一句", (244, 114, 182), p["pink"]),
        )
        for key, title, sub, accent_rgb, accent in items:
            rx, ry, rw, rh = [int(v) for v in RECTS[key]]
            fill = pal_color(mix_rgb(PALETTE_RGB["panel2"], accent_rgb, 0.14))
            border = pal_color(mix_rgb(PALETTE_RGB["border"], accent_rgb, 0.5))
            draw_card(dst, rx, ry, rw, rh, 12, fill, border, 1)
            round_rect(dst, rx + 10, ry + 12, 4, rh - 24, 2, accent)
            draw_text(dst, rx + 22, ry + 7, title, p["text"], "pet18")
            draw_text(dst, rx + 22, ry + 32, sub[:24], p["muted"], "pet12")

        # 刷新状态（宽按钮 612×48）
        rx, ry, rw, rh = [int(v) for v in RECTS["b_refresh"]]
        draw_card(dst, rx, ry, rw, rh, 12, p["panel2"], pal_color(mix_rgb(PALETTE_RGB["border"], PALETTE_RGB["mint"], 0.45)))
        draw_center(dst, rx + rw // 2, ry + 14, "刷新状态 · 重新检测本机与对端", p["mint"], "pet16")

        # 最近一次结果（标题 + 2 行正文）
        res = self.bridge_result if isinstance(self.bridge_result, dict) else {}
        ok = bool(res.get("ok", True))
        accent_rgb = PALETTE_RGB["mint"] if ok else PALETTE_RGB["red"]
        border = pal_color(mix_rgb(PALETTE_RGB["border"], accent_rgb, 0.55))
        draw_card(dst, 14, 344, 612, 72, 12, p["panel"], border, 1)
        res_col = p["green"] if ok else p["red"]
        dst.draw_circle(30, 363, 4, res_col, -1)
        draw_text(dst, 40, 352, str(res.get("title") or "设备桥")[:24], res_col, "pet16")
        body = str(res.get("body") or "")
        for i, seg in enumerate(wrap_lines(body, 580, font="pet14", max_lines=2)):
            draw_text(dst, 26, 374 + i * 19, seg, p["muted"], "pet14")
        if self.busy_op:
            draw_pill(dst, 494, 350, 122, 24, f"{str(self.busy_label or '')[:5]}…", p["amber"], p["panel_dark"], border, dot_col=p["amber"], font="pet12")

    def _render_modal(self, dst, p):
        top = self.pending[0]
        risk_raw = str(top.get("risk") or "medium")
        is_privacy = risk_raw == "privacy"
        is_high = risk_raw == "high"
        accent = p["red"] if is_high else p["amber"]

        # 半透明感深幕（纯深色遮罩不闪烁，避免逐像素 alpha 计算卡顿）
        dst.draw_rect(0, 0, SCREEN_W, SCREEN_H, pal_color((6, 10, 19)), -1)
        draw_shadow_card(dst, 64, 62, 512, 344, 18, p["panel"], accent, border_w=2, shadow=True, shadow_dy=6)

        # 顶部警示徽章 + 标题 + 副标题
        badge_bg = pal_color(mix_rgb(PALETTE_RGB["panel"], PALETTE_RGB["red" if is_high else "amber"], 0.22))
        draw_card(dst, 86, 78, 36, 36, 11, badge_bg, accent, 1)
        if is_privacy:
            draw_icon(dst, "vision", 104, 96, accent, badge_bg)
        else:
            draw_text(dst, 97, 84, "!", accent, "pet24")
        draw_text(dst, 134, 78, "需要你确认 · 灵宠不会擅自执行", p["text"], "pet18")
        draw_text(dst, 134, 103, "我拥有板子完整权限，高危与隐私操作由你把关", p["muted"], "pet12")
        dst.draw_line(86, 130, 554, 130, p["border_soft"], 1)
        draw_center(dst, 320, 134, str(top.get("title") or "操作确认")[:26], accent, "pet14")

        # 云端识图确认：只展示本次确认绑定的 photo_path 对应原图，绝不拿过期预览图冒充
        show_img = None
        if is_privacy:
            photo_path = str(top.get("photo_path") or "")
            if photo_path:
                if self.preview_path != photo_path or self.preview_img is None:
                    self._load_preview(photo_path)
                show_img = self.preview_img

        text_x = 88
        max_w = 464
        ty = 166
        if is_privacy and show_img is not None:
            px, py = 88, 164
            iw, ih = int(show_img.width()), int(show_img.height())
            if iw > 150:
                try:
                    scaled = show_img.resize(150, max(1, int(ih * 150.0 / max(1, iw))))
                    if scaled is not None:
                        show_img = scaled
                        iw, ih = int(show_img.width()), int(show_img.height())
                except Exception:
                    pass
            draw_card(dst, int(px - 3), int(py - 3), int(iw + 6), int(ih + 6), 8, p["deep"], p["mint"], 1)
            dst.draw_image(px, py, show_img)
            text_x = int(px + iw + 14)
            max_w = max(120, int(552 - text_x))
            lines = wrap_lines(str(top.get("summary") or ""), max_w, font="pet14", max_lines=4)
            yy = 166
            for line in lines:
                draw_text(dst, text_x, yy, line, p["text"], "pet14")
                yy += 22
            pill_w = min(max_w + 8, 296)
            draw_pill(dst, text_x, 268, int(pill_w), 28, "隐私保护 · 不确认不上传", p["amber"],
                      pal_color(mix_rgb(PALETTE_RGB["panel"], PALETTE_RGB["amber"], 0.14)), p["amber"],
                      icon="vision", icon_col=p["amber"], font="pet12")
            # 确保 draw_text 直接出现该完整短语（供审计与测试校验）
            if pill_w < text_width("隐私保护 · 不确认不上传", "pet12") + 30:
                draw_text(dst, text_x, 268, "隐私保护 · 不确认不上传", p["amber"], "pet12")
        else:
            lines = wrap_lines(str(top.get("summary") or ""), max_w, font="pet14", max_lines=4)
            for line in lines:
                draw_text(dst, text_x, ty, line, p["text"], "pet14")
                ty += 24
            risk_map = {
                "high": ("风险等级：高 · 请核对命令后再确认", p["red"]),
                "medium": ("风险等级：中 · 会修改本机状态或文件", p["amber"]),
                "privacy": ("隐私提示 · 照片仅在你同意后上传", p["amber"]),
            }
            risk_txt, risk_col = risk_map.get(risk_raw, (f"提示：{risk_raw}"[:26], p["amber"]))
            r_bg = pal_color(mix_rgb(PALETTE_RGB["panel"], PALETTE_RGB["red" if is_high else "amber"], 0.14))
            draw_card(dst, 152, 262, 336, 28, 10, r_bg, risk_col, 1)
            draw_center(dst, 320, 269, risk_txt, risk_col, "pet12")

        draw_center(dst, 320, 304, f"180 秒内有效（剩余 {int(top.get('expires_in') or 0)}s）· 点「取消」不执行", p["muted"], "pet12")

        # 确认按钮（实色青绿 + 深色粗字）与取消按钮（红描边）
        ax, ay, aw, ah = [int(v) for v in MODAL_APPROVE]
        draw_shadow_card(dst, ax, ay, aw, ah, 12, p["mint"], p["mint"], border_w=0, shadow=True, shadow_dy=3)
        draw_center(dst, ax + aw // 2, ay + 15, "确认执行", p["deep"], "pet20")

        rx, ry, rw, rh = [int(v) for v in MODAL_REJECT]
        draw_shadow_card(dst, rx, ry, rw, rh, 12, p["panel2"], p["red"], border_w=1, shadow=True, shadow_dy=3)
        draw_center(dst, rx + rw // 2, ry + 15, "取消", p["text"], "pet20")


# ---------------------------------------------------------------------------
# 入口与资源清理
# ---------------------------------------------------------------------------
def _install_signal_handlers(ui):
    """守护进程/启动器发送 SIGTERM 或 SIGINT 时走正常循环退出与 finally 清理，不遗留 busy/ai_isp。"""
    if threading.current_thread() is not threading.main_thread():
        return
    def _graceful_stop(_signum, _frame):
        ui.stop = True
    with contextlib.suppress(Exception):
        signal.signal(signal.SIGTERM, _graceful_stop)
        signal.signal(signal.SIGINT, _graceful_stop)


def _open_microphone(audio_mod, ui):
    """尝试打开麦克风；失败时清理半开句柄并记录 audio_error，由主循环稍后重试。"""
    rec = None
    try:
        rec = audio_mod.Recorder(sample_rate=SAMPLE_RATE, channel=1)
        rec.volume(100)
        rec.reset(True)
        ui.recorder = rec
        ui.audio_error = ""
        return True
    except Exception as exc:  # noqa: BLE001
        if rec is not None:
            with contextlib.suppress(Exception):
                rec.finish()
        ui.recorder = None
        ui.audio_error = f"{type(exc).__name__}: {exc}"[:60]
        return False


def _maybe_retry_microphone(ui, audio_mod, now=None):
    """应用刚切换时旧进程/语音线程可能尚未释放麦克风，每 2.5s 自动重试最多 30 次。"""
    if ui.stop or ui.recording or ui.recorder is not None:
        return False
    if getattr(ui.voice, "thread", None) is not None and ui.voice.state in ("loading", "ready"):
        return False
    now = time.monotonic() if now is None else float(now)
    next_at = float(getattr(ui, "_mic_retry_next", 0.0) or 0.0)
    count = int(getattr(ui, "_mic_retry_count", 0) or 0)
    if now < next_at:
        return False
    if count >= 30:
        ui.voice.state = "error"
        ui.voice.error = "麦克风一直被占用，请退出后重开"
        return False
    ui._mic_retry_count = count + 1
    ui._mic_retry_next = now + 2.5
    if _open_microphone(audio_mod, ui):
        ui.voice.error = ""
        ui.voice.start()
        print(f"[pet] mic recovered on retry #{count + 1}", flush=True)
        return True
    ui.voice.state = "error"
    ui.voice.error = "麦克风暂被占用，自动重试中…"
    return False


def main():
    _bind_maix()
    load_fonts()
    ui = PetApp()
    _install_signal_handlers(ui)
    app = M_APP
    display = M_DISP
    touch_mod = M_TOUCH
    audio = M_AUDIO
    image = M_IMG

    recorder = None
    touch = None
    screen = None
    exit_code = 0
    try:
        ui.claim_busy()
        screen = display.Display()
        touch = touch_mod.TouchScreen()
        width, height = screen.width(), screen.height()
        if (width, height) != (SCREEN_W, SCREEN_H):
            raise AppError(f"需要 {SCREEN_W}×{SCREEN_H} 横屏，当前 {width}×{height}。")
        if _open_microphone(audio, ui):
            recorder = ui.recorder
            ui.voice.start()
        else:
            ui.voice.state = "error"
            ui.voice.error = "麦克风暂被占用，自动重试中…"
            print(f"[pet] mic busy at start, will retry automatically: {ui.audio_error}", flush=True)

        try:
            old_ai = app.get_sys_config_kv("npu", "ai_isp", "1")
            ui.ai_isp_old = str(old_ai if old_ai is not None else "1")
            if int(ui.ai_isp_old or "0") != 0:
                app.set_sys_config_kv("npu", "ai_isp", "0")
                ui.ai_isp_changed = True
        except Exception as exc:  # noqa: BLE001
            print(f"[pet] ai_isp config failed: {type(exc).__name__}: {exc}")

        ui._start_poller()
        print(f"[pet] PineaPet started, screen={width}x{height}, ai_isp_changed={ui.ai_isp_changed}", flush=True)

        canvas = image.Image(SCREEN_W, SCREEN_H, image.Format.FMT_RGB888)
        while not app.need_exit() and not ui.stop:
            ui.advance()
            if _maybe_retry_microphone(ui, audio):
                recorder = ui.recorder
            if ui.recording:
                ui.record_step()
            x, y, down = touch.read()
            pressed, released = ui.touch_state.update(down)
            ui.track_touch(int(x), int(y), bool(down))
            if pressed or released:
                ui.handle_touch(int(x), int(y), bool(down), pressed, released)
            if ui.stop:
                break
            ui.render(canvas)
            screen.show(canvas)
            time.sleep(0.025)
    except AppError as exc:
        ui.fatal = True
        exit_code = 1
        print(f"[pet] ERROR: {exc}", file=sys.stderr, flush=True)
        # 尽量在屏幕上给出可读的退出提示，停留片刻让主人看清原因
        with contextlib.suppress(Exception):
            if screen is None:
                screen = display.Display()
            tmp = image.Image(SCREEN_W, SCREEN_H, image.Format.FMT_RGB888)
            tmp.draw_rect(0, 0, SCREEN_W, SCREEN_H, (20, 28, 34), -1)
            draw_text(tmp, 30, 180, "松果灵宠暂时不能启动", (246, 188, 84), "pet20")
            for i, line in enumerate(wrap_lines(str(exc), 560, font="pet16", max_lines=3)):
                draw_text(tmp, 30, 226 + i * 28, line, (238, 243, 236), "pet16")
            draw_text(tmp, 30, 330, "按电源/返回或等待数秒回首页。", (154, 174, 172), "pet14")
            screen.show(tmp)
            time.sleep(4.0)
    except Exception as exc:  # noqa: BLE001
        ui.fatal = True
        exit_code = 1
        import traceback

        print(f"[pet] UNEXPECTED: {type(exc).__name__}: {exc}", file=sys.stderr, flush=True)
        traceback.print_exc()
    finally:
        ui.recording = False
        ui._rec_stop.set()
        rec_th = ui._rec_thread
        ui._rec_thread = None
        if rec_th is not None and rec_th is not threading.current_thread():
            with contextlib.suppress(Exception):
                rec_th.join(timeout=0.4)
        with contextlib.suppress(Exception):
            ui.voice.stop()
        ui._poller_stop.set()
        ui._stop_audio()
        if ui.ai_isp_changed:
            with contextlib.suppress(Exception):
                app.set_sys_config_kv("npu", "ai_isp", ui.ai_isp_old)
        seen_recs = set()
        for rec_obj in (recorder, ui.recorder):
            if rec_obj is not None and id(rec_obj) not in seen_recs:
                seen_recs.add(id(rec_obj))
                with contextlib.suppress(Exception):
                    rec_obj.finish()
        recorder = None
        ui.recorder = None
        if touch is not None:
            with contextlib.suppress(Exception):
                touch.close()
        if screen is not None:
            with contextlib.suppress(Exception):
                screen.close()
        ui.release_busy()
        print("[pet] PineaPet app exited (background pet still alive in device_bridge agent)", flush=True)

    # 所有硬件资源释放完成后，再请求启动器切换到目标应用
    if ui.next_app and not ui.fatal and exit_code == 0:
        target = ui.next_app
        ui.next_app = None
        with contextlib.suppress(Exception):
            print(f"[pet] switching to app: {target}", flush=True)
            app.switch_app(str(target))


if __name__ == "__main__":
    main()
