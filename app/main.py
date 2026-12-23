"""设备桥 DeviceBridge —— MaixCAM2 板端可视化应用（640×480 横屏）。

功能：
- 实时显示本机 / 链路（同网直连或电脑中继）/ 对端状态，一键测试、读系统信息、开灯/关灯、拍照预览、刷新；
- 按住麦克风说话，用本地 SenseVoice 离线识别中文，再按自然语言指令同步调用对端工具；
- AI 对话互通：点「AI互聊」让两块板的 AI 助手自动多轮对话，或说“问对端AI：你好”向对端 AI 提问；
- 若板端 Agent 未运行会自动拉起；所有调用都走本机 Agent 的 /harness/<alias>（仅 127.0.0.1）；
- 退出时恢复 AI ISP 配置、停止语音服务并归还 busy 标记。
"""
import base64
import contextlib
import json
import os
import queue
import re
import signal
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

from maix import app, audio, display, image, touchscreen

AGENT_URL = "http://127.0.0.1:17800"
AGENT_DIR = Path("/root/devicebridge")
AGENT_CONFIG = AGENT_DIR / "agent.json"
AGENT_PID = AGENT_DIR / "agent.pid"
AGENT_LOG = AGENT_DIR / "logs" / "agent.out"
BUSY_PATH = Path("/maixapp/modelbest/run/busy")
FONT_PATH = "/maixapp/share/font/SourceHanSansCN-Regular.otf"
VOICE_MODEL = "/root/models/sensevoice-maixcam2/model.mud"
STATE_DIR = Path("/tmp/device_bridge_app")
PREVIEW_PATH = STATE_DIR / "preview.jpg"

SCREEN_W = 640
SCREEN_H = 480
MAX_RECORD_SECONDS = 8.0
MIN_RECORD_SECONDS = 0.32
SAMPLE_RATE = 16000

# 2.0 小屏布局：右侧单列主操作区（主按钮 212×62、2×2 功能键 102×56、补光灯开关 212×46、退出 212×40），
# 左侧预览放大到 368×222、结果卡精简为 122 高；所有可点热区高度 ≥40px（主操作 ≥46px）。
RIGHT_X = 414
RIGHT_W = 212
MIC_RECT = (RIGHT_X, 76, RIGHT_W, 96)
EXIT_RECT = (RIGHT_X, 426, RIGHT_W, 40)
PET_BTN_RECT = (206, 16, 92, 32)
PREVIEW_CARD_RECT = (14, 76, 388, 262)
PREVIEW_BOX = (24, 106, 368, 222)
RESULT_CARD_RECT = (14, 344, 388, 122)
ACTION_BUTTONS = [
    ("ai_auto", "AI 互聊", "双 AI 对话", (RIGHT_X, 180, RIGHT_W, 62)),
    ("ping", "测试", "连通检测", (RIGHT_X, 250, 102, 56)),
    ("info", "信息", "系统状态", (RIGHT_X + 110, 250, 102, 56)),
    ("capture", "拍照", "对端画面", (RIGHT_X, 312, 102, 56)),
    ("refresh", "刷新", "同步状态", (RIGHT_X + 110, 312, 102, 56)),
    ("led_toggle", "补光灯", "开 / 关对端灯", (RIGHT_X, 374, RIGHT_W, 46)),
]

PALETTE_RGB = {
    "bg": (10, 17, 30),
    "surface": (19, 31, 48),
    "surface_hi": (25, 41, 62),
    "panel_dark": (13, 23, 38),
    "border": (43, 67, 92),
    "border_soft": (34, 53, 76),
    "text": (241, 247, 255),
    "muted": (154, 174, 196),
    "dim": (108, 130, 154),
    "accent": (45, 212, 191),
    "accent2": (56, 189, 248),
    "green": (52, 211, 153),
    "red": (248, 113, 113),
    "amber": (251, 191, 36),
    "white": (255, 255, 255),
    "mic_dark": (8, 18, 30),
}

ACTION_LABELS = {
    "ping": "测试连通",
    "info": "读取系统信息",
    "led_on": "打开对端灯",
    "led_off": "关闭对端灯",
    "capture": "对端拍照",
    "refresh": "刷新状态",
    "ai_auto": "AI 互聊",
    "ai_chat": "AI 对话",
}

ACTION_TOOLS = {
    "ping": ("ping", {"message": "device_bridge_app"}),
    "info": ("sys.info", {}),
    "led_on": ("led.set", {"on": True}),
    "led_off": ("led.set", {"on": False}),
    "capture": ("camera.capture", {"width": 320, "quality": 72, "inline": True}),
}

_FONTS_LOADED = False
_PALETTE = None
_WRAP_CACHE = {}


class AppError(Exception):
    """可直接显示在界面上的中文错误。"""


class HarnessError(Exception):
    """对端调用返回的 ERROR[...] 文本。"""

    def __init__(self, raw):
        super().__init__(raw)
        self.raw = raw


# ---------------------------------------------------------------------------
# 纯逻辑：自然语言解析 / 结果与错误格式化（可在电脑上单测）
# ---------------------------------------------------------------------------
def normalize_text(text):
    value = str(text or "").strip().lower()
    return re.sub(r"[\s，。！？、,.!?;；:：\"'“”‘’（）()【】\[\]《》<>]+", "", value)


def parse_ai_message(text):
    """识别“问对端AI：...”类指令，返回要发给对端 AI 的消息；未命中返回 None。"""
    raw = " ".join(str(text or "").split()).strip()
    if not raw:
        return None
    peer = r"(?:对端|对面|对方|另一块板|另一台设备)"
    patterns = [
        rf"^(?:请|帮我|麻烦)?\s*(?:问一下|问问|问|跟|和|对|向)?\s*{peer}\s*(?:的\s*)?(?:ai|助手)\s*[：:，,]\s*(.+)$",
        rf"^(?:请|帮我|麻烦)?\s*(?:跟|和|对|向)\s*{peer}\s*(?:的\s*)?(?:ai|助手)\s*(?:说|告诉)\s*[：:，,\s]*(.*)$",
        rf"^(?:请|帮我|麻烦)?\s*(?:跟|和|对|向)\s*{peer}\s*(?:的\s*)?(?:ai|助手)\s*(.*)$",
        rf"^(?:请|帮我|麻烦)?\s*(?:问一下|问问|问|找)?\s*{peer}\s*(?:的\s*)?(?:ai|助手)\s*[：:，,\s]*(.*)$",
        rf"^(?:请|帮我|麻烦)?\s*(?:跟|和|对|向)\s*{peer}\s*(?:说|告诉)\s*[：:，,\s]*(.*)$",
        rf"^(?:请|帮我|麻烦)?\s*(?:问一下|问问|问)\s*{peer}\s*[：:，,\s]*(.*)$",
        r"^(?:ai|对端ai|ai助手)\s*(?:对话|聊天)\s*[：:，,\s]*(.*)$",
    ]
    for pattern in patterns:
        match = re.match(pattern, raw, re.IGNORECASE)
        if match:
            message = match.group(1).strip().strip("：:，, ")
            return message[:300]
    return None


