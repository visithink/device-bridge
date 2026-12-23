"""板端 / 电脑本地工具实现，以及进程内调用上下文。

MaixPy 相关模块只在工具真正被调用时导入，电脑上无 maix 时自动使用模拟结果。
"""
from __future__ import annotations

import base64
import contextlib
import hashlib
import importlib.util
import json
import os
import platform
import socket
import tempfile
import threading
import time
import urllib.error
import urllib.request
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterator

from .common import BridgeError, http_request, validate_args

_ctx = threading.local()
_led_lock = threading.Lock()
_sim_led = {"on": False}
_preloaded_maix: dict[str, Any] = {}
_lamp: Any = None

# 1x1 白 JPEG，仅用于电脑模拟；真机走 MaixPy 相机。
_SIM_JPEG_B64 = (
    "/9j/4AAQSkZJRgABAQAAAQABAAD/2wBDAAgGBgcGBQgHBwcJCQgKDBQNDAsLDBkSEw8UHRofHh0a"
    "HBwgJC4nICIsIxwcKDcpLDAxNDQ0Hyc5PTgyPC4zNDL/wAALCAABAAEBAREA/8QAFAABAAAAAAAA"
    "AAAAAAAAAAAACf/EABQQAQAAAAAAAAAAAAAAAAAAAAD/2gAIAQEAAD8AVN//2Q=="
)
_SIM_JPEG = base64.b64decode(_SIM_JPEG_B64)


@dataclass
class CallContext:
    """一次被调用请求的上下文；供 relay 工具向 Hub 或直连对端发起嵌套调用。"""

    device_id: str
    trace_id: str
    request_id: str
    caller: str
    chain: list[str]
    budget_ms: int
    hub_url: str
    token: str
    received_mono: float = field(default_factory=time.monotonic)
    forward: Callable[..., dict[str, Any]] | None = None
    agent: Any = None

    @property
    def depth(self) -> int:
        return len(self.chain)

    def remaining_ms(self) -> int:
        return int(self.budget_ms - (time.monotonic() - self.received_mono) * 1000)


def current_context() -> CallContext | None:
    return getattr(_ctx, "value", None)


@contextlib.contextmanager
def context_scope(value: CallContext | None) -> Iterator[None]:
    previous = getattr(_ctx, "value", None)
    _ctx.value = value
    try:
        yield
    finally:
        _ctx.value = previous


def _simulate() -> bool:
    return os.environ.get("DBRIDGE_SIMULATE") == "1"


def _maix_available() -> bool:
    try:
        return importlib.util.find_spec("maix") is not None
    except (ImportError, ValueError):
        return False


def preload_maix() -> None:
    """在主线程预导入 MaixPy 模块。

    MaixPy 的导入过程会注册进程级 signal，只能在主线程完成；Agent 用多线程
    HTTP 服务处理请求，如果等到工作线程里再 import 会报
    ``signal only works in main thread``。这里在服务启动前一次性导入并缓存。
    """
    if _simulate() or not _maix_available() or _preloaded_maix:
        return
    for name in ("maix", "maix.light", "maix.camera", "maix.image", "maix.gpio", "maix.pinmap", "maix.pwm", "maix.app"):
        try:
            _preloaded_maix[name] = importlib.import_module(name)
        except Exception:  # pragma: no cover - 仅真机
            pass


def _maix_module(name: str) -> Any:
    module = _preloaded_maix.get(name)
    if module is None:
        import importlib

        module = importlib.import_module(name)
        _preloaded_maix[name] = module
    return module


def _get_lamp() -> Any:
    """进程内复用同一个 Light 对象，避免 PWM 重复导出/卸载互相干扰。"""
    global _lamp
    if _lamp is None:
        light = _maix_module("maix.light")
        _lamp = light.Light()
    return _lamp


