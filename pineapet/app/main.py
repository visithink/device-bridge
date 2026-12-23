#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""松果灵宠（PineaPet）—— 住在松果派 PineaCAM2 / MaixCAM2 里的桌面宠物 Agent。

运行模型：
- 本文件是前台界面（首页应用 pineapet）：负责动画、触摸、按住说话（SenseVoice 离线识别）、
  本地照片预览、显式点击的云端识图确认与语音朗读（aplay 播放 VoxCPM2 PCM）。
- 宠物的大脑、成长数值、root 工具与跨板社交运行在常驻后台 device_bridge Agent（127.0.0.1:17800）。
  因此主人点「退出」回到桌面后，宠物仍会成长、收好友消息；再打开就继续互动。
- 安全边界：本界面只连 127.0.0.1；摄像头独占标记 busy 只清理自己 PID；AI ISP 在退出时还原；
  切换应用先走完整 finally 释放资源，再由启动器 switch_app 启动目标应用。
"""
from __future__ import annotations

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

# 2.0 小屏布局：底部 5 Tab 单层导航 + 触控目标 ≥46px；所有热区集中定义，单测按视图校验无重叠
RECTS = {
    # 顶栏（全局）
    "bridge": (432, 8, 92, 38),
    "exit": (530, 8, 94, 38),
    # 陪伴（Home）
    "stage": (14, 52, 612, 222),
    "inbox_btn": (24, 62, 116, 28),
    "close_preview": (500, 60, 40, 34),
    "stats_card": (14, 278, 612, 32),
    "feed": (14, 314, 148, 50),
    "play": (168, 314, 148, 50),
    "train": (322, 314, 148, 50),
    "sleep": (476, 314, 148, 50),
    "mic": (14, 370, 286, 54),
    "photo": (306, 370, 100, 54),
    "vision": (412, 370, 100, 54),
    "social": (518, 370, 108, 54),
    # 对话（Chat）
    "chat_panel": (14, 52, 552, 264),
    "chat_page_up": (576, 56, 46, 46),
    "chat_page_down": (576, 112, 46, 46),
    "chat_speak": (576, 168, 46, 46),
    "chat_clear": (576, 224, 46, 46),
    "chip_status": (14, 326, 146, 42),
    "chip_photo": (166, 326, 146, 42),
    "chip_social": (318, 326, 146, 42),
    "chip_vision": (470, 326, 156, 42),
    "chat_mic": (14, 374, 420, 50),
    "chat_speak_bottom": (442, 374, 86, 50),
    "chat_latest": (536, 374, 88, 50),
    # 画面（Live）
    "viewfinder": (80, 52, 480, 320),
    "live_snap": (80, 376, 140, 50),
    "live_ask": (236, 376, 180, 50),
    "live_close": (432, 376, 128, 50),
    # 工具（Tools）
    "tools_page_up": (576, 82, 46, 46),
    "tools_page_down": (576, 138, 46, 46),
    # 定时（Schedule）
    "sched_page_up": (576, 82, 46, 46),
    "sched_page_down": (576, 138, 46, 46),
    "sched_chip1": (14, 322, 196, 50),
    "sched_chip2": (214, 322, 196, 50),
    "sched_chip3": (414, 322, 212, 50),
}

TABS = (("home", "陪伴"), ("chat", "对话"), ("live", "画面"), ("tools", "工具"), ("sched", "定时"))
TAB_RECTS = {
    "home": (8, 430, 120, 46),
    "chat": (132, 430, 120, 46),
    "live": (256, 430, 128, 46),
    "tools": (388, 430, 120, 46),
    "sched": (512, 430, 120, 46),
}

# 每个视图下真正可点的热区（容器底板 stage/chat_panel/viewfinder 不参与互斥校验）
VIEW_RECTS = {
    "home": ("bridge", "exit", "inbox_btn", "close_preview", "stats_card", "feed", "play", "train", "sleep", "mic", "photo", "vision", "social"),
    "chat": ("bridge", "exit", "chat_page_up", "chat_page_down", "chat_speak", "chat_clear", "chip_status", "chip_photo", "chip_social", "chip_vision", "chat_mic", "chat_speak_bottom", "chat_latest"),
    "live": ("bridge", "exit", "live_snap", "live_ask", "live_close"),
    "tools": ("bridge", "exit", "tools_page_up", "tools_page_down"),
    "sched": ("bridge", "exit", "sched_page_up", "sched_page_down", "sched_chip1", "sched_chip2", "sched_chip3"),
}

TOOLS_PAGE_SIZE = 2
SCHED_PAGE_SIZE = 3
MAX_SCHEDULES = 20
MAX_CUSTOM_TOOLS = 16
CAPTURE_DIR = "/root/devicebridge/pet/captures"
TOOL_FALLBACK_CHIPS = ("终端命令", "文件读写", "进程管理", "系统信息", "本机拍照", "云端识图", "语音朗读", "补光灯")

PET_HIT_RECT = (142, 58, 356, 204)
MODAL_APPROVE = (102, 332, 200, 52)
MODAL_REJECT = (338, 332, 200, 52)


def describe_schedule_local(s: dict, now: float | None = None) -> str:
    """与后台 describe_schedule 对齐的卡片副标题（紧凑版，适合 14px 单行）。"""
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

    # 1. 退出与跳转设备桥（明确短语才跳转，避免“设备桥状态”误跳）
    if compact in ("退出", "退出宠物", "关闭宠物", "关闭", "返回首页", "返回桌面") or compact.startswith("退出宠物"):
        return {"kind": "exit"}
    if compact in ("设备桥", "打开设备桥", "回到设备桥", "切换设备桥", "去设备桥", "切到设备桥", "返回设备桥"):
        return {"kind": "switch_bridge", "target": "device_bridge"}

    # 2. 跨板社交
    if re.search(r"(云端识图|发给云端|云端看看|拍照识别|拍给云端|云端识别|上传.*识别|发照片给.*看)", compact):
        return {"kind": "vision_start"}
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

    # 4. 拍照 / 朗读 / 改名
    if re.search(r"(拍照|拍一张|拍张照|拍张照片|咔嚓|看看周围|看看镜头)", compact):
        return {"kind": "photo"}
    if compact in ("朗读", "念出来", "读一遍", "朗读一下", "说给我听", "读一下刚才的"):
        return {"kind": "speak"}
    if re.search(r"(换个名字|换名字|改个名字|改名字)", compact):
        return {"kind": "cycle_name"}

    # 5. 交给宠物 Agent 大脑（自然语言任务：shell/文件/系统/灯/对端工具等）
    return {"kind": "chat", "text": t}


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


def draw_button(dst, rect, label, p, border=None, fill=None, font="pet16", sub=None, label_color=None, icon=None, icon_col=None):
    x, y, w, h = [int(v) for v in rect]
    border = border or p["border_soft"]
    fill = fill or p["panel2"]
    draw_card(dst, x, y, w, h, min(10, h // 3), fill, border, 1)
    if icon is not None:
        # 左侧圆角图标章
        chip_s = min(26, h - 10)
        cx0 = x + 8
        cy0 = y + (h - chip_s) // 2
        ic = icon_col or border
        chip_bg = pal_color(mix_rgb(PALETTE_RGB["panel2"], _icon_accent_rgb(icon, ic, p), 0.20))
        round_rect(dst, cx0, cy0, chip_s, chip_s, 7, chip_bg)
        draw_icon(dst, icon, cx0 + chip_s // 2, cy0 + chip_s // 2, ic)
        label_cx = int(x + 36 + (w - 36) // 2)
        if sub:
            draw_center(dst, label_cx, y + 5, label, label_color or p["text"], font)
            draw_center(dst, label_cx, y + 24, sub, p["muted"], "pet12")
        else:
            fsize = next((sz for n, sz in FONT_SIZES if n == font), 14)
            draw_center(dst, label_cx, y + (h - fsize) // 2 - 2, label, label_color or p["text"], font)
    elif sub:
        draw_center(dst, x + w // 2, y + 5, label, label_color or p["text"], font)
        draw_center(dst, x + w // 2, y + 25, sub, p["muted"], "pet12")
    else:
        fsize = next((sz for n, sz in FONT_SIZES if n == font), 14)
        draw_center(dst, x + w // 2, y + (h - fsize) // 2 - 2, label, label_color or p["text"], font)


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
        dst.draw_rect(int(cx - 1), int(cy - 6), 3, 14, dark, -1)
        dst.draw_circle(int(cx - 3), int(cy - 8), 3, col, 2)
        dst.draw_circle(int(cx + 3), int(cy - 8), 3, col, 2)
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
    else:
        dst.draw_circle(int(cx), int(cy), 5, col, -1)


# ---------------------------------------------------------------------------
# 美术素材懒加载缓存（预合成的抗锯齿精灵场景图、全局底图、徽章，全部不透明 RGB）
# ---------------------------------------------------------------------------
ASSET_DIR = Path(__file__).resolve().parent / "assets"
SCENE_VIEW_X, SCENE_VIEW_Y = 142, 58
SCENE_VIEW_W, SCENE_VIEW_H = 356, 204

_SCENE_FACES = frozenset(("happy", "calm", "excited", "hungry", "tired", "sleepy", "miss", "blink", "listening"))
_SCENE_ALIASES = {
    "curious": "calm", "love": "excited", "sad": "miss", "angry": "hungry",
    "smile": "happy", "joy": "excited", "normal": "calm",
}
_ASSET_SINGLE = {}
_ASSET_SCENE = {}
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


def _asset_scene(form, face, pose):
    form = max(1, min(4, int(form or 1)))
    face = str(face or "happy")
    if face not in _SCENE_FACES:
        face = _SCENE_ALIASES.get(face, "happy")
    pose = 1 if pose else 0
    key = (form, face, pose)
    if key in _ASSET_SCENE:
        return _ASSET_SCENE[key]
    if M_IMG is None:
        return None
    try:
        path = ASSET_DIR / f"s_{form}_{face}_{pose}.jpg"
        if not path.is_file():
            return None
        img = M_IMG.load(str(path))
        if img is not None:
            # 限制同时驻留内存的场景图数量（每张 RGB888 约 218KB，24 张上限约 5.2MB）
            if len(_ASSET_SCENE) >= 24:
                _ASSET_SCENE.clear()
            _ASSET_SCENE[key] = img
            return img
    except Exception:
        pass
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
        self.connected = False
        self.status_error = ""
        self.pending = []
        self.seen_event_ids = set()
        self.seen_msg_ids = set()
        self.last_seq = 0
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

        self.particles = []
        self.cheer_until = 0.0
        self.chewing_until = 0.0
        self.flash_until = 0.0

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
        self.sched_page = 0
        self.builtin_tools = []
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

        self._lock = threading.Lock()
        self._inbox = queue.Queue(maxsize=80)
        self._poller_stop = threading.Event()
        self._poller_thread = None
        self._audio_proc = None
        self._audio_deadline = 0.0
        self.touch_state = TouchState()
        self._pcm_lock = threading.Lock()
        self._rec_stop = threading.Event()
        self._rec_thread = None
        self._asr_thread = None

    # ------------------------------------------------------------ busy & ai
    def claim_busy(self):
        try:
            BUSY_PATH.parent.mkdir(parents=True, exist_ok=True)
            with BUSY_PATH.open("x", encoding="utf-8") as fh:
                fh.write(str(os.getpid()))
            self.busy_claimed = True
        except FileExistsError:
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
                    if self.last_seq == 0 and st and st.get("ok"):
                        ev = self.client.pet_get(f"/pet/events?after=999999999&pid={os.getpid()}", timeout=2.0)
                        if isinstance(ev, dict) and "last_seq" in ev:
                            self.last_seq = int(ev["last_seq"] or 0)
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
        elif et == "bubble":
            if time.monotonic() > self.bubble_until:
                self.bubble = str(evt.get("text") or "")[:48]
                self.bubble_until = time.monotonic() + 4.0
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
            if target and target != "pineapet":
                self.request_switch(target)
        elif et == "back_to_home":
            self.stop = True

    def _handle_result(self, label, result, err):
        if label in ("刷新工具", "刷新定时"):
            if err is None and isinstance(result, dict):
                self._apply_refresh(result)
            return
        if err is not None:
            msg = str(getattr(err, "args", [err])[0] if getattr(err, "args", None) else err)
            self.set_dialog("没办成", msg[:140] if msg else f"执行失败：{type(err).__name__}")
            return
        if not isinstance(result, dict):
            return
        self._apply_refresh(result)

        if label == "语音朗读":
            audio = result.get("audio") or {}
            pcm = audio.get("pcm_path")
            if pcm:
                self._play_pcm_async(str(pcm), int(audio.get("rate") or 48000), int(audio.get("channels") or 1))
            return

        if result.get("pending"):
            self.pending = result["pending"]
        reply = result.get("reply") or result.get("text")
        if label in ("喂食", "玩耍", "训练", "抚摸", "睡觉", "起床") and "care" in result:
            care = result["care"] or {}
            self._apply_effect(care.get("effect"), reply or care.get("text") or "好耶～")
            if care.get("leveled_up"):
                self._spawn_anim("star", 12)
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

    def switch_view(self, view):
        view = str(view or "home")
        if view not in TAB_RECTS:
            view = "home"
        if view == self.view:
            if view == "chat":
                self.chat_scroll = 0
            return
        if self.recording:
            self.finish_recording()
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
        if self.busy_op is not None or self.recording:
            return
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
            self.set_dialog("前往设备桥", "正在收拾好小背包，马上切换到「设备桥」应用～")
            self.request_switch(intent.get("target") or "device_bridge")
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

        if kind == "delegate":
            def _job():
                return self.client.pet_action({"op": "delegate_peer", "task": intent.get("task") or "", "peer": self.target_peer, "ui_pid": os.getpid()}, timeout=52.0)
            self._worker_call("给对端委派任务", _job)
            return

        # 默认 chat -> 宠物大脑（root 工具 + Function Calling / 本地反射）
        text = str(intent.get("text") or "").strip()
        if not text:
            return

        def _chat():
            return self.client.pet_action({"op": "chat", "text": text, "ui_pid": os.getpid()}, timeout=58.0)
        if self.busy_op is not None:
            self._worker_call("思考与执行", _chat)  # 走统一的「请稍等」提示，不重复入队
            return
        self.set_dialog("收到你的话", f"“{text}”\n让我想一想怎么帮你…")
        self.bubble = "思考中…"
        self.bubble_until = time.monotonic() + 30.0
        if self._worker_call("思考与执行", _chat):
            self._push_chat("user", text)

    def speak_text(self, text):
        if not text.strip():
            return
        def _job():
            return self.client.pet_action({"op": "tts", "text": text[:180]}, timeout=50.0)
        self._worker_call("语音朗读", _job)

    def _tool_hit(self, x, y):
        tools = self.pet.get("custom_tools") or []
        start = self._page_start(len(tools), TOOLS_PAGE_SIZE, self.tools_page)
        for i in range(min(TOOLS_PAGE_SIZE, max(0, len(tools) - start))):
            cy = 80 + i * 72
            if hit_rect(x, y, (418, cy + 11, 82, 44)):
                return "run", tools[start + i]
            if hit_rect(x, y, (506, cy + 11, 48, 44)):
                return "del", tools[start + i]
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
        tools = list(self.pet.get("custom_tools") or [])
        pages = max(1, (len(tools) + TOOLS_PAGE_SIZE - 1) // TOOLS_PAGE_SIZE)
        if hit_rect(x, y, RECTS["tools_page_up"]):
            self.tools_page = max(0, min(self.tools_page, pages - 1) - 1)
            return
        if hit_rect(x, y, RECTS["tools_page_down"]):
            self.tools_page = min(pages - 1, min(self.tools_page, pages - 1) + 1)
            return
        hit = self._tool_hit(x, y)
        if not hit:
            return
        act, tool = hit
        name = str(tool.get("name") or "")
        tid = str(tool.get("id") or name)
        if act == "run":
            self._worker_call("运行工具", lambda: self.client.pet_action({"op": "tool_run", "name": tid, "ui_pid": os.getpid()}, timeout=30.0))
        elif act == "del":
            self._worker_call("删除工具", lambda: self.client.pet_action({"op": "tool_remove", "name": tid, "ui_pid": os.getpid()}, timeout=10.0))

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
            self._worker_call("添加定时", lambda: self.client.pet_action({"op": "schedule_add", "kind": "once", "after_min": 1, "title": "喝水", "ui_pid": os.getpid()}, timeout=12.0))
            return
        if hit_rect(x, y, RECTS["sched_chip2"]):
            self._worker_call("添加定时", lambda: self.client.pet_action({"op": "schedule_add", "kind": "interval", "every_min": 30, "title": "起来活动一下", "ui_pid": os.getpid()}, timeout=12.0))
            return
        if hit_rect(x, y, RECTS["sched_chip3"]):
            self._worker_call("添加定时", lambda: self.client.pet_action({"op": "schedule_add", "kind": "daily", "time": "08:00", "title": "早安", "ui_pid": os.getpid()}, timeout=12.0))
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

        if released and self.recording:
            self.finish_recording()
            return

        if not pressed:
            return

        # 全局顶栏：设备桥 / 退出
        if hit_rect(x, y, RECTS["exit"]):
            self.handle_touch_quit()
            return
        if hit_rect(x, y, RECTS["bridge"]):
            self.execute_intent({"kind": "switch_bridge", "target": "device_bridge"})
            return

        # 底部 5 Tab 单层导航
        for key, rect in TAB_RECTS.items():
            if hit_rect(x, y, rect):
                self.switch_view(key)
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

        # ---------- 陪伴（Home）视图 ----------
        if self.preview_img is not None and hit_rect(x, y, RECTS["close_preview"]):
            self.preview_img = None
            self.preview_until = 0.0
            return
        if hit_rect(x, y, RECTS["inbox_btn"]) and int(self.pet.get("unread") or 0) > 0:
            inbox = self.pet.get("inbox") or []
            latest = inbox[0] if inbox else {}
            kind_names = {"visit": "串门", "play": "玩耍", "gift": "送礼", "message": "传话", "praise": "夸夸"}
            txt = f"{latest.get('from_pet') or '好友'}给你寄来了「{kind_names.get(latest.get('kind'), '互动')}」：{latest.get('text') or '祝你今天开心！'}"
            self.set_dialog("好友消息", txt)
            self._worker_call("已读好友消息", lambda: self.client.pet_action({"op": "read_inbox"}, timeout=8.0))
            return

        btn_map = [
            ("feed", lambda: self.execute_intent({"kind": "care", "op": "feed"})),
            ("play", lambda: self.execute_intent({"kind": "care", "op": "play"})),
            ("train", lambda: self.execute_intent({"kind": "care", "op": "train"})),
            ("sleep", lambda: self.execute_intent({"kind": "care", "op": "wake" if self.pet.get("resting") else "sleep"})),
            ("photo", lambda: self.execute_intent({"kind": "photo"})),
            ("vision", lambda: self.execute_intent({"kind": "vision_start"})),
            ("social", lambda: self.execute_intent({"kind": "social", "social_kind": "visit"})),
        ]
        for key, fn in btn_map:
            if hit_rect(x, y, RECTS[key]):
                fn()
                return
        if self.preview_img is None and pet_hit_test(x, y):
            self._do_care("pat", "nut", "抚摸")
            self._spawn_anim("heart", 5)
            return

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
                    self.execute_intent(parse_pet_command(item[1]), from_voice=True)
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
        if self.preview_img is not None and now > self.preview_until:
            self.preview_img = None
        if self._audio_proc is not None and now > self._audio_deadline:
            self._stop_audio()
        if self.live_note and now > self.live_note_until:
            self.live_note = ""
        if self.view == "live" and self.live_cam is not None:
            self._poll_live_frame()

        if self.busy_op is not None and now - self.busy_since > 62.0:
            # 超时保护：worker 仍在后台时允许界面恢复可操作（结果回来时忽略旧 busy）
            self.busy_op = None
            self.busy_label = ""
            self.set_dialog("等得有点久", "上一步响应超时了，你可以再试一次或先做别的互动。")

    # ------------------------------------------------------------- render
    # ------------------------------------------------------------ render
    def _scene_face(self, t):
        if self.recording:
            return "listening"
        cheering = (self.cheer_until - t) > 0
        chewing = (self.chewing_until - t) > 0
        if chewing:
            return "hungry"
        face = str(self.pet.get("mood_face") or "happy")
        face = _SCENE_ALIASES.get(face, face)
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
        """陪伴页静态底板：背景 + 顶栏 + 舞台卡片/静态信息/状态条/按钮 + 底部 Tab；动态层（精灵、气泡）另画。"""
        self._paint_background(g, p)
        self._render_header(g, p)
        self._render_home_body(g, p, t)
        self._render_tabbar(g, p)

    def _paint_screen(self, dst, p, t):
        """直绘整屏（任意视图）；默认视图为 home。"""
        self._paint_background(dst, p)
        self._render_header(dst, p)
        view = self.view if self.view in TAB_RECTS else "home"
        if view == "chat":
            self._render_chat_view(dst, p, t)
            self._render_tabbar(dst, p)
        elif view == "live":
            self._render_live_view(dst, p, t)
            self._render_tabbar(dst, p)
        elif view == "tools":
            self._render_tools_view(dst, p, t)
            self._render_tabbar(dst, p)
        elif view == "sched":
            self._render_sched_view(dst, p, t)
            self._render_tabbar(dst, p)
        else:
            self._render_home_body(dst, p, t)
            if self.preview_img is None:
                self._render_stage_live(dst, p, t)
                self._render_stage_badges(dst, p, time.monotonic())
            self._render_tabbar(dst, p)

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
                    if self.pending:
                        self._render_modal(dst, p)
                    return
                except Exception:
                    self._base_cache_img = False

        self._paint_screen(dst, p, t)
        if self.pending:
            self._render_modal(dst, p)

    def _render_header(self, dst, p):
        x, y, w, h = 8, 6, 624, 42
        draw_shadow_card(dst, x, y, w, h, 12, p["panel"], p["border_soft"], shadow=True, shadow_dy=2)
        badge = _asset_single("badge.png")
        drew_badge = False
        if badge is not None:
            try:
                dst.draw_image(12, 9, badge)
                drew_badge = True
            except Exception:
                drew_badge = False
        if not drew_badge:
            dst.draw_circle(30, 27, 14, p["gold"], -1)
            draw_center(dst, 30, 19, "果", p["orange_dark"], "pet14")

        name = str(self.pet.get("name") or "果仔")[:3]
        lv = int(self.pet.get("level") or 1)
        stage_name = str(self.pet.get("stage_name") or "松果崽")[:4]
        draw_text(dst, 52, 16, name, p["text"], "pet18")
        cx = 52 + min(54, int(text_width(name, "pet18"))) + 6
        # Lv 胶囊（琥珀实色 + 深色字）
        draw_card(dst, cx, 14, 44, 26, 9, p["amber"], p["amber"], 0)
        draw_center(dst, cx + 22, 20, f"Lv.{lv}"[:5], p["deep"], "pet14")
        cx += 50
        draw_text(dst, cx, 17, stage_name, p["amber"], "pet14")
        cx += min(56, int(text_width(stage_name, "pet14"))) + 8
        cx = max(cx, 196)

        # 松果币
        nuts = int(self.pet.get("nuts") or 0)
        draw_pill(dst, cx, 13, 76, 26, str(nuts)[:6], p["cream"], p["panel_dark"], p["border_soft"], icon="feed", icon_col=p["amber"], font="pet12")
        cx += 82

        # 跨板链路状态
        link_ok = bool(self.bridge.get("link_online"))
        if not self.connected:
            dot_c, link_s = p["amber"], "连接中"
        elif link_ok:
            dot_c, link_s = p["green"], "在线"
        else:
            dot_c, link_s = p["dim"], "单机"
        draw_pill(dst, cx, 13, 68, 26, link_s, p["muted"], p["panel_dark"], p["border_soft"], dot_col=dot_c, font="pet12")
        cx += 74

        # EXP 迷你胶囊（剩余宽度够才画，不挤占右侧按钮）
        ratio = max(0.0, min(1.0, float(self.pet.get("xp_ratio") or 0)))
        if cx + 58 <= 430:
            draw_pill(dst, cx, 13, 58, 26, f"EXP {int(round(ratio * 100))}%", p["mint"], p["panel_dark"], p["border_soft"], font="pet12")

        # 右侧：设备桥 & 退出（92×38 / 94×38）
        bx, by, bw, bh = RECTS["bridge"]
        draw_card(dst, bx, by, bw, bh, 10, p["panel2"], pal_color(mix_rgb(PALETTE_RGB["border"], PALETTE_RGB["mint"], 0.55)))
        draw_icon(dst, "bridge", bx + 18, by + bh // 2, p["mint"], p["panel2"])
        draw_text(dst, bx + 33, by + 11, "设备桥", p["text"], "pet16")

        ex, ey, ew, eh = RECTS["exit"]
        draw_card(dst, ex, ey, ew, eh, 10, p["panel2"], pal_color(mix_rgb(PALETTE_RGB["border"], PALETTE_RGB["red"], 0.42)))
        draw_icon(dst, "exit", ex + 18, ey + eh // 2, p["red"], p["panel2"])
        draw_text(dst, ex + 34, ey + 11, "退出", p["text"], "pet16")

    def _render_home_body(self, dst, p, t):
        """陪伴页主体：舞台底板 → 预览或静态信息 → 状态条 → 四个照顾键 + 说话/功能键。"""
        self._render_home_stage_base(dst, p)
        if self.preview_img is not None:
            self._render_preview(dst, p)
        else:
            self._render_stage_static_info(dst, p)
        self._render_stats(dst, p)
        self._render_home_controls(dst, p, t)

    def _render_home_stage_base(self, dst, p):
        sx, sy, sw, sh = RECTS["stage"]
        draw_shadow_card(dst, sx, sy, sw, sh, 14, p["panel"], p["border"], shadow=True, shadow_dy=3)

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
        draw_pill(dst, 24, 62, 138, 28, "本机照片 · 未上传", p["mint"], p["panel_dark"], p["mint"], dot_col=p["green"], font="pet12")
        cx, cy, cw, ch = [int(v) for v in RECTS["close_preview"]]
        draw_card(dst, cx, cy, cw, ch, 9, p["panel_dark"], p["red"], 1)
        draw_center(dst, cx + cw // 2, cy + 6, "×", p["text"], "pet18")
        draw_center(dst, sx + sw // 2, sy + sh - 24, "点 × 关闭预览 · 云端识图须确认后才上传 · 照片仅保存在本机", p["muted"], "pet12")

    def _render_stage_static_info(self, dst, p):
        # 左侧：心情 / 形态 / 身份
        mood_label = str(self.pet.get("mood_label") or "悠闲自在")[:4]
        draw_text(dst, 24, 100, f"心情：{mood_label}", p["amber"], "pet12")
        draw_text(dst, 24, 122, "形态", p["muted"], "pet12")
        form = max(1, min(4, int(self.pet.get("form") or 1)))
        form_cols = [p["amber"], p["mint"], p["purple"], p["gold"]]
        for i in range(4):
            cx = 62 + i * 16
            if i + 1 <= form:
                dst.draw_circle(int(cx), 129, 4, form_cols[i], -1)
            else:
                dst.draw_circle(int(cx), 129, 4, p["border"], 1)
        draw_pill(dst, 24, 196, 104, 26, "全权限 Agent", p["mint"], p["panel_dark"], p["border_soft"], font="pet12")
        draw_text(dst, 24, 232, "点我贴贴", p["dim"], "pet12")

        # 右侧：擅长本领 + 进化预告
        top_skill = str(self.pet.get("top_skill") or "命令 Lv.1")
        draw_text(dst, 508, 68, "擅长", p["dim"], "pet12")
        draw_text(dst, 508, 88, top_skill[:10], p["mint"], "pet14")
        draw_text(dst, 508, 118, "距进化", p["dim"], "pet12")
        next_st = self.pet.get("next_stage") or {}
        if next_st:
            nxt_lv = int(next_st.get("level") or 5)
            gap = max(0, nxt_lv - int(self.pet.get("level") or 1))
            draw_text(dst, 508, 138, f"Lv.{nxt_lv}", p["amber"], "pet14")
            draw_text(dst, 508, 160, str(next_st.get("name") or "")[:5], p["muted"], "pet12")
            draw_text(dst, 508, 180, f"还差 {gap} 级", p["dim"], "pet12")
        else:
            draw_text(dst, 508, 138, "已满级", p["amber"], "pet14")
            draw_text(dst, 508, 160, "万象松灵", p["muted"], "pet12")

    def _render_stage_live(self, dst, p, t):
        """舞台动态层：精灵插画 + 粒子（不依赖任何可交互按钮）。"""
        now = time.monotonic()
        form = max(1, min(4, int(self.pet.get("form") or 1)))
        face = self._scene_face(t)
        pose = int(t * 1.7) % 2
        sprite = _asset_scene(form, face, pose)
        drawn = False
        if sprite is not None:
            try:
                dst.draw_image(SCENE_VIEW_X, SCENE_VIEW_Y, sprite)
                drawn = True
            except Exception:
                drawn = False
        if not drawn:
            dst.draw_rect(SCENE_VIEW_X, SCENE_VIEW_Y, SCENE_VIEW_W, SCENE_VIEW_H, p["panel_dark"], -1)
            draw_pet_character(
                dst, p, 320, 160, form=form, face=face, t=t, scale=1.0,
                blink=(face == "blink"), cheering=max(0.0, self.cheer_until - t),
            )
        dst.draw_rect(SCENE_VIEW_X, SCENE_VIEW_Y, SCENE_VIEW_W, SCENE_VIEW_H, p["border_soft"], 1)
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

        if self.bubble and now < self.bubble_until:
            bx, by, bw, bh = 146, 62, 252, 38
            draw_card(dst, bx, by, bw, bh, 11, p["cream"], p["amber"], 1)
            draw_card(dst, bx + 10, by + bh - 2, 8, 6, 2, p["cream"], p["cream"], 0)
            lines = wrap_lines(self.bubble, bw - 16, font="pet12", max_lines=2)
            draw_text(dst, bx + 8, by + 3, lines[0], p["dark_eye"], "pet12")
            if len(lines) > 1:
                draw_text(dst, bx + 8, by + 20, lines[1], p["dark_eye"], "pet12")

    def _render_stats(self, dst, p):
        sx, sy, sw, sh = [int(v) for v in RECTS["stats_card"]]
        draw_shadow_card(dst, sx, sy, sw, sh, 9, p["panel"], p["border_soft"], shadow=True, shadow_dy=2)
        items = [
            ("饱食", int(self.pet.get("satiety") or 0), p["mint"]),
            ("心情", int(self.pet.get("mood") or 0), p["amber"]),
            ("精力", int(self.pet.get("energy") or 0), p["sky"]),
            ("亲密", int(self.pet.get("affection") or 0), p["pink"]),
        ]
        for i, (label, val, col) in enumerate(items):
            ix = sx + 8 + i * 118
            v = max(0, min(100, val))
            draw_text(dst, ix, sy + 8, label, p["muted"], "pet12")
            draw_bar(dst, ix + 28, sy + 12, 58, 8, v / 100.0, col, p["panel_dark"])
            draw_text(dst, ix + 90, sy + 8, str(v), p["text"], "pet12")
        # 经验条
        xp = int(self.pet.get("xp") or 0)
        need = max(1, int(self.pet.get("xp_need") or 60))
        ratio = float(self.pet.get("xp_ratio") or 0)
        ex = sx + 474
        draw_text(dst, ex, sy + 8, "EXP", p["mint"], "pet12")
        draw_bar(dst, ex + 28, sy + 12, 72, 8, ratio, p["mint"], p["panel_dark"])
        draw_text(dst, ex + 104, sy + 8, f"{xp}/{need}"[:5], p["muted"], "pet12")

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
        sleep_label = "叫醒" if self.pet.get("resting") else "睡觉"
        care = [
            ("feed", "喂食", "feed", PALETTE_RGB["amber"], p["amber"]),
            ("play", "玩耍", "play", PALETTE_RGB["green"], p["green"]),
            ("train", "训练", "train", PALETTE_RGB["purple"], p["purple"]),
            ("sleep", sleep_label, "sleep", PALETTE_RGB["sky"], p["sky"]),
        ]
        for key, label, icon_kind, accent_rgb, accent_col in care:
            if key == "sleep" and self.pet.get("resting"):
                icon_kind, accent_rgb, accent_col = "sun", PALETTE_RGB["amber"], p["amber"]
            b_col = pal_color(mix_rgb(PALETTE_RGB["border"], accent_rgb, 0.46))
            draw_button(dst, RECTS[key], label, p, border=b_col, fill=p["panel2"], font="pet18", icon=icon_kind, icon_col=accent_col)

        self._render_mic_card(dst, p, t, RECTS["mic"])

        draw_button(dst, RECTS["photo"], "拍照", p, border=pal_color(mix_rgb(PALETTE_RGB["border"], (125, 211, 252), 0.46)), fill=p["panel2"], font="pet16", icon="photo", icon_col=p["sky"])
        draw_button(dst, RECTS["vision"], "识图", p, border=pal_color(mix_rgb(PALETTE_RGB["border"], PALETTE_RGB["mint"], 0.55)), fill=p["panel2"], font="pet16", icon="vision", icon_col=p["mint"])
        draw_button(dst, RECTS["social"], "串门", p, border=pal_color(mix_rgb(PALETTE_RGB["border"], (251, 146, 60), 0.5)), fill=p["panel2"], font="pet16", icon="social", icon_col=p["orange"])

    def _render_tabbar(self, dst, p):
        for key, label in TABS:
            x, y, w, h = [int(v) for v in TAB_RECTS[key]]
            on = (self.view == key)
            if on:
                draw_card(dst, x, y, w, h, 12, pal_color((16, 62, 54)), p["mint"], 2)
                round_rect(dst, x + w // 2 - 14, y + 5, 28, 4, 2, p["mint"])
                draw_center(dst, x + w // 2, y + 17, label, p["mint"], "pet16")
            else:
                draw_card(dst, x, y, w, h, 12, pal_color((14, 24, 40)), p["border"], 1)
                draw_center(dst, x + w // 2, y + 15, label, p["muted"], "pet16")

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
        draw_card(dst, 14, 80, 552, 128, 12, pal_color(mix_rgb(PALETTE_RGB["panel"], PALETTE_RGB["mint"], 0.08)), pal_color(mix_rgb(PALETTE_RGB["border"], PALETTE_RGB["mint"], 0.45)))
        draw_text(dst, 30, 94, "还没有自定义工具", p["mint"], "pet18")
        lines = [
            "把常用命令做成工具，以后在对话里说「运行工具 名字」就能用。",
            "语音/对话说：添加工具 查温度 = cat /sys/class/thermal/thermal_zone0/temp",
        ]
        yy = 126
        for ln in lines:
            for seg in wrap_lines(ln, 512, font="pet14", max_lines=2):
                draw_text(dst, 30, yy, seg, p["muted"], "pet14")
                yy += 20

    def _render_tools_view(self, dst, p, t):
        tools = self.pet.get("custom_tools") or []
        total = len(tools)
        pages = max(1, (total + TOOLS_PAGE_SIZE - 1) // TOOLS_PAGE_SIZE)
        self.tools_page = max(0, min(int(self.tools_page or 0), pages - 1))
        draw_text(dst, 18, 54, f"我的工具 ({total}/{MAX_CUSTOM_TOOLS})", p["text"], "pet16")

        start = self._page_start(total, TOOLS_PAGE_SIZE, self.tools_page)
        shown = tools[start:start + TOOLS_PAGE_SIZE]
        if total == 0:
            self._render_tools_empty(dst, p)
        for i, tool in enumerate(shown):
            cy = 80 + i * 72
            draw_shadow_card(dst, 14, cy, 552, 66, 12, p["panel"], p["border"], shadow=True, shadow_dy=2)
            name = str(tool.get("name") or "")[:8]
            draw_text(dst, 26, cy + 8, name, p["text"], "pet18")
            nw = min(144, int(text_width(name, "pet18")))
            draw_text(dst, 26 + nw + 10, cy + 13, f"运行 {int(tool.get('run_count') or 0)} 次", p["dim"], "pet12")
            desc = str(tool.get("description") or "").strip()
            cmd = str(tool.get("command") or "")
            sub = (desc + " · " + cmd) if desc else cmd
            sub = wrap_lines(sub, 376, font="pet12", max_lines=1)[0]
            draw_text(dst, 26, cy + 36, sub, p["muted"], "pet12")
            rx, ry, rw, rh = 418, cy + 11, 82, 44
            draw_card(dst, rx, ry, rw, rh, 10, pal_color(mix_rgb(PALETTE_RGB["panel2"], PALETTE_RGB["mint"], 0.32)), p["mint"], 2)
            draw_center(dst, rx + rw // 2, ry + 12, "运行", p["mint"], "pet16")
            dx, dy, dw, dh = 506, cy + 11, 48, 44
            draw_card(dst, dx, dy, dw, dh, 10, pal_color(mix_rgb(PALETTE_RGB["panel2"], PALETTE_RGB["red"], 0.28)), p["red"], 1)
            draw_center(dst, dx + dw // 2, dy + 12, "删", p["red"], "pet16")

        self._render_pager(dst, p, RECTS["tools_page_up"], RECTS["tools_page_down"], self.tools_page, pages)

        draw_text(dst, 18, 228, "＋ 对话添加：添加工具 查温度 = cat /sys/class/thermal/thermal_zone0/temp", p["dim"], "pet12")
        builtin = self.builtin_tools or []
        chips = [str(b.get("label") or b.get("name") or "")[:6] for b in builtin[:8]] if builtin else list(TOOL_FALLBACK_CHIPS)
        n_builtin = len(builtin) if builtin else 18
        draw_text(dst, 18, 262, f"内建能力 {n_builtin} 项（对话中直接说就能调用）", p["text"], "pet14")
        for i, label in enumerate(chips[:8]):
            cx = 14 + (i % 4) * 152
            cy = 288 + (i // 4) * 42
            draw_card(dst, cx, cy, 146, 34, 9, p["panel"], p["border"])
            draw_center(dst, cx + 73, cy + 8, label, p["muted"], "pet14")
        draw_card(dst, 14, 376, 612, 46, 10, pal_color((16, 46, 42)), pal_color((30, 100, 82)))
        draw_text(dst, 26, 382, "工具 = 常用 shell 命令的快捷方式：", p["mint"], "pet14")
        draw_text(dst, 26, 402, "也可在对话里说「把查温度做成一个工具」，宠物会用 pet_tool 自动登记。", p["muted"], "pet12")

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

        start = self._page_start(total, SCHED_PAGE_SIZE, self.sched_page)
        shown = scheds[start:start + SCHED_PAGE_SIZE]
        if total == 0:
            self._render_sched_empty(dst, p)
        now = time.time()
        for i, s in enumerate(shown):
            cy = 80 + i * 72
            enabled = bool(s.get("enabled", True))
            draw_shadow_card(dst, 14, cy, 552, 66, 12, p["panel"], p["border"], shadow=True, shadow_dy=2)
            draw_text(dst, 26, cy + 9, str(s.get("title") or "提醒")[:12], p["text"] if enabled else p["muted"], "pet18")
            draw_text(dst, 26, cy + 36, describe_schedule_local(s, now)[:26], p["muted"] if enabled else p["dim"], "pet14")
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
        for key, label in (("sched_chip1", "1分钟后 · 喝水"), ("sched_chip2", "每30分钟 · 活动"), ("sched_chip3", "每天08:00 · 早安")):
            rx, ry, rw, rh = [int(v) for v in RECTS[key]]
            draw_card(dst, rx, ry, rw, rh, 12, p["panel2"], p["border"])
            draw_center(dst, rx + rw // 2, ry + (rh - 16) // 2 - 2, label, p["sky"], "pet16")
        draw_text(dst, 18, 382, "语音说：「每天8点提醒我喝水」「10分钟后提醒我收衣服」", p["dim"], "pet12")
        draw_text(dst, 18, 402, "到点后：气泡提醒 + 自动写入对话记录（可朗读）", p["dim"], "pet12")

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