def parse_command(text):
    """把一句中文自然语言映射为意图关键字。"""
    t = normalize_text(text)
    if not t:
        return "unknown"
    if t in ("退出", "退出应用", "退出程序", "关闭应用", "关闭程序", "关闭设备桥", "结束应用", "再见") or "退出" in t:
        return "exit"
    if t in (
        "宠物", "灵宠", "打开宠物", "看看宠物", "我的宠物", "松果宠物", "打开松果宠物",
        "松果灵宠", "打开灵宠", "养宠物", "逗宠物", "找宠物玩", "去宠物", "打开松果灵宠",
        "找果仔", "看看果仔",
    ) or "松果灵宠" in t or "灵宠" in t or ("宠物" in t and any(k in t for k in ("打开", "看看", "找", "玩", "逗", "养", "去"))):
        return "open_pet"
    if "刷新" in t or "重新检测" in t or "重新扫描" in t or "更新状态" in t or "重新连接" in t:
        return "refresh"
    if any(
        phrase in t
        for phrase in (
            "ai互聊",
            "ai互相聊",
            "ai之间聊",
            "两个ai聊",
            "双ai聊",
            "让ai聊",
            "你们聊聊",
            "互相聊聊",
            "互相聊天",
            "ai自动聊",
        )
    ) or t in ("ai对话", "ai聊天", "ai互相对话", "ai互相聊天"):
        return "ai_auto"
    if any(phrase in t for phrase in ("别关灯", "不要关灯", "不用关灯", "别关闭灯")):
        return "led_on"
    if any(phrase in t for phrase in ("别开灯", "不要开灯", "不用开灯", "别打开灯")):
        return "led_off"
    if (
        "关灯" in t
        or "关闭灯" in t
        or "关掉灯" in t
        or "把灯关" in t
        or "关一下灯" in t
        or "熄灭" in t
        or "灯光关" in t
        or re.search(r"灯.*(关|灭)", t)
        or re.search(r"(关|灭).*灯", t)
    ):
        return "led_off"
    if (
        "开灯" in t
        or "打开灯" in t
        or "开一下灯" in t
        or "把灯打开" in t
        or "亮灯" in t
        or "点亮" in t
        or "灯光开" in t
        or "灯打开" in t
        or re.search(r"灯.*(开|亮)", t)
        or re.search(r"(开|亮).*灯", t)
    ):
        return "led_on"
    if (
        "拍照" in t
        or "拍张" in t
        or "拍一张" in t
        or "拍个" in t
        or "拍下" in t
        or "拍一下" in t
        or "拍吧" in t
        or "照相" in t
        or "照片" in t
        or "摄像头" in t
        or "画面" in t
        or "来张" in t
        or "来一张" in t
        or "看看对端" in t
        or "看看对面" in t
        or ("拍" in t and "拍" == t[:1])
    ):
        return "capture"
    if (
        "系统信息" in t
        or "设备信息" in t
        or "状态信息" in t
        or "详细信息" in t
        or "系统状态" in t
        or "设备状态" in t
        or "主机名" in t
        or "内存" in t
        or "温度" in t
        or "运行时间" in t
        or "版本" in t
        or "配置" in t
        or "硬件" in t
        or "参数" in t
        or "信息" in t
        or "系统" == t
        or "环境" in t
    ):
        return "info"
    if (
        "测试" in t
        or "在吗" in t
        or "连通" in t
        or "连接" in t
        or "ping" in t
        or "在线" in t
        or "通不通" in t
        or "通吗" in t
        or "检查" in t
        or "联系" in t
        or "状态" in t
        or "正常吗" in t
        or re.search(r"(对端|设备|对面).*(怎么样|如何)", t)
    ):
        return "ping"
    if (
        "再来一次" in t
        or "再试一次" in t
        or "再来一遍" in t
        or "重复" in t
        or "重试" in t
        or "再来" == t
        or "上一次" in t
        or "刚才的" in t
        or "继续" == t
    ):
        return "repeat"
    return "unknown"


def build_action(kind):
    if kind not in ACTION_TOOLS:
        return None
    tool, args = ACTION_TOOLS[kind]
    return {"kind": kind, "tool": tool, "args": dict(args), "label": ACTION_LABELS[kind]}


def tool_alias(peer, tool):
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


def format_payload(kind, payload, peer="b", elapsed_ms=None):
    """把对端工具结果格式化为 (标题, 多行正文)。"""
    if not isinstance(payload, dict):
        return "操作完成", str(payload)[:80]
    device = str(payload.get("device") or peer)
    simulated = bool(payload.get("simulated"))

    if kind == "ping":
        title = f"对端 {device} 在线"
        if elapsed_ms is not None:
            body = f"同步调用往返正常 · 耗时 {int(elapsed_ms)} ms"
        else:
            body = "同步调用往返正常"
        return title, body

    if kind == "info":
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
        line3 = " · ".join(parts3)
        return title, "\n".join([line1, line2, line3])

    if kind == "led_on":
        state = bool(payload.get("on", True))
        title = f"对端 {device} 的灯已{'打开' if state else '关闭'}"
        body = "指令已由对端执行" + ("（模拟设备）" if simulated else "")
        return title, body

    if kind == "led_off":
        state = bool(payload.get("on", False))
        title = f"对端 {device} 的灯已{'打开' if state else '关闭'}"
        body = "指令已由对端执行" + ("（模拟设备）" if simulated else "")
        return title, body

    if kind == "capture":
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

    if kind == "ai_chat":
        title = f"对端 {device} 的 AI 回复"
        reply = " ".join(str(payload.get("reply") or "").split())
        if not reply:
            reply = "对端 AI 返回了空内容，请重试。"
        return title, reply[:400]

    return "操作完成", json.dumps(payload, ensure_ascii=False)[:100]


def parse_harness_error(raw):
    text = str(raw or "").strip()
    match = re.match(r"^ERROR\[([^\]]+)\]:\s*(.*)$", text, re.S)
    if not match:
        return "unknown", text[:120]
    return match.group(1).strip(), match.group(2).strip()


def format_error_text(raw, mode="hub"):
    """把 ERROR[code]: msg 或普通异常文本格式化为 (标题, 正文)。"""
    if isinstance(raw, Exception) and not isinstance(raw, HarnessError):
        return "无法执行", str(raw)[:90]
    raw_text = raw.raw if isinstance(raw, HarnessError) else str(raw or "")
    code, message = parse_harness_error(raw_text)
    direct = str(mode or "hub").lower() == "direct"
    if code == "unavailable":
        if direct:
            return "对端未连通", "请确认两块板连接同一个 Wi-Fi/热点，且对端已打开过设备桥（Agent 在线）。"
        return "对端当前离线", "电脑中继或对端设备未连通，请确认电脑端 Hub 已启动、对端板已完成部署。"
    if code == "timeout":
        return "对端响应超时", "请稍后重试；若对端刚启动，请等待几秒再试。"
    if code in ("forbidden", "unauthorized"):
        if direct:
            return "调用被拒绝", "请重新在电脑端运行 dbridge direct-setup 同步设备配置。"
        return "调用被拒绝", "请重新在电脑端执行 dbridge setup 同步设备配置。"
    if code == "unknown_tool":
        if direct:
            return "对端工具未配置", "请重新在电脑端运行 dbridge direct-setup 同步工具配置。"
        return "对端工具未配置", "请重新在电脑端执行 dbridge setup 同步工具配置。"
    if code == "tool_error":
        return "对端执行失败", (message or "请检查对端设备状态后重试。")[:90]
    if code == "ai_config":
        return "AI 服务未配置", (message or "请运行 dbridge set-ai-key 设置个人 API Key，并确认 AI 配置已下发。")[:90]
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


def local_ai_error(exc):
    """把本机 /ai/chat 返回的 ERROR[...] 转为界面可读的 AppError。"""
    code, message = parse_harness_error(getattr(exc, "raw", exc))
    message = " ".join(str(message or "").split())
    if code == "ai_config":
        return AppError(("本端 AI 未配置：" + (message or "请运行 dbridge set-ai-key 设置个人 API Key。"))[:140])
    if code == "ai_auth":
        return AppError(("本端 AI 鉴权失败：" + (message or "请检查个人 API Key 的权限或额度。"))[:140])
    if code == "ai_timeout":
        return AppError("本端 AI 响应超时，请稍后重试或调大 AI timeout_ms。")
    if code == "busy":
        return AppError("本端 AI 正忙，请稍后重试。")
    return AppError(("本端 AI 调用失败：" + (message or code))[:140])