@dataclass
class ToolSpec:
    name: str
    description: str
    parameters: dict[str, Any]
    handler: Callable[[dict[str, Any], CallContext | None], Any]
    max_concurrency: int = 1
    foreground: bool = True
    background: bool = False

    def descriptor(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "description": self.description,
            "parameters": self.parameters,
            "max_concurrency": self.max_concurrency,
            "foreground": self.foreground,
            "background": self.background,
        }


def _meminfo() -> dict[str, int]:
    result: dict[str, int] = {}
    try:
        for line in Path("/proc/meminfo").read_text(encoding="utf-8").splitlines():
            if ":" not in line:
                continue
            key, raw = line.split(":", 1)
            parts = raw.strip().split()
            if parts:
                try:
                    result[key] = int(parts[0])
                except ValueError:
                    pass
    except OSError:
        pass
    return result


def _uptime_s() -> float | None:
    try:
        return float(Path("/proc/uptime").read_text(encoding="utf-8").split()[0])
    except (OSError, ValueError, IndexError):
        return None


def _temperature_c() -> float | None:
    for raw_path in ("/sys/class/thermal/thermal_zone0/temp", "/sys/class/thermal/thermal_zone1/temp"):
        try:
            return round(int(Path(raw_path).read_text(encoding="utf-8").strip()) / 1000.0, 1)
        except (OSError, ValueError):
            continue
    return None


def _tool_ping(args: dict[str, Any], ctx: CallContext | None) -> Any:
    return {
        "pong": True,
        "device": ctx.device_id if ctx else None,
        "echo": args.get("message", ""),
        "ts": round(time.time(), 3),
    }


def _tool_sys_info(args: dict[str, Any], ctx: CallContext | None) -> Any:
    mem = _meminfo()
    uptime = _uptime_s()
    return {
        "device": ctx.device_id if ctx else None,
        "hostname": socket.gethostname(),
        "machine": platform.machine(),
        "platform": platform.system(),
        "python": platform.python_version(),
        "pid": os.getpid(),
        "now": round(time.time(), 3),
        "uptime_s": round(uptime, 1) if uptime is not None else None,
        "mem_total_mb": round(mem["MemTotal"] / 1024.0, 1) if "MemTotal" in mem else None,
        "mem_available_mb": round(mem.get("MemAvailable", 0) / 1024.0, 1) if "MemAvailable" in mem else None,
        "temperature_c": _temperature_c(),
        "maixpy": _maix_available(),
        "simulated": _simulate() or not _maix_available(),
    }


@contextlib.contextmanager
def _busy_claim() -> Iterator[None]:
    """摄像头/模型占用期间登记 /maixapp/modelbest/run/busy，避免 OTA 中途升级。

    若已有其他进程占用 busy，标记不覆盖也不删除，只做 best-effort 登记。
    """
    path = Path("/maixapp/modelbest/run/busy")
    claimed = False
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644)
        try:
            os.write(fd, str(os.getpid()).encode("ascii"))
        finally:
            os.close(fd)
        claimed = True
    except OSError:
        claimed = False
    try:
        yield
    finally:
        if claimed:
            try:
                if path.read_text(encoding="utf-8").strip() == str(os.getpid()):
                    path.unlink()
            except OSError:
                pass


def _tool_led_set(args: dict[str, Any], ctx: CallContext | None) -> Any:
    on = bool(args["on"])
    if _simulate() or not _maix_available():
        with _led_lock:
            _sim_led["on"] = on
        return {"on": on, "simulated": True, "device": ctx.device_id if ctx else None}
    try:
        with _led_lock:
            lamp = _get_lamp()
            if on:
                lamp.on()
            else:
                lamp.off()
            state = bool(lamp.is_on())
        return {"on": state, "simulated": False, "device": ctx.device_id if ctx else None}
    except Exception as exc:  # pragma: no cover - 仅真机
        raise BridgeError("tool_error", f"led.set failed: {type(exc).__name__}: {exc}") from None


def _capture_dir() -> Path:
    if Path("/root").is_dir() and not _simulate():
        return Path("/root/devicebridge/captures")
    return Path(tempfile.gettempdir()) / "devicebridge" / "captures"


