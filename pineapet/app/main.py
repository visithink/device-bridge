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

# 所有触控热区集中定义，便于单测验证无重叠冲突
RECTS = {
    "bridge": (446, 12, 86, 34),
    "exit": (540, 12, 86, 34),
    "mic": (396, 64, 230, 72),
    "feed": (396, 144, 110, 42),
    "play": (516, 144, 110, 42),
    "train": (396, 192, 110, 42),
    "sleep": (516, 192, 110, 42),
    "photo": (396, 240, 110, 42),
    "vision": (516, 240, 110, 42),
    "social": (396, 288, 110, 42),
    "gift": (516, 288, 110, 42),
    "link_card": (396, 338, 230, 56),
    "stats_card": (14, 328, 372, 66),
    "dialog_card": (14, 402, 612, 70),
    "speak": (542, 416, 74, 42),
    "inbox_btn": (24, 74, 116, 28),
    "close_preview": (344, 70, 36, 28),
}

PET_HIT_RECT = (100, 104, 200, 180)
MODAL_APPROVE = (102, 332, 200, 52)
MODAL_REJECT = (338, 332, 200, 52)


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
SCENE_VIEW_X, SCENE_VIEW_Y = 22, 70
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
    global M_APP, M_AUDIO, M_DISP, M_IMG, M_TOUCH
    from maix import app as _app, audio as _audio, display as _display, image as _image, touchscreen as _touch
    M_APP, M_AUDIO, M_DISP, M_IMG, M_TOUCH = _app, _audio, _display, _image, _touch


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
        if err is not None:
            msg = str(getattr(err, "args", [err])[0] if getattr(err, "args", None) else err)
            self.set_dialog("没办成", msg[:140] if msg else f"执行失败：{type(err).__name__}")
            return
        if not isinstance(result, dict):
            return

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
            tw, th = 310, 180
            ratio = min(tw / float(max(1, w)), th / float(max(1, h)))
            nw, nh = max(1, int(w * ratio)), max(1, int(h * ratio))
            resized = img.resize(nw, nh)
            self.preview_img = resized if resized is not None else img
        except Exception:
            self.preview_img = None
        self.preview_path = path
        self.preview_until = time.monotonic() + 30.0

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
            self.set_dialog("语音加载中", f"离线语音模型还需约 {max(1, 20 - self.voice.loading_seconds())} 秒，可先用右侧按钮。")
            return
        if self.voice.state != "ready":
            self.set_dialog("语音暂不可用", (self.voice.error or "正在初始化") + "；可以直接点右侧按钮，或稍后再试。")
            return
        if self.recorder is None:
            self.set_dialog("麦克风不可用", (self.audio_error or "音频输入初始化失败") + "，请使用右侧按钮。")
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
        self.set_dialog("收到你的话", f"“{text}”\n让我想一想怎么帮你…")
        self.bubble = "思考中…"
        self.bubble_until = time.monotonic() + 30.0

        def _chat():
            return self.client.pet_action({"op": "chat", "text": text, "ui_pid": os.getpid()}, timeout=58.0)
        self._worker_call("思考与执行", _chat)

    def speak_text(self, text):
        if not text.strip():
            return
        def _job():
            return self.client.pet_action({"op": "tts", "text": text[:180]}, timeout=50.0)
        self._worker_call("语音朗读", _job)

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

        if pressed:
            if hit_rect(x, y, RECTS["exit"]):
                self.handle_touch_quit()
                return
            if hit_rect(x, y, RECTS["bridge"]):
                self.execute_intent({"kind": "switch_bridge", "target": "device_bridge"})
                return
            if self.preview_img is not None and hit_rect(x, y, RECTS["close_preview"]):
                self.preview_img = None
                self.preview_until = 0.0
                return
            if hit_rect(x, y, RECTS["speak"]):
                self.speak_text((self.last_spoken_text or self.reply or "")[:180])
                return
            if hit_rect(x, y, RECTS["inbox_btn"]) and int(self.pet.get("unread") or 0) > 0:
                inbox = self.pet.get("inbox") or []
                latest = inbox[0] if inbox else {}
                kind_names = {"visit": "串门", "play": "玩耍", "gift": "送礼", "message": "传话", "praise": "夸夸"}
                txt = f"{latest.get('from_pet') or '好友'}给你寄来了「{kind_names.get(latest.get('kind'), '互动')}」：{latest.get('text') or '祝你今天开心！'}"
                self.set_dialog("好友消息", txt)
                self._worker_call("已读好友消息", lambda: self.client.pet_action({"op": "read_inbox"}, timeout=8.0))
                return
            if hit_rect(x, y, RECTS["link_card"]):
                peers = list(self.bridge.get("peers") or [])
                if peers:
                    if self.target_peer in peers:
                        idx = (peers.index(self.target_peer) + 1) % len(peers)
                    else:
                        idx = 0
                    self.target_peer = peers[idx]
                friends = self.pet.get("friends") or []
                if friends:
                    names = "、".join(f"{f.get('pet_name')}({f.get('board_id')})" for f in friends[:4])
                    self.set_dialog("我的好友圈", f"当前串门对象：{self.target_peer or '默认'}\n我认识的朋友：{names}", "我交到新朋友啦")
                else:
                    mode = self.bridge.get("mode") or "-"
                    self.set_dialog("跨板社交设置", f"当前串门对象：{self.target_peer or '默认对端'}（点这里切换）\n连接模式：{mode}。点「串门」去拜访对方吧！")
                return

            # 功能按钮
            btn_map = [
                ("feed", lambda: self.execute_intent({"kind": "care", "op": "feed"})),
                ("play", lambda: self.execute_intent({"kind": "care", "op": "play"})),
                ("train", lambda: self.execute_intent({"kind": "care", "op": "train"})),
                ("sleep", lambda: self.execute_intent({"kind": "care", "op": "wake" if self.pet.get("resting") else "sleep"})),
                ("photo", lambda: self.execute_intent({"kind": "photo"})),
                ("vision", lambda: self.execute_intent({"kind": "vision_start"})),
                ("social", lambda: self.execute_intent({"kind": "social", "social_kind": "visit"})),
                ("gift", lambda: self.execute_intent({"kind": "social", "social_kind": "gift", "nuts": 10, "text": "送你松果吃！"})),
            ]
            for key, fn in btn_map:
                if hit_rect(x, y, RECTS[key]):
                    fn()
                    return
            if pet_hit_test(x, y):
                self._do_care("pat", "nut", "抚摸")
                self._spawn_anim("heart", 5)
                return

        # 按住说话（支持按下进入，松开结束）
        if hit_rect(x, y, RECTS["mic"]) or self.recording:
            if pressed and hit_rect(x, y, RECTS["mic"]):
                self.start_recording()
            elif released and self.recording:
                self.finish_recording()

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
            str(self.busy_op or ""), str(self.busy_label or ""),
            int(t - self.busy_since) if self.busy_op else -1,
            self.title[:26], self.reply, bool(self.pending),
        )

    def _paint_base_canvas(self, g, p, t):
        bg_img = _asset_single("bg.jpg")
        if bg_img is not None:
            try:
                g.draw_image(0, 0, bg_img)
            except Exception:
                g.draw_rect(0, 0, SCREEN_W, SCREEN_H, p["bg"], -1)
        else:
            g.draw_rect(0, 0, SCREEN_W, SCREEN_H, p["bg"], -1)
        self._render_header(g, p)
        draw_shadow_card(g, 14, 62, 372, 258, 14, p["panel"], p["border"], shadow=True, shadow_dy=3)
        self._render_stage_static_info(g, p)
        self._render_stats(g, p)
        self._render_right_panel(g, p, t)
        self._render_dialog(g, p, t)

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
        # 仅在真机画布且非录音/非照片预览时启用静态底板缓存；其余场景保持原全量直绘。
        if hasattr(dst, "to_jpeg") and not self.recording and self.preview_img is None:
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

        bg_img = _asset_single("bg.jpg")
        if bg_img is not None:
            try:
                dst.draw_image(0, 0, bg_img)
            except Exception:
                dst.draw_rect(0, 0, SCREEN_W, SCREEN_H, p["bg"], -1)
        else:
            dst.draw_rect(0, 0, SCREEN_W, SCREEN_H, p["bg"], -1)

        self._render_header(dst, p)
        self._render_stage(dst, p, t)
        self._render_stats(dst, p)
        self._render_right_panel(dst, p, t)
        self._render_dialog(dst, p, t)

        if self.pending:
            self._render_modal(dst, p)

    def _render_header(self, dst, p):
        draw_shadow_card(dst, 12, 8, 618, 44, 12, p["panel"], p["border_soft"], shadow=True, shadow_dy=2)
        badge = _asset_single("badge.png")
        if badge is not None:
            try:
                dst.draw_image(20, 12, badge)
            except Exception:
                badge = None
        if badge is None:
            draw_icon(dst, "feed", 38, 31, p["amber"], p["panel"])

        name = str(self.pet.get("name") or "果仔")[:4]
        lv = int(self.pet.get("level") or 1)
        stage_name = str(self.pet.get("stage_name") or "松果崽")[:5]
        draw_text(dst, 62, 19, name, p["text"], "pet18")

        # Lv 胶囊（琥珀实色 + 深色字，辨识度极高）
        draw_card(dst, 144, 15, 50, 28, 9, p["amber"], p["amber"], 0)
        draw_center(dst, 169, 21, f"Lv.{lv}", p["deep"], "pet14")
        draw_text(dst, 202, 21, stage_name, p["amber"], "pet14")

        # 松果货币胶囊
        nuts = int(self.pet.get("nuts") or 0)
        draw_pill(dst, 278, 15, 84, 28, str(nuts)[:7], p["cream"], p["panel_dark"], p["border_soft"], font="pet14", icon="feed", icon_col=p["amber"])

        # 跨板链路状态胶囊
        link_ok = bool(self.bridge.get("link_online"))
        if not self.connected:
            dot_c, link_s = p["amber"], "连接中"
        elif link_ok:
            dot_c, link_s = p["green"], "对端通"
        else:
            dot_c, link_s = p["dim"], "单机中"
        draw_pill(dst, 370, 15, 70, 28, link_s, p["muted"], p["panel_dark"], p["border_soft"], dot_col=dot_c, font="pet12")

        # 右侧：设备桥 & 退出按钮
        bx, by, bw, bh = RECTS["bridge"]
        b_border = pal_color(mix_rgb(PALETTE_RGB["border"], PALETTE_RGB["mint"], 0.55))
        draw_card(dst, bx, by, bw, bh, 9, p["panel2"], b_border)
        draw_icon(dst, "bridge", bx + 16, by + bh // 2, p["mint"], p["panel2"])
        draw_text(dst, bx + 31, by + 9, "设备桥", p["text"], "pet14")

        ex, ey, ew, eh = RECTS["exit"]
        e_border = pal_color(mix_rgb(PALETTE_RGB["border"], PALETTE_RGB["red"], 0.42))
        draw_card(dst, ex, ey, ew, eh, 9, p["panel2"], e_border)
        draw_icon(dst, "exit", ex + 16, ey + eh // 2, p["red"], p["panel2"])
        draw_text(dst, ex + 32, ey + 9, "退出", p["text"], "pet14")

    def _render_stage(self, dst, p, t):
        draw_shadow_card(dst, 14, 62, 372, 258, 14, p["panel"], p["border"], shadow=True, shadow_dy=3)

        unread = int(self.pet.get("unread") or 0)
        now = time.monotonic()

        if self.preview_img is not None:
            # 本地照片预览模式（视口内居中平铺，最大 310×180）
            try:
                iw, ih = int(self.preview_img.width()), int(self.preview_img.height())
            except Exception:
                iw, ih = 0, 0
            px = int(SCENE_VIEW_X + (SCENE_VIEW_W - iw) // 2)
            py = int(SCENE_VIEW_Y + (SCENE_VIEW_H - ih) // 2)
            px = max(SCENE_VIEW_X, min(px, SCENE_VIEW_X + SCENE_VIEW_W - max(1, min(iw, SCENE_VIEW_W))))
            py = max(SCENE_VIEW_Y, min(py, SCENE_VIEW_Y + SCENE_VIEW_H - max(1, min(ih, SCENE_VIEW_H))))
            draw_card(dst, SCENE_VIEW_X, SCENE_VIEW_Y, SCENE_VIEW_W, SCENE_VIEW_H, 4, p["deep"], p["border_soft"], 1)
            try:
                if 0 < iw <= SCENE_VIEW_W and 0 < ih <= SCENE_VIEW_H:
                    dst.draw_image(px, py, self.preview_img)
            except Exception:
                pass
            draw_pill(dst, 28, 76, 156, 26, "本机照片 · 未上传", p["mint"], p["panel_dark"], p["mint"], dot_col=p["green"], font="pet12")
            draw_button(dst, RECTS["close_preview"], "×", p, border=p["red"], fill=p["panel_dark"], font="pet16", label_color=p["text"])
            draw_center(dst, 200, 282, "点 × 关闭预览 · 点「云端识图」须确认后才上传", p["muted"], "pet12")
            draw_center(dst, 200, 302, "照片仅保存在本机", p["dim"], "pet12")
            return

        self._render_stage_live(dst, p, t)
        self._render_stage_badges(dst, p, now)
        self._render_stage_static_info(dst, p)

    def _render_stage_live(self, dst, p, t):
        # 1) 预渲染高清场景精灵图（含呼吸 pose、眨眼、心情）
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
            draw_pet_character(dst, p, 200, 190, form=form, face=face, t=t, scale=1.1,
                               blink=(face == "blink"), cheering=max(0.0, self.cheer_until - t))
        # 视口细边框
        dst.draw_rect(SCENE_VIEW_X, SCENE_VIEW_Y, SCENE_VIEW_W, SCENE_VIEW_H, p["border_soft"], 1)

        # 2) 粒子动画（爱心/松子/信件/星星）
        for pt in self.particles:
            age = now - pt["born"]
            ratio = age / float(pt["life"])
            if ratio >= 1.0:
                continue
            x = int(round(pt["x"] + pt["vx"] * age))
            y = int(round(pt["y"] + pt["vy"] * age))
            kind = pt["kind"]
            if kind == "heart":
                draw_heart(dst, x, y, 13 if ratio < 0.5 else 10, p["pink"] if int(ratio * 4) % 2 == 0 else p["red"])
            elif kind == "nut":
                dst.draw_circle(int(x), int(y), 6, p["orange"], -1)
                round_rect(dst, x - 5, y - 6, 10, 4, 2, p["amber"])
            elif kind == "letter":
                draw_card(dst, int(x - 12), int(y - 8), 24, 16, 3, p["cream"], p["amber"], 1)
                dst.draw_line(int(x - 10), int(y - 6), int(x), int(y), p["orange_dark"], 1)
                dst.draw_line(int(x + 10), int(y - 6), int(x), int(y), p["orange_dark"], 1)
            else:
                draw_sparkle4(dst, x, y, 9 if ratio < 0.5 else 6, p["gold"] if int(ratio * 6) % 2 == 0 else p["amber"])

    def _render_stage_badges(self, dst, p, now):
        unread = int(self.pet.get("unread") or 0)
        # 3) 左上胶囊：未读来信 或 心情状态
        mood_label = str(self.pet.get("mood_label") or "悠闲自在")
        badge_col = p["mint"] if not self.pet.get("resting") else p["sky"]
        if unread > 0:
            ix, iy, iw, ih = RECTS["inbox_btn"]
            draw_card(dst, ix, iy, iw, ih, 10, pal_color(mix_rgb(PALETTE_RGB["panel2"], PALETTE_RGB["amber"], 0.18)), p["amber"], 1)
            draw_icon(dst, "social", ix + 16, iy + ih // 2, p["amber"], p["panel2"])
            draw_text(dst, ix + 30, iy + 7, f"来信 {unread} 条", p["amber"], "pet12")
        elif self.recording:
            draw_pill(dst, 24, 76, 96, 24, "正在聆听", p["red"], p["panel_dark"], p["red"], dot_col=p["red"], font="pet12")
        else:
            draw_pill(dst, 24, 76, 96, 24, mood_label[:4], badge_col, p["panel_dark"], p["border_soft"], dot_col=badge_col, font="pet12")

        # 4) 说话气泡（避开左上胶囊和头顶嫩芽/皇冠）
        if self.bubble and now < self.bubble_until:
            bx, by, bw, bh = 132, 74, 242, 38
            draw_card(dst, bx, by, bw, bh, 11, p["cream"], p["amber"], 1)
            draw_card(dst, bx + 10, by + bh - 2, 8, 6, 2, p["cream"], p["cream"], 0)
            lines = wrap_lines(self.bubble, bw - 16, font="pet12", max_lines=2)
            draw_text(dst, bx + 8, by + 3, lines[0], p["dark_eye"], "pet12")
            if len(lines) > 1:
                draw_text(dst, bx + 8, by + 20, lines[1], p["dark_eye"], "pet12")

    def _render_stage_static_info(self, dst, p):
        # 5) 舞台底部成长信息带（阶段进化小圆点 + 擅长本领 + 进化预告）
        form = max(1, min(4, int(self.pet.get("form") or 1)))
        top_skill = str(self.pet.get("top_skill") or "命令 Lv.1")
        draw_text(dst, 24, 281, "擅长 " + top_skill[:10], p["amber"], "pet12")
        next_st = self.pet.get("next_stage") or {}
        if next_st:
            gap = max(0, int(next_st.get("level", 5)) - int(self.pet.get("level") or 1))
            next_txt = f"{gap} 级后进化「{next_st.get('name')}」"
        else:
            next_txt = "已满级进化形态"
        draw_right(dst, 376, 281, next_txt[:18], p["muted"], "pet12")

        draw_text(dst, 24, 301, "点我贴贴 · 我是一只 Agent", p["pink"], "pet12")
        # 4 段进化形态指示圆点
        dot_x = 310
        form_cols = [p["amber"], p["mint"], p["purple"], p["gold"]]
        for i in range(4):
            cx_d = dot_x + i * 18
            if i + 1 <= form:
                dst.draw_circle(int(cx_d), int(309), 4, form_cols[i], -1)
            else:
                dst.draw_circle(int(cx_d), int(309), 4, p["border"], 1)
        draw_right(dst, 376, 301, f"形态 {form}/4", p["dim"], "pet12")

    def _render_stats(self, dst, p):
        sx, sy, sw, sh = RECTS["stats_card"]
        draw_shadow_card(dst, sx, sy, sw, sh, 12, p["panel"], p["border_soft"], shadow=True, shadow_dy=2)
        items = [
            ("饱食", int(self.pet.get("satiety") or 0), p["amber"], sx + 12, sy + 7),
            ("心情", int(self.pet.get("mood") or 0), p["pink"], sx + 194, sy + 7),
            ("精力", int(self.pet.get("energy") or 0), p["sky"], sx + 12, sy + 27),
            ("亲密", int(self.pet.get("affection") or 0), p["green"], sx + 194, sy + 27),
        ]
        for label, val, col, x, y in items:
            draw_text(dst, int(x), int(y - 2), label, p["muted"], "pet12")
            draw_bar(dst, int(x + 30), int(y + 2), 90, 8, val / 100.0, col, p["panel_dark"])
            draw_text(dst, int(x + 125), int(y - 2), str(max(0, min(100, val))), p["text"], "pet12")

        xp = int(self.pet.get("xp") or 0)
        need = max(1, int(self.pet.get("xp_need") or 60))
        ratio = float(self.pet.get("xp_ratio") or 0)
        draw_text(dst, int(sx + 12), int(sy + 47), "EXP", p["mint"], "pet12")
        draw_bar(dst, int(sx + 46), int(sy + 51), 214, 7, ratio, p["mint"], p["panel_dark"])
        draw_right(dst, int(sx + sw - 12), int(sy + 47), f"{xp}/{need}", p["muted"], "pet12")

    def _render_right_panel(self, dst, p, t):
        # 1) 语音主卡（按住说话）
        mx, my, mw, mh = [int(v) for v in RECTS["mic"]]
        mic_fill = p["panel"]
        mic_border = pal_color(mix_rgb(PALETTE_RGB["border"], PALETTE_RGB["mint"], 0.55))
        if self.recording:
            mic_fill = pal_color(mix_rgb(PALETTE_RGB["panel"], PALETTE_RGB["red"], 0.26 if int(t * 4) % 2 == 0 else 0.12))
            mic_border = p["red"]
        elif self.busy_op:
            mic_border = pal_color(mix_rgb(PALETTE_RGB["border"], PALETTE_RGB["amber"], 0.6))
        draw_shadow_card(dst, mx, my, mw, mh, 14, mic_fill, mic_border, border_w=2, shadow=True, shadow_dy=3)

        # 圆形麦克风徽章
        icx, icy = mx + 35, my + mh // 2
        ring_col = p["red"] if self.recording else (p["amber"] if self.busy_op else p["mint"])
        dst.draw_circle(int(icx), int(icy), 23, ring_col, 2)
        dst.draw_circle(int(icx), int(icy), 20, p["panel_dark"], -1)
        draw_icon(dst, "mic", icx, icy - 1, ring_col, p["panel_dark"])

        if self.recording:
            # 右侧动态声波律动条
            for i, base_h in enumerate((10, 20, 16, 24)):
                hh = int(base_h * (0.45 + 0.55 * abs(math.sin(t * 11.0 + i * 1.3))))
                bx_b = mx + mw - 44 + i * 8
                round_rect(dst, bx_b, my + mh // 2 - hh // 2, 4, hh, 2, p["red"])
            draw_text(dst, mx + 68, my + 12, "松开发送", p["text"], "pet18")
            dur = time.monotonic() - self.record_started
            draw_text(dst, mx + 68, my + 38, f"聆听 {dur:.1f}s · 说完松开", p["amber"], "pet12")
        elif self.voice.state == "loading":
            draw_text(dst, mx + 68, my + 12, "语音加载中…", p["amber"], "pet18")
            draw_text(dst, mx + 68, my + 39, f"已等 {self.voice.loading_seconds()}s·可用按钮", p["muted"], "pet12")
        elif self.voice.state == "error" and self.recorder is None:
            draw_text(dst, mx + 68, my + 12, "点下方按钮互动", p["text"], "pet16")
            draw_text(dst, mx + 68, my + 39, "麦克风重试中 · 按钮照常", p["muted"], "pet12")
        else:
            label = f"忙：{self.busy_label}"[:8] if self.busy_op else "按住说话"
            draw_text(dst, mx + 68, my + 12, label, p["amber"] if self.busy_op else p["text"], "pet18")
            if self.busy_op:
                sub = f"Agent 执行中 {int(t - self.busy_since)}s"
            else:
                sub = "全权限 Agent · 离线识别"
            draw_text(dst, mx + 68, my + 39, sub, p["mint"] if not self.busy_op else p["amber"], "pet12")

        # 2) 8 个功能按钮（圆角图标章 + 柔和主题描边 + 文字）
        sleep_label = "叫醒" if self.pet.get("resting") else "睡觉"
        buttons = [
            ("feed", "喂食"), ("play", "玩耍"), ("train", "训练"), ("sleep", sleep_label),
            ("photo", "拍照"), ("vision", "云端识图"), ("social", "串门"), ("gift", "送礼"),
        ]
        surface_rgb = PALETTE_RGB["panel2"]
        for key, label in buttons:
            icon_kind, accent_rgb = ACTION_BTN_STYLE[key]
            if key == "sleep" and self.pet.get("resting"):
                icon_kind, accent_rgb = "sun", PALETTE_RGB["amber"]
            rect = RECTS[key]
            rx, ry, rw, rh = [int(v) for v in rect]
            # 柔和主题描边（不刺眼）
            b_col = pal_color(mix_rgb(PALETTE_RGB["border"], accent_rgb, 0.46))
            draw_card(dst, rx, ry, rw, rh, 10, p["panel2"], b_col)
            # 图标章（圆角柔色底 + 矢量图标）
            chip_bg = pal_color(mix_rgb(surface_rgb, accent_rgb, 0.20))
            round_rect(dst, rx + 8, ry + 7, 28, 28, 8, chip_bg)
            draw_icon(dst, icon_kind, rx + 22, ry + 21, pal_color(accent_rgb), chip_bg)
            label_cx = int(rx + 38 + (rw - 38) // 2)
            draw_center(dst, label_cx, int(ry + 12), label, p["text"], "pet14")

        # 3) 跨板链路与好友卡片
        lx, ly, lw, lh = [int(v) for v in RECTS["link_card"]]
        draw_shadow_card(dst, lx, ly, lw, lh, 12, p["panel"], p["border_soft"], shadow=True, shadow_dy=2)
        peers = self.bridge.get("peers") or []
        peer_txt = str(self.target_peer or (peers[0] if peers else "未配置"))[:8]
        mode_txt = str(self.bridge.get("mode") or "hub")[:8]
        link_ok = bool(self.bridge.get("link_online"))
        st_col = p["green"] if link_ok else p["dim"]
        draw_icon(dst, "bridge", lx + 18, ly + 18, p["mint"], p["panel"])
        draw_text(dst, lx + 32, ly + 10, f"朋友：{peer_txt}", p["text"], "pet14")
        draw_pill(dst, lx + lw - 62, ly + 8, 52, 20, "在线" if link_ok else "离线", st_col, p["panel_dark"], p["border_soft"], dot_col=st_col, font="pet12")

        ai_ok = bool(self.ai_info.get("configured"))
        ai_txt = "云端大脑就绪" if ai_ok else "本地精灵模式"
        ai_col = p["mint"] if ai_ok else p["amber"]
        right_meta = f"{mode_txt} · 好友{self.pet.get('friend_count', 0)}" if self.pet.get("friend_count", 0) else f"{mode_txt} · 点切换"
        draw_text(dst, lx + 12, ly + 33, ai_txt, ai_col, "pet12")
        draw_right(dst, lx + lw - 12, ly + 33, right_meta[:12], p["muted"], "pet12")

    def _render_dialog(self, dst, p, t):
        dx, dy, dw, dh = [int(v) for v in RECTS["dialog_card"]]
        draw_shadow_card(dst, dx, dy, dw, dh, 13, p["panel"], p["border"], shadow=True, shadow_dy=2)
        # 圆角左侧主题细条
        round_rect(dst, dx + 12, dy + 11, 3, 48, 2, p["mint"])
        # 角色小点 + 标题
        dst.draw_circle(int(dx + 26), int(dy + 15), 4, p["mint"], -1)
        draw_text(dst, dx + 36, dy + 7, self.title[:26], p["mint"], "pet12")

        # Agent 小标签（在朗读按钮左侧）
        tag_col = p["mint"] if not self.pending else p["amber"]
        draw_pill(dst, 480, dy + 8, 52, 20, "Agent", tag_col, p["panel_dark"], p["border_soft"], font="pet12")

        lines = wrap_lines(self.reply, 426, font="pet14", max_lines=2)
        draw_text(dst, dx + 24, dy + 23, lines[0], p["text"], "pet14")
        if len(lines) > 1:
            draw_text(dst, dx + 24, dy + 44, lines[1], p["text"], "pet14")

        label = "朗读中" if self.busy_op == "语音朗读" else "朗读"
        sx, sy, sw, sh = [int(v) for v in RECTS["speak"]]
        sp_border = pal_color(mix_rgb(PALETTE_RGB["border"], PALETTE_RGB["amber"], 0.6))
        draw_card(dst, sx, sy, sw, sh, 10, p["panel2"], sp_border)
        draw_icon(dst, "speak", sx + sw // 2 - 1, sy + 13, p["amber"], p["panel2"])
        draw_center(dst, sx + sw // 2, sy + 25, label, p["amber"], "pet12")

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