# ---------------------------------------------------------------------------
# 本机 Agent 客户端（只访问 127.0.0.1:17800）
# ---------------------------------------------------------------------------
class AgentClient:
    _spawn_lock = threading.Lock()

    def __init__(self, base_url=AGENT_URL):
        self.base_url = base_url.rstrip("/")
        self._opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    def _get_json(self, path, timeout=1.0):
        try:
            req = urllib.request.Request(self.base_url + path, headers={"Accept": "application/json"}, method="GET")
            with self._opener.open(req, timeout=timeout) as resp:
                if int(resp.status) != 200:
                    return None
                data = json.loads(resp.read(256 * 1024).decode("utf-8"))
                return data if isinstance(data, dict) else None
        except Exception:
            return None

    def health(self, timeout=0.6):
        return self._get_json("/health", timeout)

    def ui_status(self, timeout=1.2):
        return self._get_json("/ui/status", timeout)

    def ensure_agent(self):
        info = self.health()
        if info and info.get("ok"):
            return info
        with self._spawn_lock:
            info = self.health()
            if info and info.get("ok"):
                return info
            if not AGENT_CONFIG.is_file():
                raise AppError("板端 Agent 尚未部署，请在电脑运行 dbridge direct-setup（直连）或 dbridge setup（中继）。")
            try:
                AGENT_LOG.parent.mkdir(parents=True, exist_ok=True)
                AGENT_DIR.mkdir(parents=True, exist_ok=True)
            except OSError:
                pass
            env = {**os.environ, "PYTHONUNBUFFERED": "1"}
            try:
                with AGENT_LOG.open("ab") as log_file:
                    proc = subprocess.Popen(
                        [sys.executable, "-B", "-m", "dbridge.cli", "agent", "--config", str(AGENT_CONFIG)],
                        cwd=str(AGENT_DIR),
                        stdin=subprocess.DEVNULL,
                        stdout=log_file,
                        stderr=subprocess.STDOUT,
                        start_new_session=True,
                        env=env,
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
                    print(f"[agent] 已自动拉起本机 Agent pid={proc.pid}")
                    return info
                if proc.poll() is not None:
                    break
            print("[agent] 自动拉起失败，最近日志见 /root/devicebridge/logs/agent.out")
            raise AppError("本机 Agent 启动失败，请检查部署后重试。")

    def call_peer(self, peer, tool, args):
        alias = tool_alias(peer, tool)
        info = self.health(0.8)
        if info is not None:
            aliases = set(info.get("harness_tools") or [])
            if alias not in aliases:
                raise AppError(f"本机 Agent 未配置对端 {peer} 的工具，请在电脑端重新运行 direct-setup（直连）或 setup（中继）。")
        url = f"{self.base_url}/harness/{urllib.parse.quote(alias, safe='')}"
        body = json.dumps(args, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(
            url,
            data=body,
            headers={"Content-Type": "application/json", "Accept": "text/plain"},
            method="POST",
        )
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
            raise HarnessError(f"ERROR[{code}]: {message}") from None
        except (socket.timeout, TimeoutError):
            raise AppError("等待对端响应超时，请稍后重试。") from None
        except urllib.error.URLError as exc:
            if isinstance(exc.reason, (socket.timeout, TimeoutError)):
                raise AppError("等待对端响应超时，请稍后重试。") from None
            raise AppError("本机 Agent 无法访问，请确认板端已完成部署。") from None
        except OSError as exc:
            raise AppError(f"本机 Agent 访问失败：{exc}") from None
        elapsed = int((time.monotonic() - started) * 1000)
        text = raw.decode("utf-8", "replace").strip()
        if text.startswith("ERROR[") and "]:" in text:
            raise HarnessError(text)
        try:
            payload = json.loads(text)
        except ValueError:
            payload = text
        if isinstance(payload, dict) and payload.get("error") and not payload.get("ok"):
            message = payload.get("error")
            if isinstance(message, dict):
                message = message.get("message") or message.get("code") or "error"
            raise HarnessError(f"ERROR[unknown]: {message}")
        return payload, elapsed

    def local_ai_chat(self, message, history=None, max_tokens=None):
        """调用本机 Agent 的 /ai/chat（仅 127.0.0.1），返回本端 AI 的回复结果。"""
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
            raise HarnessError(f"ERROR[{code}]: {text or f'HTTP {exc.code}'}") from None
        except (socket.timeout, TimeoutError):
            raise AppError("本端 AI 响应超时，请稍后重试。") from None
        except urllib.error.URLError as exc:
            if isinstance(exc.reason, (socket.timeout, TimeoutError)):
                raise AppError("本端 AI 响应超时，请稍后重试。") from None
            raise AppError("本机 Agent 无法访问，请确认板端已完成部署。") from None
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
            raise HarnessError(f"ERROR[{code}]: {msg}")
        return data.get("result")


# ---------------------------------------------------------------------------
# 本地离线语音识别（SenseVoice）
# ---------------------------------------------------------------------------
class VoiceEngine:
    def __init__(self, model_path=VOICE_MODEL):
        self.model_path = model_path
        self.state = "idle"  # idle / loading / ready / error / stopped
        self.error = ""
        self.client = None
        self.thread = None
        self._stop = threading.Event()
        self._started_mono = 0.0

    def start(self):
        if not Path(self.model_path).is_file():
            self.state = "error"
            self.error = "未找到本地语音模型"
            print("[voice] model not found:", self.model_path)
            return
        self.state = "loading"
        self.error = ""
        self._started_mono = time.monotonic()
        self.thread = threading.Thread(target=self._run, daemon=True)
        self.thread.start()

    def loading_seconds(self):
        if self.state != "loading":
            return 0
        return max(0, int(time.monotonic() - self._started_mono))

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
                    print(f"[voice] ready in {time.monotonic() - self._started_mono:.1f}s")
                    return
                if getattr(client, "thread_is_exit", False):
                    self.state = "error"
                    self.error = "语音模型启动失败"
                    print("[voice] model start failed")
                    return
                time.sleep(0.4)
            if self._stop.is_set():
                self.state = "stopped"
            elif self.state == "loading":
                self.state = "error"
                self.error = "语音模型加载超时"
                print("[voice] load timeout")
        except Exception as exc:  # noqa: BLE001 - 需要把错误显示到界面
            if not self._stop.is_set():
                self.state = "error"
                self.error = f"{type(exc).__name__}: {exc}"[:60]
                print(f"[voice] init failed: {type(exc).__name__}: {exc}")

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
        if client is not None:
            with contextlib.suppress(Exception):
                client.stop()
        if self.thread is not None and self.state == "loading":
            self.thread.join(timeout=1.0)
        self.state = "stopped"


# ---------------------------------------------------------------------------
# 界面绘制辅助
# ---------------------------------------------------------------------------
def load_fonts():
    global _FONTS_LOADED
    if _FONTS_LOADED:
        return
    for name, size in (("db24", 24), ("db20", 20), ("db16", 16), ("db14", 14), ("db12", 12)):
        with contextlib.suppress(Exception):
            image.load_font(name, FONT_PATH, size=size)
    _FONTS_LOADED = True


def palette():
    global _PALETTE
    if _PALETTE is None:
        _PALETTE = {name: image.Color.from_rgb(*rgb) for name, rgb in PALETTE_RGB.items()}
    return _PALETTE


def text_width(text, font="db14"):
    try:
        return int(image.string_size(str(text), font=font)[0])
    except Exception:
        return len(str(text)) * 12


def draw_text(dst, x, y, text, color, font="db16"):
    dst.draw_string(int(x), int(y), str(text), color, font=font, wrap=False)


def draw_center(dst, cx, y, text, color, font="db14"):
    draw_text(dst, cx - text_width(text, font) // 2, y, text, color, font)


def draw_right(dst, right, y, text, color, font="db14"):
    draw_text(dst, right - text_width(text, font), y, text, color, font)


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


def draw_card(dst, x, y, w, h, r, fill, border, pal):
    round_rect(dst, x, y, w, h, r, border)
    round_rect(dst, x + 1, y + 1, w - 2, h - 2, max(0, r - 1), fill)


def wrap_lines(text, font, max_width, max_lines):
    key = (str(text), font, int(max_width), int(max_lines))
    cached = _WRAP_CACHE.get(key)
    if cached is not None:
        return cached
    raw_lines = str(text).replace("\r", "").split("\n")
    out = []
    truncated = False
    for raw in raw_lines:
        if len(out) >= max_lines:
            truncated = True
            break
        if raw == "":
            out.append("")
            continue
        line = ""
        for ch in raw:
            trial = line + ch
            if line and text_width(trial, font) > max_width:
                out.append(line)
                line = ch
                if len(out) >= max_lines:
                    truncated = True
                    break
            else:
                line = trial
        if truncated and len(out) >= max_lines:
            break
        if line:
            out.append(line)
    if len(out) > max_lines:
        out = out[:max_lines]
        truncated = True
    if truncated and out:
        last = out[-1]
        while last and text_width(last + "…", font) > max_width:
            last = last[:-1]
        out[-1] = last + "…"
    if len(_WRAP_CACHE) > 120:
        _WRAP_CACHE.clear()
    _WRAP_CACHE[key] = out
    return out


def _inside(rect, x, y):
    rx, ry, rw, rh = rect
    return rx <= x < rx + rw and ry <= y < ry + rh


# ---------------------------------------------------------------------------
# 应用主体
# ---------------------------------------------------------------------------
class BridgeApp:
    def __init__(self):
        self.client = AgentClient()
        self.voice = VoiceEngine()
        self.agent_ok = None  # None 检测中 / True / False
        self.agent_info = {}
        self.ui_status = {}
        self.mode = "hub"  # hub：电脑中继；direct：同网直连
        self.hub_online = None  # 中间状态灯：直连模式下表示链路状态
        self.peer_online = None
        self.device_id = "-"
        self.peer_id = "b"
        self.message_title = "准备就绪"
        self.message_body = "点击右侧按钮，或按住麦克风说：“拍张照片”"
        self.voice_text = ""
        self.busy_kind = None  # None / boot / call / asr
        self.busy_label = ""
        self.busy_since = 0.0
        self.recording = False
        self.record_started = 0.0
        self.pcm = bytearray()
        self.stop = False
        self.last_action = None
        self.ai_history = []
        self.ai_auto_rounds = 2
        self.pending_exit_until = 0.0
        self.led_on = False  # 对端补光灯当前状态（单键切换用）
        self.preview_path = None
        self.preview_image = None
        self.preview_caption = ""
        self.recorder = None
        self.audio_error = ""
        self.ai_isp_old = "1"
        self.ai_isp_changed = False
        self.results = queue.Queue()
        self.boot_done = False
        self.busy_claimed = False
        self.audio_volume_warned = False
        self.next_app = None

    # ---- busy 占用标记 ----
    def claim_busy(self):
        try:
            BUSY_PATH.parent.mkdir(parents=True, exist_ok=True)
            with BUSY_PATH.open("x", encoding="utf-8") as handle:
                handle.write(str(os.getpid()))
            self.busy_claimed = True
        except FileExistsError:
            raise AppError("设备忙，请先退出正在运行的其他应用再打开设备桥。") from None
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

    # ---- 状态与工作线程 ----
    def set_message(self, title, body=""):
        self.message_title = str(title)
        self.message_body = str(body)

    def _peer_from_ui(self, ui):
        peers = (ui or {}).get("peers") or []
        if peers:
            return str(peers[0])
        return self.peer_id or "b"

    def _start_worker(self, target, *args):
        threading.Thread(target=target, args=args, daemon=True).start()

    def _worker_refresh(self, silent):
        try:
            info = self.client.ensure_agent()
            ui = self.client.ui_status() or {}
            peer = self._peer_from_ui(ui)
            try:
                payload, elapsed = self.client.call_peer(peer, "ping", {"message": "ui_refresh"})
                self.results.put(("refresh_done", info, ui, peer, "ok", payload, elapsed, silent))
            except HarnessError as exc:
                self.results.put(("refresh_done", info, ui, peer, "error", exc, None, silent))
        except AppError as exc:
            self.results.put(("refresh_fail", str(exc), silent))
        except Exception as exc:  # noqa: BLE001
            self.results.put(("refresh_fail", f"{type(exc).__name__}: {exc}", silent))

    def _worker_call(self, action, source, text):
        try:
            info = self.client.ensure_agent()
            ui = self.client.ui_status() or {}
            self.results.put(("agent_status", info, ui))
            peer = self._peer_from_ui(ui)
            call_args = dict(action["args"])
            if action["kind"] == "ai_chat":
                call_args["history"] = list(self.ai_history[-8:])
            payload, elapsed = self.client.call_peer(peer, action["tool"], call_args)
            preview_path = None
            if action["kind"] == "capture" and isinstance(payload, dict):
                encoded = payload.get("image_base64")
                if isinstance(encoded, str) and encoded:
                    try:
                        jpg = base64.b64decode(encoded, validate=True)
                        if jpg[:2] == b"\xff\xd8" and jpg[-2:] == b"\xff\xd9" and len(jpg) <= 4 * 1024 * 1024:
                            STATE_DIR.mkdir(parents=True, exist_ok=True)
                            temp_path = STATE_DIR / "preview.tmp"
                            temp_path.write_bytes(jpg)
                            os.replace(temp_path, PREVIEW_PATH)
                            preview_path = str(PREVIEW_PATH)
                    except Exception as exc:  # noqa: BLE001
                        print(f"[capture] preview decode failed: {type(exc).__name__}: {exc}")
            self.results.put(("action_ok", action, payload, elapsed, source, peer, preview_path))
        except HarnessError as exc:
            self.results.put(("action_harness_error", action, exc, source))
        except AppError as exc:
            self.results.put(("action_fail", action, str(exc), source))
        except Exception as exc:  # noqa: BLE001
            self.results.put(("action_fail", action, f"{type(exc).__name__}: {exc}", source))

    def _worker_ai_auto(self, source):
        """让本端 AI 与对端 AI 交替对话若干轮，消息经 DeviceBridge 直连发送。"""
        try:
            info = self.client.ensure_agent()
            ui = self.client.ui_status() or {}
            self.results.put(("agent_status", info, ui))
            peer = self._peer_from_ui(ui)
            rounds = max(1, min(int(self.ai_auto_rounds), 4))
            local_history = []
            peer_history = []
            last_peer_text = ""
            for round_idx in range(1, rounds + 1):
                self.results.put(
                    (
                        "ai_progress",
                        f"AI 互聊 {round_idx}/{rounds} · 本端思考",
                        "正在生成本端 AI 要对对端说的话…",
                    )
                )
                if round_idx == 1:
                    prompt = "请主动向对端设备的 AI 助手打个招呼，并提出一个轻松的话题开始对话。只输出你要对对方说的话，简短自然，不超过40字。"
                else:
                    prompt = "请简短回应对方刚才的话，并继续对话。只输出你要对对方说的话，简短自然，不超过40字。"
                try:
                    local_payload = self.client.local_ai_chat(prompt, history=local_history)
                except HarnessError as exc:
                    raise local_ai_error(exc) from None
                local_text = " ".join(str((local_payload or {}).get("reply") or "").split())
                if not local_text:
                    raise AppError("本端 AI 返回空内容，请重试。")
                local_text = local_text[:200]
                self.results.put(("ai_progress", f"AI 互聊 {round_idx}/{rounds} · 本端 AI", local_text))
                try:
                    peer_payload, _elapsed = self.client.call_peer(
                        peer, "ai.chat", {"message": local_text, "history": peer_history}
                    )
                except HarnessError as exc:
                    self.results.put(
                        ("action_harness_error", {"kind": "ai_auto", "label": "AI 互聊"}, exc, source)
                    )
                    return
                if isinstance(peer_payload, dict):
                    peer_text = " ".join(str(peer_payload.get("reply") or "").split())
                else:
                    peer_text = " ".join(str(peer_payload or "").split())
                if not peer_text:
                    raise AppError("对端 AI 返回空内容，请重试。")
                peer_text = peer_text[:200]
                self.results.put(("ai_progress", f"AI 互聊 {round_idx}/{rounds} · 对端 AI", peer_text))
                local_history.extend(
                    [
                        {"role": "assistant", "content": local_text},
                        {"role": "user", "content": peer_text},
                    ]
                )
                peer_history.extend(
                    [
                        {"role": "user", "content": local_text},
                        {"role": "assistant", "content": peer_text},
                    ]
                )
                local_history = local_history[-8:]
                peer_history = peer_history[-8:]
                last_peer_text = peer_text
            self.results.put(("ai_auto_done", peer, rounds, last_peer_text))
        except AppError as exc:
            self.results.put(("action_fail", {"kind": "ai_auto", "label": "AI 互聊"}, str(exc), source))
        except Exception as exc:  # noqa: BLE001
            self.results.put(
                ("action_fail", {"kind": "ai_auto", "label": "AI 互聊"}, f"{type(exc).__name__}: {exc}", source)
            )

    def _worker_asr(self, pcm):
        try:
            text = self.voice.transcribe(pcm)
            self.results.put(("asr_done", text, None))
        except AppError as exc:
            self.results.put(("asr_done", None, str(exc)))
        except Exception as exc:  # noqa: BLE001
            self.results.put(("asr_done", None, f"{type(exc).__name__}: {exc}"))

    def _apply_agent_status(self, info, ui):
        self.agent_ok = True
        self.agent_info = info or {}
        ui = ui or {}
        self.ui_status = ui
        self.mode = str(ui.get("mode") or self.agent_info.get("mode") or "hub").lower()
        device = ui.get("device_id") or self.agent_info.get("device_id")
        if device:
            self.device_id = str(device)
        if ui.get("peers"):
            self.peer_id = str(ui["peers"][0])
        if self.mode == "direct":
            if "link_online" in ui:
                self.hub_online = bool(ui.get("link_online"))
            elif "hub_online" in ui:
                self.hub_online = bool(ui.get("hub_online"))
        elif "hub_online" in ui:
            self.hub_online = bool(ui.get("hub_online"))

    def _apply_preview(self, action, payload, peer, preview_path):
        if action["kind"] != "capture":
            return
        if preview_path:
            self.preview_path = preview_path
            self.preview_image = None
            stamp = time.strftime("%H:%M:%S")
            self.preview_caption = f"对端 {peer} · {stamp}"
        else:
            self.preview_caption = f"对端 {peer} · 无预览"

    def _handle_refresh_done(self, info, ui, peer, kind, data, elapsed, silent):
        self._apply_agent_status(info, ui)
        self.boot_done = True
        if kind == "ok":
            self.peer_online = True
            if self.mode == "direct":
                self.hub_online = True
                if silent:
                    self.set_message("直连正常", "点按钮或按住麦克风说话，就能控制对端。")
                else:
                    self.set_message("状态已刷新", f"本机 {self.device_id} 在线 · 链路正常 · 对端 {peer} 在线")
            elif silent:
                self.set_message("连接正常", "点按钮或按住麦克风说话，就能控制对端。")
            else:
                self.set_message("状态已刷新", f"本机 {self.device_id} 在线 · 中继 PC 在线 · 对端 {peer} 在线")
        else:
            code, _ = parse_harness_error(getattr(data, "raw", data))
            if code in ("unavailable", "timeout"):
                self.peer_online = False
                if self.mode == "direct":
                    self.hub_online = False
            title, body = format_error_text(data, mode=self.mode)
            if self.mode == "direct":
                if self.hub_online is False:
                    title = "直连链路未连通"
                    body = "请确认两块板连接同一个 Wi-Fi/热点，且对端已打开过设备桥（Agent 在线）。"
            elif self.hub_online is False:
                title = "电脑中继未启动"
                body = "请在电脑运行 dbridge up，等待几秒后再点刷新。"
            self.set_message(title, body)

    def _handle_text_command(self, text):
        ai_message = parse_ai_message(text)
        if ai_message is not None:
            if not ai_message:
                self.set_message("要问对端 AI 什么？", "按住麦克风说：问对端AI：你好。也可点「AI互聊」。")
                return
            self.start_action("ai_chat", source="voice", text=text, message=ai_message)
            return
        kind = parse_command(text)
        if kind == "open_pet":
            self.set_message("正在打开松果灵宠", "释放麦克风与显示资源后切换到松果灵宠。")
            self.next_app = "pineapet"
            self.stop = True
            return
        if kind == "unknown":
            self.set_message("没听懂这条指令", "可以说：测试、拍照、开灯、刷新，或问对端AI：你好。")
            return
        if kind == "exit":
            now = time.monotonic()
            if now < self.pending_exit_until:
                self.set_message("正在退出", "已确认，马上关闭设备桥。")
                self.stop = True
            else:
                self.pending_exit_until = now + 7.0
                self.set_message("确认退出吗？", "7 秒内再说一次“退出”，或点右侧退出按钮。")
            return
        if kind == "repeat":
            if not self.last_action:
                self.set_message("没有可重复的操作", "先点一个按钮或说一条指令。")
                return
            action = dict(self.last_action)
            self.start_action(
                action["kind"],
                source="repeat",
                text=text,
                remember=False,
                message=action.get("message"),
            )
            return
        self.start_action(kind, source="voice", text=text)

    def advance(self):
        while True:
            try:
                item = self.results.get_nowait()
            except queue.Empty:
                break
            tag = item[0]
            if tag == "agent_status":
                _, info, ui = item
                self._apply_agent_status(info, ui)
            elif tag == "refresh_done":
                _, info, ui, peer, kind, data, elapsed, silent = item
                self._handle_refresh_done(info, ui, peer, kind, data, elapsed, silent)
                if self.busy_kind == "boot" or not silent:
                    self.busy_kind = None
            elif tag == "refresh_fail":
                _, message, silent = item
                self.boot_done = True
                self.agent_ok = False
                self.busy_kind = None if (self.busy_kind == "boot" or not silent) else self.busy_kind
                self.set_message("本机服务未就绪", message)
            elif tag == "action_ok":
                _, action, payload, elapsed, source, peer, preview_path = item
                self.busy_kind = None
                if action["kind"] in ("ping", "info", "led_on", "led_off", "capture", "ai_chat"):
                    self.peer_online = True
                    if self.mode == "direct":
                        self.hub_online = True
                if action["kind"] == "ai_chat":
                    user_message = str(action["args"].get("message") or "")
                    reply = payload.get("reply") if isinstance(payload, dict) else str(payload)
                    self.ai_history.extend(
                        [
                            {"role": "user", "content": user_message[:2000]},
                            {"role": "assistant", "content": str(reply or "")[:2000]},
                        ]
                    )
                    self.ai_history = self.ai_history[-8:]
                title, body = format_payload(action["kind"], payload, peer=peer, elapsed_ms=elapsed)
                if action["kind"] in ("led_on", "led_off"):
                    if isinstance(payload, dict) and "on" in payload:
                        self.led_on = bool(payload.get("on"))
                    else:
                        self.led_on = action["kind"] == "led_on"
                self._apply_preview(action, payload, peer, preview_path)
                self.set_message(title, body)
            elif tag == "ai_progress":
                _, title, body = item
                self.set_message(title, body)
            elif tag == "ai_auto_done":
                _, peer, rounds, last_peer = item
                self.busy_kind = None
                self.peer_online = True
                if self.mode == "direct":
                    self.hub_online = True
                self.set_message(f"AI 互聊完成 · {rounds} 轮", last_peer or "两个 AI 助手已完成对话。")
            elif tag == "action_harness_error":
                _, action, exc, source = item
                self.busy_kind = None
                code, _ = parse_harness_error(exc.raw)
                if action["kind"] in ("led_on", "led_off"):
                    self.led_on = action["kind"] == "led_off"  # 回滚乐观切换
                if code in ("unavailable", "timeout"):
                    self.peer_online = False
                    if self.mode == "direct":
                        self.hub_online = False
                title, body = format_error_text(exc, mode=self.mode)
                self.set_message(title, body)
            elif tag == "action_fail":
                _, action, message, source = item
                self.busy_kind = None
                if action["kind"] in ("led_on", "led_off"):
                    self.led_on = action["kind"] == "led_off"
                if "Agent" in message or "部署" in message:
                    self.agent_ok = False
                title = "本端 AI 不可用" if str(message).startswith("本端 AI") else "无法执行"
                self.set_message(title, message)
            elif tag == "asr_done":
                _, text, err = item
                self.busy_kind = None
                if err:
                    self.set_message("语音识别不可用", err)
                elif not text:
                    self.voice_text = ""
                    self.set_message("没听清", "请靠近麦克风，按住说完后再松开。")
                else:
                    clean = " ".join(str(text).split())
                    self.voice_text = clean[:24]
                    self._handle_text_command(clean)

    # ---- 动作入口 ----
    def start_action(self, kind, source="button", text="", remember=True, message=None):
        if kind == "open_pet":
            self.next_app = "pineapet"
            self.stop = True
            return
        if self.busy_kind is not None or self.recording:
            return
        if source == "button":
            self.voice_text = ""
        elif source == "voice" and text:
            self.voice_text = " ".join(str(text).split())[:24]
        if kind == "refresh":
            if remember:
                self.last_action = {"kind": "refresh", "tool": None, "args": {}, "label": ACTION_LABELS["refresh"]}
            self.busy_kind = "call"
            self.busy_label = "正在刷新状态"
            self.busy_since = time.monotonic()
            self._start_worker(self._worker_refresh, False)
            return
        if kind == "ai_auto":
            action = {"kind": "ai_auto", "tool": None, "args": {}, "label": ACTION_LABELS["ai_auto"]}
            if remember:
                self.last_action = action
            self.busy_kind = "ai_auto"
            self.busy_label = "AI 互聊进行中"
            self.busy_since = time.monotonic()
            self.set_message("AI 互聊准备中", "正在准备两个 AI 助手对话…")
            self._start_worker(self._worker_ai_auto, source)
            return
        if kind == "ai_chat":
            prompt = " ".join(str(message or "").split()).strip()[:300]
            if not prompt:
                self.set_message("要问对端 AI 什么？", "按住麦克风说：问对端AI：你好。")
                return
            action = {
                "kind": "ai_chat",
                "tool": "ai.chat",
                "args": {"message": prompt},
                "message": prompt,
                "label": ACTION_LABELS["ai_chat"],
            }
            if remember:
                self.last_action = action
            self.busy_kind = "call"
            self.busy_label = "正在问对端 AI"
            self.busy_since = time.monotonic()
            self._start_worker(self._worker_call, action, source, text)
            return
        if kind == "led_toggle":
            kind = "led_off" if self.led_on else "led_on"
            self.led_on = (kind == "led_on")
        action = build_action(kind)
        if action is None:
            return
        if remember:
            self.last_action = action
        self.busy_kind = "call"
        self.busy_label = f"正在{action['label']}"
        self.busy_since = time.monotonic()
        self._start_worker(self._worker_call, action, source, text)

    # ---- 录音 ----
    def start_recording(self):
        if self.busy_kind is not None or self.recording:
            return
        if self.voice.state == "loading":
            self.set_message("语音模型加载中", f"本地语音模型还需约 {max(1, 20 - self.voice.loading_seconds())} 秒，可先用右侧按钮。")
            return
        if self.voice.state == "error":
            self.set_message("语音不可用", (self.voice.error or "语音模型未就绪") + "，请使用右侧按钮控制。")
            return
        if self.voice.state != "ready":
            self.set_message("语音尚未就绪", "请稍后再试，或使用右侧按钮控制。")
            return
        if self.recorder is None:
            self.set_message("麦克风不可用", (self.audio_error or "音频输入初始化失败") + "，请使用右侧按钮。")
            return
        try:
            self.recorder.reset(True)
        except Exception as exc:  # noqa: BLE001
            self.set_message("录音启动失败", f"{type(exc).__name__}: {exc}"[:80])
            return
        self.recording = True
        self.record_started = time.monotonic()
        self.pcm = bytearray()
        print("[voice] recording started")

    def record_step(self):
        if not self.recording:
            return
        if time.monotonic() - self.record_started >= MAX_RECORD_SECONDS:
            self.finish_recording()
            return
        if self.recorder is None:
            self.recording = False
            return
        try:
            raw = self.recorder.record(40)
        except Exception as exc:  # noqa: BLE001
            self.recording = False
            self.set_message("录音失败", f"{type(exc).__name__}: {exc}"[:80])
            return
        if raw:
            self.pcm.extend(bytes(raw))

    def finish_recording(self):
        if not self.recording:
            return
        self.recording = False
        pcm = bytes(self.pcm)
        self.pcm = bytearray()
        duration = len(pcm) / float(SAMPLE_RATE * 2)
        print(f"[voice] recording stopped, {duration:.2f}s, {len(pcm)} bytes")
        if duration < MIN_RECORD_SECONDS:
            self.set_message("说话时间太短", "按住麦克风，说完一句再松开。")
            return
        self.busy_kind = "asr"
        self.busy_label = "正在识别语音"
        self.busy_since = time.monotonic()
        self._start_worker(self._worker_asr, pcm)

    # ---- 触摸 ----
    def handle_touch(self, x, y, down, prev_down):
        if down and not prev_down:
            if _inside(EXIT_RECT, x, y):
                self.stop = True
                return
            if _inside(PET_BTN_RECT, x, y):
                self.next_app = "pineapet"
                self.stop = True
                return
            if _inside(MIC_RECT, x, y):
                self.start_recording()
                return
            if self.recording:
                return
            if self.busy_kind is None:
                for kind, _label, _hint, rect in ACTION_BUTTONS:
                    if _inside(rect, x, y):
                        self.start_action(kind, source="button")
                        return
        if self.recording and not down:
            self.finish_recording()

    # ---- 绘制 ----
    def _ensure_preview_loaded(self):
        if self.preview_path and self.preview_image is None:
            try:
                loaded = image.load(str(self.preview_path))
                if loaded is not None:
                    self.preview_image = loaded
            except Exception:
                self.preview_image = None

    def _draw_header(self, dst, pal):
        draw_text(dst, 20, 8, "设备桥", pal["text"], "db24")
        draw_text(dst, 104, 15, "DeviceBridge", pal["accent"], "db16")
        draw_text(dst, 20, 44, "MaixCAM2 · 自然语言同步互调", pal["muted"], "db12")
        dst.draw_line(16, 66, 624, 66, pal["border"], 1)

        # 松果灵宠入口（顶部空位 x=206~298，不遮挡右侧状态胶囊）
        px, py, pw, ph = PET_BTN_RECT
        draw_card(dst, px, py, pw, ph, 15, pal["surface_hi"], pal["amber"], pal)
        dst.draw_circle(px + 15, py + 16, 6, pal["amber"], -1)
        dst.draw_line(px + 15, py + 9, px + 15, py + 6, pal["green"], 2)
        draw_text(dst, px + 27, py + 8, "宠物", pal["amber"], "db14")

        def state_color(value):
            if value is True:
                return pal["green"]
            if value is False:
                return pal["red"]
            return pal["amber"]

        device_label = str(self.device_id or "-")[:2].upper()
        peer_label = str(self.peer_id or "?").upper()
        middle_label = "链路" if self.mode == "direct" else "中继 PC"
        pills = [
            (306, f"本机 {device_label}", state_color(self.agent_ok)),
            (412, middle_label, state_color(self.hub_online)),
            (518, f"对端 {peer_label}", state_color(self.peer_online)),
        ]
        for px, label, col in pills:
            draw_card(dst, px, 18, 100, 30, 15, pal["surface"], pal["border"], pal)
            dst.draw_circle(px + 13, 33, 4, col, -1)
            draw_text(dst, px + 23, 24, label, pal["text"], "db14")

    def _draw_preview(self, dst, pal):
        bx, by, bw, bh = PREVIEW_BOX
        round_rect(dst, bx, by, bw, bh, 10, pal["panel_dark"])
        dst.draw_rect(bx, by, bw, bh, pal["border"], 1)
        draw_text(dst, 28, 84, "对端画面", pal["text"], "db16")
        caption = self.preview_caption or f"对端 {self.peer_id} · 画面预览"
        draw_right(dst, PREVIEW_CARD_RECT[0] + PREVIEW_CARD_RECT[2] - 10, 86, caption, pal["muted"], "db12")
        self._ensure_preview_loaded()
        box_x, box_y, box_w, box_h = bx + 4, by + 4, bw - 8, bh - 8
        drawn = False
        if self.preview_image is not None:
            try:
                sw = int(self.preview_image.width())
                sh = int(self.preview_image.height())
                if sw > 0 and sh > 0:
                    scale = min(box_w / float(sw), box_h / float(sh))
                    tw = max(1, int(sw * scale))
                    th = max(1, int(sh * scale))
                    resized = self.preview_image if (tw == sw and th == sh) else self.preview_image.resize(tw, th)
                    if resized is not None:
                        dst.draw_image(box_x + (box_w - tw) // 2, box_y + (box_h - th) // 2, resized)
                        drawn = True
            except Exception as exc:  # noqa: BLE001
                print(f"[preview] draw failed: {type(exc).__name__}: {exc}")
        if not drawn:
            cx, cy = bx + bw // 2, by + bh // 2 - 16
            round_rect(dst, cx - 30, cy - 14, 60, 40, 9, pal["surface_hi"])
            round_rect(dst, cx - 14, cy - 22, 28, 12, 5, pal["surface_hi"])
            dst.draw_circle(cx, cy + 6, 13, pal["accent2"], -1)
            dst.draw_circle(cx, cy + 6, 7, pal["panel_dark"], -1)
            dst.draw_circle(cx + 5, cy + 1, 2, pal["white"], -1)
            draw_center(dst, cx, cy + 40, "还没有画面", pal["text"], "db16")
            draw_center(dst, cx, cy + 64, "点「拍照」或说“拍张照片”", pal["muted"], "db12")

    def _draw_result(self, dst, pal):
        rx, ry, rw, rh = RESULT_CARD_RECT
        draw_card(dst, rx, ry, rw, rh, 12, pal["panel_dark"], pal["border_soft"], pal)
        dst.draw_rect(rx + 12, ry + 12, 3, 14, pal["accent"], -1)
        draw_text(dst, rx + 22, ry + 10, "最近操作", pal["muted"], "db14")
        now = time.monotonic()
        if self.busy_kind == "ai_auto":
            title = self.message_title
            body = self.message_body
        elif self.busy_kind is not None:
            dots = "." * (1 + int((now - self.busy_since) * 2.5) % 3)
            title = self.busy_label + dots
            body = "正在同步调用对端设备，请稍候。"
        elif self.recording:
            elapsed = max(0.0, now - self.record_started)
            title = "正在聆听…"
            body = f"已录 {elapsed:.1f} 秒，说完松开即可识别。"
        else:
            title = self.message_title
            body = self.message_body
        title_lines = wrap_lines(title, "db20", rw - 40, 1)
        draw_text(dst, rx + 22, ry + 30, title_lines[0] if title_lines else "", pal["text"], "db20")
        lines = wrap_lines(body, "db14", rw - 44, 3)
        y = ry + 58
        for line in lines:
            draw_text(dst, rx + 22, y, line, pal["muted"], "db14")
            y += 19

    def _draw_voice_card(self, dst, pal, now):
        mx, my, mw, mh = MIC_RECT
        border = pal["accent"] if self.recording else pal["border"]
        draw_card(dst, mx, my, mw, mh, 14, pal["surface"], border, pal)
        state = self.voice.state
        cx, cy = mx + 34, my + mh // 2
        tx = mx + 66
        if self.recording:
            pulse = 3 + int((1 + (now * 5) % 1.0) * 2)
            dst.draw_circle(cx, cy, 22 + pulse, pal["red"], 2)
            dst.draw_circle(cx, cy, 22, pal["red"], -1)
            self._draw_mic_glyph(dst, cx, cy, pal["mic_dark"])
            draw_text(dst, tx, my + 14, "正在聆听…", pal["text"], "db16")
            elapsed = max(0.0, now - self.record_started)
            draw_text(dst, tx, my + 38, f"{elapsed:.1f}s 松开结束", pal["muted"], "db12")
        elif state == "ready":
            dst.draw_circle(cx, cy, 22, pal["accent"], -1)
            self._draw_mic_glyph(dst, cx, cy, pal["mic_dark"])
            draw_text(dst, tx, my + 14, "按住说话", pal["text"], "db16")
            draw_text(dst, tx, my + 38, "本地离线识别", pal["muted"], "db12")
        elif state == "loading":
            dst.draw_circle(cx, cy, 22, pal["surface_hi"], -1)
            dst.draw_circle(cx, cy, 22, pal["amber"], 2)
            self._draw_mic_glyph(dst, cx, cy, pal["amber"])
            draw_text(dst, tx, my + 14, "语音加载中", pal["text"], "db16")
            draw_text(dst, tx, my + 38, f"约 {self.voice.loading_seconds()} 秒", pal["muted"], "db12")
            progress = min(1.0, self.voice.loading_seconds() / 22.0)
            dst.draw_rect(mx + 14, my + mh - 8, mw - 28, 3, pal["panel_dark"], -1)
            if progress > 0:
                dst.draw_rect(mx + 14, my + mh - 8, max(2, int((mw - 28) * progress)), 3, pal["accent"], -1)
        elif state == "error":
            dst.draw_circle(cx, cy, 22, pal["surface_hi"], -1)
            dst.draw_circle(cx, cy, 22, pal["red"], 2)
            self._draw_mic_glyph(dst, cx, cy, pal["red"])
            draw_text(dst, tx, my + 14, "语音不可用", pal["red"], "db16")
            draw_text(dst, tx, my + 38, "请用右侧按钮", pal["muted"], "db12")
        else:
            dst.draw_circle(cx, cy, 22, pal["surface_hi"], -1)
            self._draw_mic_glyph(dst, cx, cy, pal["muted"])
            draw_text(dst, tx, my + 14, "语音未启动", pal["text"], "db16")
            draw_text(dst, tx, my + 38, "请用右侧按钮", pal["muted"], "db12")
        transcript = self.voice_text.strip()
        if transcript:
            line = "你说：" + transcript
            while text_width(line, "db12") > mw - 28 and len(transcript) > 1:
                transcript = transcript[:-1]
                line = "你说：" + transcript + "…"
            draw_text(dst, mx + 14, my + mh - 26, line, pal["accent"], "db12")
        else:
            draw_text(dst, mx + 14, my + mh - 26, "你说：（点按钮或说话）", pal["dim"], "db12")

    @staticmethod
    def _draw_mic_glyph(dst, cx, cy, color):
        round_rect(dst, cx - 6, cy - 14, 12, 21, 6, color)
        dst.draw_line(cx, cy + 7, cx, cy + 14, color, 2)
        dst.draw_line(cx - 8, cy + 14, cx + 8, cy + 14, color, 2)

    def _draw_actions(self, dst, pal):
        disabled = self.busy_kind is not None or self.recording
        for kind, title, hint, rect in ACTION_BUTTONS:
            x, y, w, h = rect
            if kind == "ai_auto":
                border = pal["accent"] if not disabled else pal["border"]
                fill = pal["surface_hi"] if not disabled else pal["panel_dark"]
                draw_card(dst, x, y, w, h, 12, fill, border, pal)
                text_col = pal["text"] if not disabled else pal["muted"]
                draw_text(dst, x + 16, y + 6, title, text_col, "db24")
                draw_text(dst, x + 16, y + 38, hint + " · 自动多轮", pal["muted"] if not disabled else pal["dim"], "db12")
                if not disabled:
                    draw_text(dst, x + w - 26, y + 14, "›", pal["accent"], "db24")
                continue
            if kind == "led_toggle":
                on = bool(self.led_on)
                border = pal["amber"] if (on and not disabled) else pal["border"]
                fill = pal["surface"] if not disabled else pal["panel_dark"]
                draw_card(dst, x, y, w, h, 11, fill, border, pal)
                dot_col = pal["amber"] if on else pal["dim"]
                dst.draw_circle(x + 18, y + h // 2, 6, dot_col, -1)
                draw_text(dst, x + 32, y + 11, title, pal["text"] if not disabled else pal["muted"], "db20")
                sub = ("已打开 · 点按关闭" if on else "已关闭 · 点按打开") if not disabled else "请稍候"
                draw_right(dst, x + w - 12, y + h // 2 - 7, sub, pal["amber"] if on else pal["muted"], "db12")
                continue
            if not disabled and kind == "capture":
                border = pal["accent2"]
            else:
                border = pal["border"]
            fill = pal["surface"] if not disabled else pal["panel_dark"]
            draw_card(dst, x, y, w, h, 10, fill, border, pal)
            text_col = pal["text"] if not disabled else pal["muted"]
            hint_col = pal["muted"] if not disabled else pal["dim"]
            draw_text(dst, x + 12, y + 5, title, text_col, "db20")
            draw_text(dst, x + 12, y + 33, hint, hint_col, "db12")

        ex, ey, ew, eh = EXIT_RECT
        draw_card(dst, ex, ey, ew, eh, 10, pal["surface"], pal["border_soft"], pal)
        draw_center(dst, ex + ew // 2, ey + 11, "退出应用", pal["red"], "db16")

    def render(self, dst):
        if not _FONTS_LOADED:
            load_fonts()
        pal = palette()
        now = time.monotonic()
        dst.draw_rect(0, 0, SCREEN_W, SCREEN_H, pal["bg"], -1)
        self._draw_header(dst, pal)
        draw_card(dst, *PREVIEW_CARD_RECT, 14, pal["surface"], pal["border"], pal)
        self._draw_preview(dst, pal)
        self._draw_result(dst, pal)
        self._draw_voice_card(dst, pal, now)
        self._draw_actions(dst, pal)
        return dst

    # ---- 主循环 ----
    def run(self):
        global _FONTS_LOADED
        load_fonts()
        touch = None
        screen = None
        recorder = None
        try:
            self.claim_busy()
            screen = display.Display()
            touch = touchscreen.TouchScreen()
            width, height = screen.width(), screen.height()
            if (width, height) != (SCREEN_W, SCREEN_H):
                raise AppError(f"需要 {SCREEN_W}×{SCREEN_H} 横屏，当前 {width}×{height}。")
            try:
                recorder = audio.Recorder(sample_rate=SAMPLE_RATE, channel=1)
                recorder.volume(100)
                recorder.reset(True)
                self.recorder = recorder
            except Exception as exc:  # noqa: BLE001
                self.audio_error = f"{type(exc).__name__}: {exc}"[:60]
                self.recorder = None
                print(f"[audio] init failed: {type(exc).__name__}: {exc}")

            try:
                old_ai = app.get_sys_config_kv("npu", "ai_isp", "1")
                self.ai_isp_old = str(old_ai if old_ai is not None else "1")
                if int(self.ai_isp_old or "0") != 0:
                    app.set_sys_config_kv("npu", "ai_isp", "0")
                    self.ai_isp_changed = True
            except Exception as exc:  # noqa: BLE001
                print(f"[voice] ai_isp config failed: {type(exc).__name__}: {exc}")

            if self.recorder is None:
                self.voice.state = "error"
                self.voice.error = self.audio_error or "麦克风初始化失败"
            else:
                self.voice.start()

            print(f"[app] DeviceBridge app started, screen={width}x{height}, ai_isp_changed={self.ai_isp_changed}")
            self.busy_kind = "boot"
            self.busy_label = "正在连接设备"
            self.busy_since = time.monotonic()
            self._start_worker(self._worker_refresh, True)

            canvas = image.Image(SCREEN_W, SCREEN_H, image.Format.FMT_RGB888)
            prev_down = False
            while not app.need_exit() and not self.stop:
                self.advance()
                if self.recording:
                    self.record_step()
                x, y, down = touch.read()
                down = bool(down)
                self.handle_touch(int(x), int(y), down, prev_down)
                prev_down = down
                if self.stop:
                    break
                self.render(canvas)
                screen.show(canvas)
                time.sleep(0.02)
        finally:
            self.recording = False
            with contextlib.suppress(Exception):
                self.voice.stop()
            if self.ai_isp_changed:
                with contextlib.suppress(Exception):
                    app.set_sys_config_kv("npu", "ai_isp", self.ai_isp_old)
            if recorder is not None:
                with contextlib.suppress(Exception):
                    recorder.finish()
            if touch is not None:
                with contextlib.suppress(Exception):
                    touch.close()
            if screen is not None:
                with contextlib.suppress(Exception):
                    screen.close()
            self.release_busy()
            print("[app] DeviceBridge app exited")

        # 所有硬件资源释放完成后，再通过启动器切换到松果灵宠
        if self.next_app:
            target = self.next_app
            self.next_app = None
            with contextlib.suppress(Exception):
                print(f"[app] switching to app: {target}", flush=True)
                app.switch_app(str(target))


def _sigterm(_signum, _frame):
    raise SystemExit(143)


def main():
    if threading.current_thread() is threading.main_thread():
        with contextlib.suppress(Exception):
            signal.signal(signal.SIGTERM, _sigterm)
    try:
        BridgeApp().run()
    except AppError as exc:
        print(f"[app] {exc}", flush=True)
        raise SystemExit(2) from None
    except Exception as exc:  # noqa: BLE001
        print(f"[app] unexpected error: {type(exc).__name__}: {exc}", flush=True)
        raise SystemExit(1) from None


if __name__ == "__main__":
    main()