def _tool_camera_capture(args: dict[str, Any], ctx: CallContext | None) -> Any:
    width = int(args.get("width", 320))
    height = width * 3 // 4
    quality = int(args.get("quality", 70))
    inline = bool(args.get("inline", True))
    out_dir = _capture_dir()
    out_dir.mkdir(parents=True, exist_ok=True)
    stamp = int(time.time() * 1000)

    if _simulate() or not _maix_available():
        data = _SIM_JPEG
        path = out_dir / f"capture-{stamp}.jpg"
        path.write_bytes(data)
        result: dict[str, Any] = {
            "path": str(path),
            "width": 1,
            "height": 1,
            "requested_width": width,
            "requested_height": height,
            "bytes": len(data),
            "sha256": hashlib.sha256(data).hexdigest(),
            "mime": "image/jpeg",
            "simulated": True,
            "device": ctx.device_id if ctx else None,
        }
        if inline:
            result["image_base64"] = base64.b64encode(data).decode("ascii")
        return result

    try:  # pragma: no cover - 仅真机
        camera = _maix_module("maix.camera")
        image = _maix_module("maix.image")

        with _busy_claim():
            cam = None
            frame = None
            try:
                cam = camera.Camera(640, 480, image.Format.FMT_RGB888)
                deadline = time.monotonic() + 4.0
                while time.monotonic() < deadline:
                    item = cam.read(block=False)
                    if item is not None:
                        frame = item.copy()
                        break
                    time.sleep(0.05)
            finally:
                if cam is not None:
                    with contextlib.suppress(Exception):
                        cam.close()
        if frame is None:
            raise BridgeError("tool_error", "camera.capture: no frame received")
        resized = frame.resize(width, height)
        if resized is None:
            raise BridgeError("tool_error", "camera.capture: resize failed")
        jpg = bytes(resized.to_jpeg(quality).to_bytes())
        if not (jpg[:2] == b"\xff\xd8" and jpg[-2:] == b"\xff\xd9"):
            raise BridgeError("tool_error", "camera.capture: invalid JPEG data")
        path = out_dir / f"capture-{stamp}.jpg"
        path.write_bytes(jpg)
        result = {
            "path": str(path),
            "width": width,
            "height": height,
            "bytes": len(jpg),
            "sha256": hashlib.sha256(jpg).hexdigest(),
            "mime": "image/jpeg",
            "simulated": False,
            "device": ctx.device_id if ctx else None,
        }
        if inline:
            result["image_base64"] = base64.b64encode(jpg).decode("ascii")
        return result
    except BridgeError:
        raise
    except Exception as exc:  # pragma: no cover - 仅真机
        raise BridgeError("tool_error", f"camera.capture failed: {type(exc).__name__}: {exc}") from None


def _tool_sleep(args: dict[str, Any], ctx: CallContext | None) -> Any:
    ms = int(args["ms"])
    time.sleep(ms / 1000.0)
    return {"slept_ms": ms, "device": ctx.device_id if ctx else None}


def _read_ai_key(path_value: Any) -> str:
    """读取 AI 服务的 API Key 文件；只返回内存值，不写入日志或错误文本。"""
    path_text = str(path_value or "").strip()
    if not path_text:
        return ""
    path = Path(path_text)
    try:
        if path.is_symlink():
            raise BridgeError("ai_config", "AI Key 文件不能是符号链接，请重新运行 set-ai-key。")
        if not path.is_file():
            raise BridgeError(
                "ai_config",
                "未配置 AI 服务个人 API Key，请在电脑终端运行 dbridge set-ai-key --config ... --device a，或在板端「更多 → AI 设置」扫码配对。",
            )
        if os.name != "nt":
            mode = path.stat().st_mode & 0o777
            if mode & 0o077:
                raise BridgeError("ai_config", "AI Key 文件权限过宽（应为 0600），请运行 chmod 600 后重试。")
        raw = path.read_bytes()[:4097]
    except BridgeError:
        raise
    except OSError:
        raise BridgeError(
            "ai_config",
            "无法读取 AI Key 文件，请重新运行 dbridge set-ai-key --config ... --device a。",
        ) from None
    if len(raw) > 4096:
        raise BridgeError("ai_config", "AI Key 文件过大，请重新设置。")
    try:
        value = raw.decode("ascii").strip()
    except UnicodeDecodeError:
        raise BridgeError("ai_config", "AI Key 必须是 ASCII 字符串，请重新设置。") from None
    if not value or any(not (33 <= ord(ch) <= 126) for ch in value):
        raise BridgeError("ai_config", "AI Key 文件为空或包含非法字符，请重新设置。")
    return value


def _extract_ai_reply(data: Any) -> str:
    if not isinstance(data, dict):
        raise BridgeError("ai_error", "AI 服务返回了无法解析的响应。")
    choices = data.get("choices")
    if not isinstance(choices, list) or not choices or not isinstance(choices[0], dict):
        raise BridgeError("ai_error", "AI 服务未返回 choices。")
    message = choices[0].get("message")
    if not isinstance(message, dict):
        raise BridgeError("ai_error", "AI 服务未返回 message。")
    content = message.get("content")
    if isinstance(content, list):
        parts = [str(part.get("text") or "") for part in content if isinstance(part, dict)]
        content = "".join(parts)
    if not isinstance(content, str) or not content.strip():
        raise BridgeError("ai_error", "AI 服务未返回内容，请重试。")
    return " ".join(content.split())[:1000]


def _make_ai_chat(ai_config: dict[str, Any] | None) -> Callable[[dict[str, Any], CallContext | None], Any]:
    cfg = ai_config if isinstance(ai_config, dict) else {}

    def handler(args: dict[str, Any], ctx: CallContext | None) -> Any:
        if not cfg or not bool(cfg.get("enabled", True)):
            raise BridgeError(
                "ai_config",
                "AI 服务未配置。请在电脑端运行 dbridge direct-setup 下发配置，并运行 dbridge set-ai-key 设置个人 API Key。",
            )
        endpoint = str(cfg.get("endpoint") or "").strip().rstrip("/")
        model = str(cfg.get("model") or "").strip()
        if not endpoint or not model:
            raise BridgeError("ai_config", "AI 服务配置缺少 endpoint 或 model。")
        key = _read_ai_key(cfg.get("api_key_file"))
        history = args.get("history") or []
        messages: list[dict[str, Any]] = [
            {
                "role": "system",
                "content": str(
                    cfg.get("system_prompt")
                    or f"你是部署在设备 {ctx.device_id if ctx else ''} 上的 AI 助手，请用中文简洁、自然地回答。"
                ),
            }
        ]
        for item in history:
            messages.append({"role": item["role"], "content": item["content"]})
        messages.append({"role": "user", "content": args["message"]})
        payload: dict[str, Any] = {
            "model": model,
            "messages": messages,
            "stream": False,
            "max_tokens": int(args.get("max_tokens") or cfg.get("max_tokens") or 220),
        }
        if isinstance(cfg.get("temperature"), (int, float)) and not isinstance(cfg.get("temperature"), bool):
            payload["temperature"] = float(cfg["temperature"])
        url = endpoint if endpoint.endswith("/chat/completions") else endpoint + "/chat/completions"
        headers = {"Content-Type": "application/json", "Accept": "application/json"}
        if key:
            headers["Authorization"] = f"Bearer {key}"
        request = urllib.request.Request(
            url,
            data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            headers=headers,
            method="POST",
        )
        try:
            timeout_s = max(1.0, min(float(cfg.get("timeout_ms") or 30000) / 1000.0, 55.0))
        except (TypeError, ValueError):
            timeout_s = 30.0
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        try:
            with opener.open(request, timeout=timeout_s) as response:
                raw = response.read(1024 * 1024)
        except urllib.error.HTTPError as exc:
            detail = ""
            try:
                body = exc.read(4096).decode("utf-8", "replace")
                parsed = json.loads(body)
                if isinstance(parsed, dict):
                    err = parsed.get("error")
                    if isinstance(err, dict):
                        detail = str(err.get("message") or err.get("code") or "")
                    elif err:
                        detail = str(err)
            except Exception:  # noqa: BLE001
                detail = ""
            detail = " ".join(detail.split())[:120]
            if exc.code in (401, 403):
                raise BridgeError("ai_auth", f"AI 服务鉴权失败（HTTP {exc.code}），请检查个人 API Key 权限或额度。") from None
            suffix = f"：{detail}" if detail else ""
            raise BridgeError("ai_error", f"AI 服务返回 HTTP {exc.code}{suffix}") from None
        except (socket.timeout, TimeoutError):
            raise BridgeError("ai_timeout", "AI 服务响应超时，请稍后重试或增大 AI 超时时间。") from None
        except urllib.error.URLError as exc:
            if isinstance(exc.reason, (socket.timeout, TimeoutError)):
                raise BridgeError("ai_timeout", "AI 服务响应超时，请稍后重试或增大 AI 超时时间。") from None
            reason = " ".join(str(exc.reason).split())[:100]
            raise BridgeError("ai_error", f"无法连接 AI 服务：{reason}") from None
        except OSError as exc:
            raise BridgeError("ai_error", f"AI 请求失败：{type(exc).__name__}: {exc}"[:160]) from None
        try:
            data = json.loads(raw.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            raise BridgeError("ai_error", "AI 服务返回了非 JSON 响应。") from None
        reply = _extract_ai_reply(data)
        return {
            "reply": reply,
            "model": model,
            "device": ctx.device_id if ctx else None,
            "turns": len(history) + 1,
        }

    return handler


def _make_relay(tool_name: str) -> Callable[[dict[str, Any], CallContext | None], Any]:
    def handler(args: dict[str, Any], ctx: CallContext | None) -> Any:
        if ctx is None:
            raise BridgeError("internal_error", f"{tool_name} requires a call context")
        remaining = ctx.remaining_ms()
        if remaining <= 0:
            raise BridgeError("timeout", "no budget left for nested call")
        raw_timeout = args.get("timeout_ms")
        budget = remaining if raw_timeout is None else min(int(raw_timeout), remaining)
        if ctx.forward is not None:
            data = ctx.forward(
                args["target"],
                args["tool"],
                args.get("arguments") or {},
                budget,
                list(ctx.chain),
                ctx.trace_id,
            )
        else:
            payload = {
                "target": args["target"],
                "tool": args["tool"],
                "arguments": args.get("arguments") or {},
                "timeout_ms": budget,
                "request_id": uuid.uuid4().hex,
                "trace_id": ctx.trace_id,
                "chain": list(ctx.chain),
                "caller_device": ctx.device_id,
            }
            status, data = http_request(
                "POST",
                ctx.hub_url.rstrip("/") + "/call",
                payload,
                token=ctx.token,
                device=ctx.device_id,
                timeout=budget / 1000.0 + 0.5,
            )
        if not isinstance(data, dict):
            raise BridgeError("bad_gateway", "nested call returned invalid response")
        if not data.get("ok"):
            err = data.get("error") if isinstance(data.get("error"), dict) else {}
            raise BridgeError(
                str(err.get("code") or "bad_gateway"),
                str(err.get("message") or "nested call failed"),
                details=err.get("details"),
            )
        return data.get("result")

    return handler


def build_tools(include_test_tools: bool = False, ai_config: dict[str, Any] | None = None, pet_config: dict[str, Any] | None = None) -> dict[str, ToolSpec]:
    tools: dict[str, ToolSpec] = {
        "ping": ToolSpec(
            name="ping",
            description="连通性测试：返回对端设备名与回声信息。",
            parameters={
                "type": "object",
                "properties": {"message": {"type": "string", "maxLength": 200}},
                "additionalProperties": False,
            },
            handler=_tool_ping,
            max_concurrency=4,
        ),
        "sys.info": ToolSpec(
            name="sys.info",
            description="读取设备基础状态：主机名、架构、运行时间、内存、温度等。",
            parameters={"type": "object", "properties": {}, "additionalProperties": False},
            handler=_tool_sys_info,
            max_concurrency=4,
        ),
        "led.set": ToolSpec(
            name="led.set",
            description="打开或关闭设备补光灯/LED。",
            parameters={
                "type": "object",
                "properties": {"on": {"type": "boolean"}},
                "required": ["on"],
                "additionalProperties": False,
            },
            handler=_tool_led_set,
            max_concurrency=1,
        ),
        "camera.capture": ToolSpec(
            name="camera.capture",
            description="拍一张照片并返回缩略 JPEG（base64）与板端保存路径；结束时自动关闭相机。",
            parameters={
                "type": "object",
                "properties": {
                    "width": {"type": "integer", "minimum": 80, "maximum": 1280},
                    "quality": {"type": "integer", "minimum": 30, "maximum": 95},
                    "inline": {"type": "boolean"},
                },
                "additionalProperties": False,
            },
            handler=_tool_camera_capture,
            max_concurrency=1,
        ),
        "ai.chat": ToolSpec(
            name="ai.chat",
            description="让本设备的 AI 助手回复一条消息；可携带最近对话历史，用于两块板的 AI 助手互相聊天。",
            parameters={
                "type": "object",
                "properties": {
                    "message": {"type": "string", "minLength": 1, "maxLength": 2000},
                    "history": {
                        "type": "array",
                        "maxItems": 12,
                        "items": {
                            "type": "object",
                            "properties": {
                                "role": {"type": "string", "enum": ["user", "assistant"]},
                                "content": {"type": "string", "minLength": 1, "maxLength": 2000},
                            },
                            "required": ["role", "content"],
                            "additionalProperties": False,
                        },
                    },
                    "max_tokens": {"type": "integer", "minimum": 16, "maximum": 800},
                },
                "required": ["message"],
                "additionalProperties": False,
            },
            handler=_make_ai_chat(ai_config),
            max_concurrency=2,
        ),
    }
    if include_test_tools:
        tools["sleep"] = ToolSpec(
            name="sleep",
            description="[测试] 延迟指定毫秒，用于验证超时。",
            parameters={
                "type": "object",
                "properties": {"ms": {"type": "integer", "minimum": 1, "maximum": 10000}},
                "required": ["ms"],
                "additionalProperties": False,
            },
            handler=_tool_sleep,
            max_concurrency=4,
        )
        tools["hold"] = ToolSpec(
            name="hold",
            description="[测试] 独占执行并延迟指定毫秒，用于验证串行锁与 busy。",
            parameters={
                "type": "object",
                "properties": {"ms": {"type": "integer", "minimum": 1, "maximum": 10000}},
                "required": ["ms"],
                "additionalProperties": False,
            },
            handler=_tool_sleep,
            max_concurrency=1,
        )
        relay_schema = {
            "type": "object",
            "properties": {
                "target": {"type": "string"},
                "tool": {"type": "string"},
                "arguments": {"type": "object"},
                "timeout_ms": {"type": "integer", "minimum": 1, "maximum": 60000},
            },
            "required": ["target", "tool"],
            "additionalProperties": False,
        }
        for name in ("relay", "relay2"):
            tools[name] = ToolSpec(
                name=name,
                description="[测试] 通过 Hub 同步调用另一个设备的工具，用于验证嵌套、环路与深度限制。",
                parameters=relay_schema,
                handler=_make_relay(name),
                max_concurrency=2,
            )
    from .pet_bridge import build_pet_bridge_tools

    tools.update(build_pet_bridge_tools(pet_config))
    return tools


def validate_tool_args(spec: ToolSpec, arguments: Any) -> None:
    if not isinstance(arguments, dict):
        raise BridgeError("invalid_args", "arguments must be an object")
    validate_args(spec.parameters, arguments)