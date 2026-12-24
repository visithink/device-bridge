"""板端 AI 配对服务：一次性二维码页 + 测试连接 + 原子保存 + 热更新。

安全边界：
- 仅在配对会话有效期内监听临时端口，成功/取消/过期后立即关闭；
- 6 位一次性配对码（5 分钟有效、常数时间比对、错误次数上限）；
- API Key 只由用户在手机/电脑页面输入，不写日志、不进事件/对话/模型工具；
- 保存前必须真实请求一次模型服务；成功后原子写 ai.key(0600) 与 agent.json 白名单字段。
"""
from __future__ import annotations

import hmac
import html
import json
import os
import secrets
import socket
import stat
import subprocess
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

from .common import BridgeError, json_text
from .pet_board import chat_completions
from .qr_py import make_qr
from .tools import _read_ai_key

SETUP_TTL_S = 300
MAX_CODE_FAILS = 8
MAX_PROBES_PER_SESSION = 30
MAX_POST_BYTES = 16 * 1024
DEFAULT_AI_KEY_FILE = "/root/devicebridge/ai.key"
DEFAULT_ENDPOINT = "https://api.modelbest.cn/v1"
DEFAULT_MODEL = "MiniCPM5-1B"

PROVIDERS: list[dict[str, str]] = [
    {
        "id": "modelbest",
        "name": "ModelBest",
        "endpoint": "https://api.modelbest.cn/v1",
        "model": "MiniCPM5-1B",
        "note": "板端默认 · 轻量快速",
    },
    {
        "id": "openai",
        "name": "OpenAI",
        "endpoint": "https://api.openai.com/v1",
        "model": "gpt-4o-mini",
        "note": "OpenAI 兼容接口",
    },
    {
        "id": "deepseek",
        "name": "DeepSeek",
        "endpoint": "https://api.deepseek.com/v1",
        "model": "deepseek-chat",
        "note": "DeepSeek 对话模型",
    },
    {
        "id": "custom",
        "name": "自定义",
        "endpoint": "",
        "model": "",
        "note": "任意 OpenAI 兼容 /v1 地址",
    },
]


def _valid_ipv4(text: str) -> bool:
    parts = str(text or "").split(".")
    if len(parts) != 4:
        return False
    for p in parts:
        if not p.isdigit() or len(p) > 3:
            return False
        if int(p) > 255:
            return False
    return True


def detect_lan_ip() -> str:
    """找板子当前对外的 IPv4：优先默认路由出口，其次 hostname -I。"""
    env = os.environ.get("DBRIDGE_AI_SETUP_HOST", "").strip()
    if env and _valid_ipv4(env):
        return env
    for target in ("10.255.255.255", "8.8.8.8", "1.1.1.1", "192.168.1.1"):
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            sock.settimeout(0.25)
            sock.connect((target, 1))
            ip = sock.getsockname()[0]
            if _valid_ipv4(ip) and not ip.startswith("127."):
                return ip
        except OSError:
            pass
        finally:
            sock.close()
    try:
        out = subprocess.run(
            ["hostname", "-I"], capture_output=True, text=True, timeout=1.0
        ).stdout.split()
        for ip in out:
            if _valid_ipv4(ip) and not ip.startswith("127."):
                return ip
    except Exception:  # noqa: BLE001
        pass
    try:
        ip = socket.gethostbyname(socket.gethostname())
        if _valid_ipv4(ip) and not ip.startswith("127."):
            return ip
    except OSError:
        pass
    return "127.0.0.1"


def _atomic_write(path: Path, data: bytes, mode: int = 0o600) -> None:
    if path.is_symlink():
        raise BridgeError("ai_config", "目标文件不能是符号链接，已拒绝写入。")
    parent = path.parent
    parent.mkdir(parents=True, exist_ok=True)
    tmp = parent / f".{path.name}.tmp-{os.getpid()}-{secrets.token_hex(4)}"
    fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_EXCL, mode)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        try:
            os.chmod(tmp, mode)
        except OSError:
            pass
        os.replace(tmp, path)
        try:
            os.chmod(path, mode)
        except OSError:
            pass
    except Exception:
        try:
            tmp.unlink()
        except OSError:
            pass
        raise


def _validate_endpoint(value: Any) -> str:
    text = str(value or "").strip()
    if not text:
        raise ValueError("请填写服务地址，例如 https://api.example.com/v1")
    if len(text) > 200 or any(ch.isspace() or ord(ch) < 32 for ch in text):
        raise ValueError("服务地址格式无效（不能包含空格或控制字符）")
    parts = urlsplit(text)
    if parts.scheme not in ("http", "https"):
        raise ValueError("服务地址需以 http:// 或 https:// 开头")
    if not parts.hostname:
        raise ValueError("服务地址缺少主机名")
    if parts.username or parts.password:
        raise ValueError("服务地址不能包含用户名或密码")
    if parts.query or parts.fragment:
        raise ValueError("服务地址不能带查询参数或 # 片段")
    try:
        _ = parts.port
    except ValueError:
        raise ValueError("服务地址端口无效") from None
    return text.rstrip("/")


def _validate_model(value: Any) -> str:
    text = str(value or "").strip()
    if not text:
        raise ValueError("请填写模型名称")
    if len(text) > 80 or any(not (33 <= ord(ch) <= 126) for ch in text):
        raise ValueError("模型名称格式无效（应为不含空格的 ASCII 字符）")
    return text


def _validate_key(value: Any) -> str:
    text = str(value or "").strip()
    if not text:
        raise ValueError("请填写 API Key")
    if len(text) > 500 or any(not (33 <= ord(ch) <= 126) for ch in text):
        raise ValueError("API Key 格式无效（应为不含空格的 ASCII 字符串）")
    return text


def _validate_image_model(value: Any) -> str:
    """生图模型可选：留空表示不启用云端 AI 场景；填写时须为不含空格的 ASCII 名称。"""
    text = str(value or "").strip()
    if not text:
        return ""
    if len(text) > 80 or any(not (33 <= ord(ch) <= 126) for ch in text):
        raise ValueError("生图模型格式无效（应为不含空格的 ASCII 字符，可留空）")
    return text


def _parse_form(payload: dict[str, Any]) -> tuple[str, str, str]:
    provider = str(payload.get("provider") or "").strip()[:24]
    endpoint = _validate_endpoint(payload.get("endpoint"))
    model = _validate_model(payload.get("model"))
    key = _validate_key(payload.get("api_key"))
    _ = provider
    return endpoint, model, key


def _extract_reply(data: dict[str, Any]) -> str:
    try:
        choice = (data.get("choices") or [{}])[0]
        msg = choice.get("message") if isinstance(choice, dict) else {}
        content = msg.get("content") if isinstance(msg, dict) else ""
        if isinstance(content, list):
            content = "".join(str(x.get("text") or "") for x in content if isinstance(x, dict))
        return " ".join(str(content or "").split())[:80]
    except Exception:  # noqa: BLE001
        return ""


def _probe_connection(endpoint: str, model: str, key: str, timeout_s: float = 15.0) -> dict[str, Any]:
    """向目标 OpenAI 兼容服务发一次最小真实请求，确认 Key/地址/模型均可用。"""
    started = time.monotonic()
    payload: dict[str, Any] = {
        "model": model,
        "messages": [{"role": "user", "content": "只回复 OK"}],
        "stream": False,
        "temperature": 0,
        "max_tokens": 12,
    }
    if str(model).startswith("MiniCPM5"):
        payload["chat_template_kwargs"] = {"enable_thinking": False}
    cfg = {"endpoint": endpoint}
    try:
        try:
            data = chat_completions(cfg, key, payload, timeout_s=timeout_s)
        except BridgeError as exc:
            low = str(exc.message or "").lower()
            if "chat_template_kwargs" in low or "enable_thinking" in low or "extra_forbidden" in low:
                payload.pop("chat_template_kwargs", None)
                data = chat_completions(cfg, key, payload, timeout_s=timeout_s)
            else:
                raise
    except BridgeError as exc:
        code = str(exc.code or "")
        if code == "ai_auth":
            msg = "API Key 无效或没有该模型的权限（HTTP 401/403）"
        elif code == "ai_timeout":
            msg = "连接超时：请检查板子网络、服务地址或稍后重试"
        else:
            msg = str(exc.message or "连接测试失败").replace(key, "***")[:180]
            if "HTTP 404" in msg:
                msg = "接口不存在（HTTP 404）：请检查服务地址是否为 OpenAI 兼容的 /v1 地址"
            elif "HTTP 400" in msg and "model" in msg.lower():
                msg = "模型不可用（HTTP 400）：请检查模型名称是否正确"
        return {"ok": False, "error": msg}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "error": f"测试请求失败：{type(exc).__name__}"}
    reply = _extract_reply(data)
    latency_ms = int((time.monotonic() - started) * 1000)
    return {"ok": True, "reply": reply, "latency_ms": max(1, latency_ms)}


class _SetupServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True


def _shutdown_server(server: Any) -> None:
    try:
        server.shutdown()
    except Exception:  # noqa: BLE001
        pass
    try:
        server.server_close()
    except Exception:  # noqa: BLE001
        pass


class AiSetupManager:
    """管理一次性 AI 配对会话与临时 HTTP 服务；线程安全。"""

    def __init__(self, agent: Any, *, ttl_s: int = SETUP_TTL_S, host: str | None = None):
        self.agent = agent
        self.ttl_s = max(30, int(ttl_s))
        self._host_override = host
        self._lock = threading.RLock()
        self._session: dict[str, Any] | None = None
        self._server: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None

    # ------------------------------------------------------------ helpers
    @property
    def ai_cfg(self) -> dict[str, Any]:
        cfg = getattr(self.agent.config, "ai", None)
        if not isinstance(cfg, dict):
            cfg = {}
            self.agent.config.ai = cfg
        return cfg

    def _key_path(self) -> Path:
        raw = str(self.ai_cfg.get("api_key_file") or DEFAULT_AI_KEY_FILE).strip()
        return Path(raw or DEFAULT_AI_KEY_FILE)

    def state_snapshot(self) -> dict[str, Any]:
        """给 UI/配对页展示的安全 AI 状态（绝不含 Key 内容）。"""
        cfg = self.ai_cfg
        key_path = self._key_path()
        configured = False
        note = ""
        if not key_path.exists():
            note = "尚未配置个人 API Key"
        else:
            try:
                configured = bool(_read_ai_key(str(key_path)))
                if not configured:
                    note = "API Key 文件为空"
            except BridgeError as exc:
                note = str(exc.message or "API Key 文件不可用")[:120]
        enabled = bool(cfg.get("enabled", True))
        model = str(cfg.get("model") or DEFAULT_MODEL)
        endpoint = str(cfg.get("endpoint") or DEFAULT_ENDPOINT)
        return {
            "configured": configured,
            "enabled": enabled,
            "model": model,
            "image_model": str(cfg.get("image_model") or ""),
            "endpoint": endpoint,
            "note": note,
        }

    def _host(self) -> str:
        if self._host_override:
            return self._host_override
        return detect_lan_ip()

    def _detach_server_locked(self) -> ThreadingHTTPServer | None:
        server, self._server = self._server, None
        self._thread = None
        return server

    @staticmethod
    def _shutdown_async(server: ThreadingHTTPServer | None, delay: float = 0.05) -> None:
        if server is None:
            return
        timer = threading.Timer(delay, _shutdown_server, args=(server,))
        timer.daemon = True
        timer.start()

    def _clear_session_locked(self, *, delay: float = 0.05) -> tuple[bool, str]:
        had = self._session is not None
        code = str((self._session or {}).get("code") or "")
        self._session = None
        server = self._detach_server_locked()
        self._shutdown_async(server, delay=delay)
        return had, code

    def _expire_if_needed_locked(self) -> None:
        sess = self._session
        if sess and (sess.get("used") or time.time() >= float(sess.get("expires") or 0)):
            self._clear_session_locked(delay=0.05)

    def _ensure_server_locked(self) -> int:
        srv = self._server
        if srv is not None:
            return int(srv.server_address[1])
        srv = _SetupServer(("0.0.0.0", 0), _make_handler(self))
        port = int(srv.server_address[1])
        self._server = srv
        self._thread = threading.Thread(
            target=srv.serve_forever, kwargs={"poll_interval": 0.1}, name="ai-setup-http", daemon=True
        )
        self._thread.start()
        return port

    def _authorize(self, code: str) -> tuple[bool, str, int]:
        with self._lock:
            self._expire_if_needed_locked()
            sess = self._session
            if not sess:
                return False, "配对已失效，请在板子上重新生成二维码。", 410
            if not hmac.compare_digest(str(code or ""), str(sess.get("code") or "")):
                sess["fails"] = int(sess.get("fails") or 0) + 1
                if sess["fails"] >= MAX_CODE_FAILS:
                    self._clear_session_locked(delay=0.05)
                    return False, "配对码错误次数过多，已关闭配对，请在板子上重新生成二维码。", 403
                return False, "配对码不正确或已失效，请重新扫描板子上的二维码。", 403
            return True, "", 200

    # ------------------------------------------------------------ UI ops
    def begin(self) -> dict[str, Any]:
        now = time.time()
        with self._lock:
            self._expire_if_needed_locked()
            port = self._ensure_server_locked()
            host = self._host()
            code = f"{secrets.randbelow(1_000_000):06d}"
            expires = now + self.ttl_s
            self._session = {
                "code": code,
                "created": now,
                "expires": expires,
                "used": False,
                "fails": 0,
                "probes": 0,
                "host": host,
                "port": port,
            }
        url = f"http://{host}:{port}/ai-setup?code={code}"
        qr = make_qr(url)
        return {
            "ok": True,
            "active": True,
            "code": code,
            "host": host,
            "port": port,
            "url": url,
            "expires_in": self.ttl_s,
            "expires_at": int(expires),
            "qr_version": qr["version"],
            "qr_size": qr["size"],
            "qr_rows": qr["rows"],
            "ai": self.state_snapshot(),
            "reply": f"配对页已开启，{self.ttl_s // 60} 分钟内有效。手机扫码或访问 {url}",
        }

    def status(self) -> dict[str, Any]:
        with self._lock:
            self._expire_if_needed_locked()
            sess = self._session
            active = bool(sess) and not sess.get("used")
            expires_in = max(0, int(round(float(sess.get("expires") or 0) - time.time()))) if active else 0
            return {
                "ok": True,
                "active": active,
                "code": str(sess.get("code") or "") if active else "",
                "host": str(sess.get("host") or "") if active else "",
                "port": int(sess.get("port") or 0) if active else 0,
                "expires_in": expires_in,
                "ai": self.state_snapshot(),
            }

    def cancel(self) -> dict[str, Any]:
        with self._lock:
            had, _ = self._clear_session_locked(delay=0.05)
        return {
            "ok": True,
            "cancelled": bool(had),
            "active": False,
            "ai": self.state_snapshot(),
            "reply": "已关闭配对二维码。" if had else "当前没有进行中的配对。",
        }

    def clear_key(self) -> dict[str, Any]:
        path = self._key_path()
        if path.is_symlink():
            raise BridgeError("ai_config", "AI Key 文件是符号链接，已拒绝操作。")
        existed = False
        try:
            if path.exists():
                path.unlink()
                existed = True
        except OSError as exc:
            raise BridgeError("ai_config", f"清除 AI Key 失败：{type(exc).__name__}") from None
        eng = getattr(self.agent, "_pet_engine", None)
        if eng is not None:
            try:
                eng._cached_key_value = ""
                eng.emit("ai_config_changed", configured=False, model=str(self.ai_cfg.get("model") or ""), endpoint=str(self.ai_cfg.get("endpoint") or ""))
            except Exception:  # noqa: BLE001
                pass
        snap = self.state_snapshot()
        return {
            "ok": True,
            "cleared": existed,
            "ai": snap,
            "reply": "已清除本机 AI Key：未配置 Key 时仅走本地规则模式（离线可用）。" if existed else "本机还没有配置 AI Key。",
        }

    # ------------------------------------------------------- HTTP API impl
    def api_page(self, code: str) -> tuple[int, str]:
        ok, msg, status = self._authorize(code)
        if not ok:
            return status, _error_page(msg)
        board = html.escape(str(getattr(self.agent.config, "device_id", "") or "板子"))
        return 200, _PAGE_HTML.replace("__BOARD_ID__", board)

    def api_state(self, code: str) -> tuple[int, dict[str, Any]]:
        ok, msg, status = self._authorize(code)
        if not ok:
            return status, {"ok": False, "error": msg}
        with self._lock:
            self._expire_if_needed_locked()
            sess = self._session
            if not sess:
                return 410, {"ok": False, "error": "配对已失效，请在板子上重新生成二维码。"}
            expires_in = max(0, int(round(float(sess.get("expires") or 0) - time.time())))
        return 200, {
            "ok": True,
            "board": str(getattr(self.agent.config, "device_id", "") or ""),
            "ai": self.state_snapshot(),
            "providers": PROVIDERS,
            "session": {"expires_in": expires_in},
        }

    def _consume_probe_slot(self) -> tuple[bool, str]:
        with self._lock:
            sess = self._session
            if not sess or sess.get("used"):
                return False, "配对已失效，请在板子上重新生成二维码。"
            sess["probes"] = int(sess.get("probes") or 0) + 1
            if sess["probes"] > MAX_PROBES_PER_SESSION:
                return False, "测试次数过多，请回到板子重新生成二维码。"
        return True, ""

    def api_test(self, code: str, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        ok, msg, status = self._authorize(code)
        if not ok:
            return status, {"ok": False, "error": msg}
        try:
            endpoint, model, key = _parse_form(payload)
            image_model = _validate_image_model(payload.get("image_model"))
        except ValueError as exc:
            return 400, {"ok": False, "error": str(exc)}
        allowed, limit_msg = self._consume_probe_slot()
        if not allowed:
            return 429, {"ok": False, "error": limit_msg}
        res = _probe_connection(endpoint, model, key)
        if not res.get("ok"):
            return 400, {"ok": False, "error": str(res.get("error") or "连接测试失败")}
        return 200, {
            "ok": True,
            "model": model,
            "image_model": image_model,
            "endpoint": endpoint,
            "latency_ms": int(res.get("latency_ms") or 0),
            "reply": str(res.get("reply") or ""),
            "message": "连接成功",
        }

    def api_save(self, code: str, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        ok, msg, status = self._authorize(code)
        if not ok:
            return status, {"ok": False, "error": msg}
        try:
            endpoint, model, key = _parse_form(payload)
            image_model = _validate_image_model(payload.get("image_model"))
        except ValueError as exc:
            return 400, {"ok": False, "error": str(exc)}
        allowed, limit_msg = self._consume_probe_slot()
        if not allowed:
            return 429, {"ok": False, "error": limit_msg}
        with self._lock:
            sess_ref = self._session
        res = _probe_connection(endpoint, model, key)
        if not res.get("ok"):
            return 400, {"ok": False, "error": str(res.get("error") or "连接测试失败")}
        with self._lock:
            self._expire_if_needed_locked()
            if self._session is not sess_ref or self._session is None or self._session.get("used"):
                return 410, {"ok": False, "error": "配对已失效，请在板子上重新生成二维码。"}
            try:
                self._persist(endpoint, model, key, image_model=image_model)
            except BridgeError as exc:
                return 500, {"ok": False, "error": str(exc.message or "保存失败")[:180]}
            self._session["used"] = True
            # 先把成功响应发出去，再关闭临时服务
            self._session = None
            server = self._detach_server_locked()
            self._shutdown_async(server, delay=0.6)
        snap = self.state_snapshot()
        return 200, {
            "ok": True,
            "message": "已保存并立刻生效",
            "model": model,
            "image_model": image_model,
            "endpoint": endpoint,
            "latency_ms": int(res.get("latency_ms") or 0),
            "reply": str(res.get("reply") or ""),
            "ai": snap,
        }

    # ---------------------------------------------------------- persistence
    def _config_path(self) -> str | None:
        path = getattr(self.agent.config, "config_path", None) or getattr(self.agent, "config_path", None)
        return str(path) if path else None

    def _persist(self, endpoint: str, model: str, key: str, image_model: str = "") -> None:
        key_path = self._key_path()
        key_existed = key_path.exists()
        old_key: bytes | None = None
        if key_existed:
            if key_path.is_symlink():
                raise BridgeError("ai_config", "AI Key 文件是符号链接，已拒绝写入。")
            try:
                old_key = key_path.read_bytes()
            except OSError:
                old_key = None
        try:
            _atomic_write(key_path, key.encode("ascii"), mode=0o600)
        except BridgeError:
            raise
        except OSError as exc:
            raise BridgeError("ai_config", f"写入 AI Key 失败：{type(exc).__name__}") from None

        cfg_path = self._config_path()
        if cfg_path:
            raw: dict[str, Any] = {}
            try:
                loaded = json.loads(Path(cfg_path).read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    raw = loaded
            except OSError:
                raw = {}
            except ValueError:
                self._restore_key(key_path, old_key)
                raise BridgeError("config_error", "agent.json 不是有效 JSON，未保存新配置。") from None
            if not isinstance(raw.get("ai"), dict):
                raw["ai"] = {}
            raw["ai"]["endpoint"] = endpoint
            raw["ai"]["model"] = model
            raw["ai"]["enabled"] = True
            if image_model:
                raw["ai"]["image_model"] = image_model
            else:
                raw["ai"].pop("image_model", None)
            try:
                mode = 0o600
                p = Path(cfg_path)
                if p.exists():
                    mode = stat.S_IMODE(p.stat().st_mode) or 0o600
                data = (json.dumps(raw, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
                _atomic_write(p, data, mode=mode)
            except Exception as exc:  # noqa: BLE001
                self._restore_key(key_path, old_key)
                raise BridgeError("config_error", f"写入 agent.json 失败：{type(exc).__name__}") from None

        # 热更新：同一 dict 引用（tools ai.chat 闭包也持有它） + PetEngine 副本
        cfg = self.ai_cfg
        cfg["endpoint"] = endpoint
        cfg["model"] = model
        cfg["enabled"] = True
        if image_model:
            cfg["image_model"] = image_model
        else:
            cfg.pop("image_model", None)
        if not cfg.get("api_key_file"):
            cfg["api_key_file"] = str(key_path)
        eng = getattr(self.agent, "_pet_engine", None)
        if eng is not None:
            try:
                eng.ai_cfg["endpoint"] = endpoint
                eng.ai_cfg["model"] = model
                eng.ai_cfg["enabled"] = True
                if image_model:
                    eng.ai_cfg["image_model"] = image_model
                else:
                    eng.ai_cfg.pop("image_model", None)
                eng.ai_enabled = True
                eng.model = model
                eng._cached_key_value = key
                eng.emit("ai_config_changed", configured=True, model=model, endpoint=endpoint, image_model=image_model)
            except Exception:  # noqa: BLE001
                pass

    @staticmethod
    def _restore_key(key_path: Path, old_key: bytes | None) -> None:
        try:
            if old_key is None:
                if key_path.exists():
                    key_path.unlink()
            else:
                _atomic_write(key_path, old_key, mode=0o600)
        except Exception:  # noqa: BLE001
            pass

    def close(self) -> None:
        with self._lock:
            self._session = None
            server = self._detach_server_locked()
            thread = self._thread
        if server is not None:
            _shutdown_server(server)
        if thread is not None and thread.is_alive():
            thread.join(timeout=1.0)


def _make_handler(manager: AiSetupManager) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        server_version = "PineaPetAiSetup/1.0"

        def log_message(self, fmt: str, *args: Any) -> None:  # noqa: A003
            return

        def _send(self, status: int, content_type: str, body: bytes, extra: dict[str, str] | None = None) -> None:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store, max-age=0")
            self.send_header("Pragma", "no-cache")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("X-Frame-Options", "DENY")
            for k, v in (extra or {}).items():
                self.send_header(k, v)
            self.end_headers()
            try:
                self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError):
                pass

        def _send_json(self, status: int, payload: Any) -> None:
            self._send(status, "application/json; charset=utf-8", json_text(payload).encode("utf-8"))

        def _send_html(self, status: int, text: str) -> None:
            csp = (
                "default-src 'none'; style-src 'unsafe-inline'; script-src 'unsafe-inline'; "
                "connect-src 'self'; img-src data:; base-uri 'none'; form-action 'none'; frame-ancestors 'none'"
            )
            self._send(status, "text/html; charset=utf-8", text.encode("utf-8"), {"Content-Security-Policy": csp})

        def _same_origin_ok(self) -> bool:
            origin = self.headers.get("Origin")
            if not origin:
                return True
            host = str(self.headers.get("Host") or "").strip().lower()
            if not host:
                return False
            try:
                parts = urlsplit(origin)
            except ValueError:
                return False
            return parts.scheme in ("http", "https") and parts.netloc.lower() == host

        def do_GET(self) -> None:  # noqa: N802
            parts = urlsplit(self.path)
            path = parts.path or "/"
            if path == "/favicon.ico":
                self.send_response(204)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            qs = parse_qs(parts.query)
            code = (qs.get("code") or [""])[0]
            if path in ("/", "/ai-setup"):
                status, page = manager.api_page(code)
                self._send_html(status, page)
            elif path == "/api/state":
                status, obj = manager.api_state(code)
                self._send_json(status, obj)
            else:
                self._send_json(404, {"ok": False, "error": "页面不存在"})

        def _drain_body(self, limit: int = MAX_POST_BYTES) -> None:
            """提前拒绝时把请求体读掉再回包：HTTP/1.1 连接上残留未读数据会让 close 变成 RST，
            手机上浏览器可能因此拿不到 403/415 的 JSON 提示。"""
            try:
                length = int(self.headers.get("Content-Length") or "0")
            except ValueError:
                length = 0
            if 0 < length <= limit:
                try:
                    self.rfile.read(length)
                except Exception:
                    pass

        def do_POST(self) -> None:  # noqa: N802
            parts = urlsplit(self.path)
            path = parts.path or "/"
            if not self._same_origin_ok():
                self._drain_body()
                self._send_json(403, {"ok": False, "error": "跨站请求已拒绝"})
                return
            ctype = str(self.headers.get("Content-Type") or "").split(";")[0].strip().lower()
            if ctype != "application/json":
                self._drain_body()
                self._send_json(415, {"ok": False, "error": "请求格式需为 JSON"})
                return
            try:
                length = int(self.headers.get("Content-Length") or "0")
            except ValueError:
                length = -1
            if length < 0 or length > MAX_POST_BYTES:
                self._send_json(413, {"ok": False, "error": "请求内容过大"})
                return
            raw = self.rfile.read(length) if length else b"{}"
            try:
                payload = json.loads(raw.decode("utf-8"))
            except (ValueError, UnicodeDecodeError):
                self._send_json(400, {"ok": False, "error": "请求 JSON 无效"})
                return
            if not isinstance(payload, dict):
                self._send_json(400, {"ok": False, "error": "请求 JSON 无效"})
                return
            code = str(payload.get("code") or "")
            if path == "/api/test":
                status, obj = manager.api_test(code, payload)
            elif path == "/api/save":
                status, obj = manager.api_save(code, payload)
            else:
                status, obj = 404, {"ok": False, "error": "接口不存在"}
            self._send_json(status, obj)

    return Handler


def _error_page(message: str) -> str:
    safe = html.escape(message)
    return (
        "<!doctype html><html lang='zh-CN'><head><meta charset='utf-8'>"
        "<meta name='viewport' content='width=device-width,initial-scale=1,viewport-fit=cover'>"
        "<title>配对已失效 · 松果灵宠</title>"
        "<style>body{margin:0;min-height:100vh;display:flex;align-items:center;justify-content:center;"
        "background:#0c1317;color:#e8f1f0;font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',sans-serif;padding:24px;box-sizing:border-box}"
        ".box{max-width:420px;background:#121d22;border:1px solid #24363f;border-radius:20px;padding:28px 24px;text-align:center;box-shadow:0 20px 60px rgba(0,0,0,.35)}"
        ".ico{font-size:40px;margin-bottom:8px}h1{font-size:20px;margin:0 0 10px}p{color:#9fb3b8;font-size:15px;line-height:1.65;margin:0}"
        ".tip{margin-top:18px;color:#57d6b0;font-size:13px}</style></head><body><div class='box'>"
        "<div class='ico'>🌰</div><h1>配对码已失效</h1><p>" + safe + "</p>"
        "<div class='tip'>回到板子打开「更多 → AI 设置」，重新生成二维码再扫码。</div></div></body></html>"
    )


_PAGE_HTML = r"""<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1,viewport-fit=cover">
<meta name="color-scheme" content="dark">
<title>AI 设置 · 松果灵宠</title>
<style>
:root{--bg:#0b1317;--panel:#121d22;--panel2:#17262d;--line:#263941;--text:#eaf3f2;--muted:#93a8ad;--mint:#57d6b0;--mint2:#2fb893;--amber:#f2b65a;--red:#ff7a7a;--shadow:0 24px 70px rgba(0,0,0,.45)}
*{box-sizing:border-box}
html,body{margin:0;padding:0;background:radial-gradient(1200px 600px at 50% -10%,#17323a 0%,#0b1317 55%,#080f12 100%);color:var(--text);font-family:-apple-system,BlinkMacSystemFont,"Segoe UI","PingFang SC","Hiragino Sans GB",sans-serif;min-height:100vh}
body{padding:18px 14px 34px;display:flex;justify-content:center}
.wrap{width:100%;max-width:480px}
.top{display:flex;align-items:center;justify-content:space-between;gap:10px;margin:0 4px 14px}
.brand{display:flex;align-items:center;gap:9px;font-size:13px;color:var(--muted);letter-spacing:.3px}
.logo{width:26px;height:26px;border-radius:9px;background:linear-gradient(145deg,#f2b65a,#c9822d);display:flex;align-items:center;justify-content:center;color:#22160a;font-weight:800;font-size:13px}
.pill{display:inline-flex;align-items:center;gap:6px;padding:6px 11px;border-radius:999px;background:var(--panel2);border:1px solid var(--line);font-size:12px;color:var(--muted);white-space:nowrap}
.pill b{color:var(--text);font-weight:600}
.dot{width:7px;height:7px;border-radius:50%;background:var(--mint);box-shadow:0 0 0 3px rgba(87,214,176,.14)}
.dot.warn{background:var(--amber);box-shadow:0 0 0 3px rgba(242,182,90,.14)}
.card{background:linear-gradient(180deg,rgba(23,38,45,.92),rgba(18,29,34,.96));border:1px solid var(--line);border-radius:22px;padding:20px 16px 16px;box-shadow:var(--shadow);margin-bottom:14px}
h1{font-size:23px;line-height:1.25;margin:0 0 8px;letter-spacing:.2px}
.lead{color:var(--muted);font-size:14px;line-height:1.65;margin:0 0 14px}
.banner{display:flex;gap:9px;align-items:flex-start;background:rgba(87,214,176,.09);border:1px solid rgba(87,214,176,.32);color:#b8eee0;border-radius:13px;padding:10px 12px;font-size:13px;line-height:1.55;margin-bottom:14px}
.banner.warn{background:rgba(242,182,90,.08);border-color:rgba(242,182,90,.32);color:#f6d9a8}
.banner.hide,.hide{display:none!important}
.section-label{font-size:12px;color:var(--muted);letter-spacing:.6px;margin:14px 2px 8px;display:flex;justify-content:space-between;align-items:center}
.providers{display:grid;grid-template-columns:1fr 1fr;gap:8px}
.prov{appearance:none;border:1px solid var(--line);background:var(--panel2);color:var(--text);border-radius:13px;padding:10px 11px;text-align:left;cursor:pointer;font-family:inherit;transition:border-color .15s,background .15s,transform .05s}
.prov:active{transform:scale(.985)}
.prov .nm{display:block;font-size:14px;font-weight:650;margin-bottom:3px}
.prov .nt{display:block;font-size:11px;color:var(--muted);line-height:1.35}
.prov.on{border-color:var(--mint);background:linear-gradient(180deg,rgba(87,214,176,.18),rgba(87,214,176,.07));box-shadow:0 0 0 1px rgba(87,214,176,.18) inset}
.prov.on .nm{color:var(--mint)}
.field{margin-top:12px}
.field label{display:block;font-size:12px;color:var(--muted);margin:0 2px 6px}
.input-wrap{position:relative}
input{width:100%;height:46px;border-radius:13px;border:1px solid var(--line);background:#0d171c;color:var(--text);font-size:15px;padding:0 13px;outline:none;font-family:inherit;transition:border-color .15s,box-shadow .15s}
input:focus{border-color:rgba(87,214,176,.75);box-shadow:0 0 0 3px rgba(87,214,176,.12)}
input::placeholder{color:#5f757c}
.key-input{padding-right:64px;letter-spacing:.5px}
.eye{position:absolute;right:6px;top:6px;height:34px;padding:0 11px;border-radius:9px;border:1px solid var(--line);background:var(--panel2);color:var(--muted);font-size:12px;font-family:inherit;cursor:pointer}
.hint{font-size:11.5px;color:#789097;line-height:1.55;margin:7px 2px 0}
.actions{margin-top:16px;display:grid;gap:9px}
.btn{appearance:none;border:0;border-radius:14px;height:50px;font-size:16px;font-weight:700;font-family:inherit;cursor:pointer;display:flex;align-items:center;justify-content:center;gap:8px;transition:opacity .15s,transform .05s}
.btn:active{transform:scale(.99)}
.btn.primary{background:linear-gradient(135deg,#63e0ba,#2fb893);color:#06251d;box-shadow:0 10px 24px rgba(47,184,147,.26)}
.btn.ghost{background:var(--panel2);border:1px solid var(--line);color:var(--text);font-size:14px;height:44px;font-weight:600}
.btn:disabled{opacity:.45;cursor:not-allowed;box-shadow:none}
.spinner{width:16px;height:16px;border-radius:50%;border:2px solid rgba(0,0,0,.22);border-top-color:currentColor;animation:spin .8s linear infinite;display:none}
.busy .spinner{display:inline-block}
@keyframes spin{to{transform:rotate(360deg)}}
.result{margin-top:12px;border-radius:13px;padding:11px 12px;font-size:13px;line-height:1.6;border:1px solid transparent;white-space:pre-wrap;word-break:break-word}
.result.ok{background:rgba(87,214,176,.1);border-color:rgba(87,214,176,.38);color:#c4f3e6}
.result.err{background:rgba(255,122,122,.09);border-color:rgba(255,122,122,.36);color:#ffc9c9}
.result .ttl{font-weight:700;display:block;margin-bottom:2px}
.footnote{display:flex;gap:8px;align-items:flex-start;color:#768d94;font-size:12px;line-height:1.6;padding:2px 6px}
.footnote .lock{flex:none;margin-top:1px}
.done{text-align:center;padding:14px 4px 8px}
.done .check{width:74px;height:74px;border-radius:50%;margin:0 auto 14px;background:radial-gradient(circle at 35% 28%,#6fe6c1,#239b7b);color:#05251c;font-size:38px;font-weight:800;display:flex;align-items:center;justify-content:center;box-shadow:0 12px 32px rgba(47,184,147,.35)}
.done h2{font-size:21px;margin:0 0 8px}
.done p{color:var(--muted);font-size:13.5px;line-height:1.65;margin:0 0 12px}
.meta{background:var(--panel2);border:1px solid var(--line);border-radius:13px;padding:11px 12px;text-align:left;font-size:12.5px;color:var(--muted);line-height:1.75;margin:10px 0 14px;word-break:break-all}
.meta b{color:var(--text);font-weight:600}
.expired{position:fixed;inset:0;background:rgba(6,11,14,.82);backdrop-filter:blur(6px);display:flex;align-items:center;justify-content:center;padding:22px;z-index:10}
.expired .box{max-width:360px;background:var(--panel);border:1px solid var(--line);border-radius:20px;padding:26px 20px;text-align:center;box-shadow:var(--shadow)}
.expired h2{margin:8px 0 8px;font-size:19px}
.expired p{color:var(--muted);font-size:13.5px;line-height:1.65;margin:0}
@media (min-width:520px){body{padding-top:34px}.card{padding:24px 22px 20px}}
</style>
</head>
<body>
<div class="wrap">
  <div class="top">
    <div class="brand"><span class="logo">果</span><span>松果灵宠 · AI 设置</span></div>
    <span class="pill" id="boardPill"><span class="dot"></span><b>板 __BOARD_ID__</b></span>
  </div>

  <div class="card" id="mainCard">
    <h1>连接你的 AI 助手</h1>
    <p class="lead">用手机或电脑给这块板子配置 API Key 与模型。保存前会先发一次真实请求验证，成功后立刻生效。</p>
    <div class="banner hide" id="stateBanner"></div>

    <form id="form" autocomplete="off" novalidate>
      <div class="section-label"><span>选择服务商</span><span>OpenAI 兼容接口</span></div>
      <div class="providers" id="providers"></div>

      <div class="field">
        <label for="endpoint">服务地址（Endpoint）</label>
        <div class="input-wrap"><input id="endpoint" name="endpoint" type="url" inputmode="url" spellcheck="false" placeholder="https://api.example.com/v1"></div>
      </div>
      <div class="field">
        <label for="model">模型名称</label>
        <div class="input-wrap"><input id="model" name="model" type="text" spellcheck="false" autocapitalize="off" placeholder="例如 MiniCPM5-1B"></div>
      </div>
      <div class="field">
        <label for="imageModel">生图模型（可选 · 用于云端 AI 场景）</label>
        <div class="input-wrap"><input id="imageModel" name="image_model" type="text" spellcheck="false" autocapitalize="off" placeholder="例如 seedream-3.0 / gpt-image-1，留空则关闭"></div>
        <div class="hint">与对话共用上面的服务地址和 Key，需要服务商支持 OpenAI 兼容的 /images/generations；留空时宠物仍可使用本地四季场景。</div>
      </div>
      <div class="field">
        <label for="apiKey">个人 API Key</label>
        <div class="input-wrap">
          <input id="apiKey" name="api_key" class="key-input" type="password" autocomplete="off" autocapitalize="off" spellcheck="false" placeholder="粘贴你的 API Key">
          <button type="button" class="eye" id="eyeBtn" aria-label="显示或隐藏 API Key">显示</button>
        </div>
        <div class="hint">Key 只写入本板（权限 0600），不回显、不写日志，也不会出现在对话或模型工具里。</div>
      </div>

      <div class="actions">
        <button type="submit" class="btn primary" id="saveBtn"><span class="spinner"></span><span id="saveTxt">测试并保存</span></button>
        <button type="button" class="btn ghost" id="testBtn"><span class="spinner"></span><span id="testTxt">仅测试连接</span></button>
      </div>
      <div class="result hide" id="result"></div>
    </form>

    <div class="done hide" id="donePanel">
      <div class="check">✓</div>
      <h2>已连接并立刻生效</h2>
      <p>板子上的松果灵宠已经能使用新配置啦。可以关闭这个页面，回到板子试试和它对话。</p>
      <div class="meta" id="doneMeta"></div>
      <button type="button" class="btn ghost" id="againBtn">继续修改配置</button>
    </div>
  </div>

  <div class="footnote" id="footnote"><span class="lock">🔒</span><span>本页面仅在本次一次性配对窗口内开放，配对成功后自动关闭服务。只在可信局域网使用，请勿把二维码或链接分享给他人。</span></div>
</div>

<div class="expired hide" id="expiredMask">
  <div class="box">
    <div style="font-size:38px">⏳</div>
    <h2>配对已过期</h2>
    <p id="expiredText">这个二维码只在 5 分钟内有效。请回到板子打开「更多 → AI 设置」，重新生成二维码后再扫码。</p>
  </div>
</div>

<script>
(function () {
  var code = new URLSearchParams(location.search).get('code') || '';
  var state = { providers: [], expiresAt: 0, timer: null, busy: false, current: null };
  var $ = function (id) { return document.getElementById(id); };
  var inputs = { endpoint: $('endpoint'), model: $('model'), imageModel: $('imageModel'), key: $('apiKey') };
  var resultBox = $('result');

  function setResult(kind, title, detail) {
    resultBox.className = 'result ' + kind;
    resultBox.textContent = '';
    var t = document.createElement('span'); t.className = 'ttl'; t.textContent = title;
    resultBox.appendChild(t);
    if (detail) { resultBox.appendChild(document.createTextNode(detail)); }
  }
  function clearResult() { resultBox.className = 'result hide'; resultBox.textContent = ''; }

  function api(path, body) {
    var opt = { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) };
    return fetch(path, opt).then(function (r) {
      return r.json().catch(function () { return { ok: false, error: '板子返回了无法解析的内容' }; })
        .then(function (data) { return { status: r.status, data: data }; });
    });
  }

  function showExpired(msg) {
    if (state.timer) { clearInterval(state.timer); state.timer = null; }
    $('expiredText').textContent = msg || '这个二维码只在 5 分钟内有效。请回到板子打开「更多 → AI 设置」，重新生成二维码后再扫码。';
    $('expiredMask').classList.remove('hide');
    setBusy(false);
  }

  function setBusy(busy, which) {
    state.busy = busy;
    $('saveBtn').disabled = busy;
    $('testBtn').disabled = busy;
    $('saveBtn').classList.toggle('busy', busy && which === 'save');
    $('testBtn').classList.toggle('busy', busy && which === 'test');
    $('saveTxt').textContent = busy && which === 'save' ? '正在测试并保存…' : '测试并保存';
    $('testTxt').textContent = busy && which === 'test' ? '正在测试连接…' : '仅测试连接';
  }

  function selectProvider(id) {
    var p = state.providers.filter(function (x) { return x.id === id; })[0];
    state.current = id;
    Array.prototype.forEach.call(document.querySelectorAll('.prov'), function (el) {
      el.classList.toggle('on', el.getAttribute('data-id') === id);
    });
    if (p) {
      if (p.endpoint) { inputs.endpoint.value = p.endpoint; }
      if (p.model) { inputs.model.value = p.model; }
    }
  }

  function renderProviders(list, ai) {
    state.providers = list || [];
    var box = $('providers'); box.textContent = '';
    state.providers.forEach(function (p) {
      var b = document.createElement('button');
      b.type = 'button'; b.className = 'prov'; b.setAttribute('data-id', p.id);
      var nm = document.createElement('span'); nm.className = 'nm'; nm.textContent = p.name;
      var nt = document.createElement('span'); nt.className = 'nt'; nt.textContent = p.note || '';
      b.appendChild(nm); b.appendChild(nt);
      b.addEventListener('click', function () { if (!state.busy) { selectProvider(p.id); clearResult(); } });
      box.appendChild(b);
    });
    var ep = (ai && ai.endpoint) || ''; var md = (ai && ai.model) || '';
    inputs.imageModel.value = (ai && ai.image_model) || '';
    var matched = '';
    state.providers.forEach(function (p) { if (p.endpoint && (p.endpoint.replace(/\/+$/, '') === ep.replace(/\/+$/, ''))) { matched = p.id; } });
    if (!matched) { matched = 'custom'; }
    if (matched === 'custom') {
      inputs.endpoint.value = ep || 'https://api.modelbest.cn/v1';
      inputs.model.value = md || 'MiniCPM5-1B';
    }
    selectProvider(matched);
    if (matched === 'custom') { inputs.endpoint.value = ep; inputs.model.value = md; }
  }

  function markCustomIfChanged() {
    var ep = inputs.endpoint.value.trim().replace(/\/+$/, '');
    var md = inputs.model.value.trim();
    var hit = '';
    state.providers.forEach(function (p) { if (p.endpoint && p.endpoint.replace(/\/+$/, '') === ep && p.model === md) { hit = p.id; } });
    if (hit !== state.current) {
      state.current = hit || 'custom';
      Array.prototype.forEach.call(document.querySelectorAll('.prov'), function (el) {
        el.classList.toggle('on', el.getAttribute('data-id') === state.current);
      });
    }
  }

  function formPayload() {
    return {
      code: code,
      provider: state.current || 'custom',
      endpoint: inputs.endpoint.value.trim(),
      model: inputs.model.value.trim(),
      image_model: inputs.imageModel.value.trim(),
      api_key: inputs.key.value.trim()
    };
  }

  function validateLocal(p) {
    if (!p.endpoint) { return '请填写服务地址'; }
    if (!/^https?:\/\//i.test(p.endpoint)) { return '服务地址需以 http:// 或 https:// 开头'; }
    if (!p.model) { return '请填写模型名称'; }
    if (p.image_model && !/^[\x21-\x7e]{1,80}$/.test(p.image_model)) { return '生图模型应为不含空格和中文的英文/数字名称，可留空'; }
    if (!p.api_key) { return '请填写 API Key'; }
    return '';
  }

  function applyAiState(ai) {
    var banner = $('stateBanner');
    if (ai && ai.configured) {
      banner.className = 'banner warn';
      banner.textContent = '这块板子已配置 AI Key（当前模型 ' + (ai.model || '未知') + '）。保存新配置会覆盖原有 Key。';
    } else {
      banner.className = 'banner hide';
      banner.textContent = '';
    }
  }

  function startCountdown(seconds) {
    if (state.timer) { clearInterval(state.timer); }
    state.expiresAt = Date.now() + Math.max(0, seconds) * 1000;
    var pill = $('boardPill');
    function tick() {
      var left = Math.max(0, Math.round((state.expiresAt - Date.now()) / 1000));
      var m = Math.floor(left / 60), s = left % 60;
      var b = pill.querySelector('b');
      b.textContent = '板 __BOARD_ID__ · 剩余 ' + m + ':' + (s < 10 ? '0' : '') + s;
      if (left <= 0) { showExpired(); }
    }
    tick();
    state.timer = setInterval(tick, 1000);
  }

  function showDone(data) {
    $('form').classList.add('hide');
    $('stateBanner').classList.add('hide');
    $('footnote').classList.add('hide');
    $('donePanel').classList.remove('hide');
    var meta = $('doneMeta'); meta.textContent = '';
    function line(k, v) {
      var d = document.createElement('div'); var b = document.createElement('b'); b.textContent = k + '：'; d.appendChild(b);
      d.appendChild(document.createTextNode(v || '—')); meta.appendChild(d);
    }
    line('模型', data.model);
    line('生图模型', data.image_model || '未配置（云端 AI 场景不可用）');
    line('服务地址', data.endpoint);
    line('验证耗时', data.latency_ms ? data.latency_ms + ' ms' : '已通过');
    if (data.reply) { line('模型回复', data.reply); }
    if (state.timer) { clearInterval(state.timer); state.timer = null; }
    var pill = $('boardPill'); var b = pill.querySelector('b'); b.textContent = '板 __BOARD_ID__ · 已连接';
    var dot = pill.querySelector('.dot'); dot.classList.remove('warn');
  }

  function onFail(res) {
    var msg = (res && res.data && res.data.error) || '请求失败，请稍后重试';
    if (res && res.status === 410) { showExpired(msg); return; }
    setResult('err', '未通过', msg);
  }

  function testConnection() {
    var p = formPayload();
    var bad = validateLocal(p);
    if (bad) { setResult('err', '请检查输入', bad); return Promise.resolve(false); }
    clearResult(); setBusy(true, 'test');
    return api('/api/test', p).then(function (res) {
      setBusy(false);
      if (!res.data || !res.data.ok) { onFail(res); return false; }
      var d = res.data;
      setResult('ok', '连接成功 ✓', '模型 ' + d.model + ' 响应正常' + (d.latency_ms ? '，耗时 ' + d.latency_ms + ' ms' : '') + (d.reply ? '\n模型回复：' + d.reply : ''));
      return true;
    }).catch(function () {
      setBusy(false); setResult('err', '连不上板子', '请确认手机/电脑和板子在同一个网络，并且配对码没有过期。');
      return false;
    });
  }

  function saveConfig(ev) {
    if (ev) { ev.preventDefault(); }
    if (state.busy) { return; }
    var p = formPayload();
    var bad = validateLocal(p);
    if (bad) { setResult('err', '请检查输入', bad); return; }
    clearResult(); setBusy(true, 'save');
    api('/api/test', p).then(function (res) {
      if (!res.data || !res.data.ok) { setBusy(false); onFail(res); return null; }
      var t = res.data;
      setResult('ok', '连接测试通过 ✓', '模型 ' + t.model + ' 响应正常，正在写入板子…');
      return api('/api/save', p).then(function (sres) {
        setBusy(false);
        if (!sres.data || !sres.data.ok) { onFail(sres); return; }
        inputs.key.value = '';
        showDone(sres.data);
      });
    }).catch(function () {
      setBusy(false);
      setResult('err', '连不上板子', '请确认手机/电脑和板子在同一个网络，并且配对码没有过期。');
    });
  }

  function boot() {
    if (!code) { showExpired('缺少配对码，请重新扫描板子上的二维码。'); return; }
    fetch('/api/state?code=' + encodeURIComponent(code)).then(function (r) {
      return r.json().then(function (data) { return { status: r.status, data: data }; });
    }).then(function (res) {
      if (!res.data || !res.data.ok) {
        if (res.status === 403 || res.status === 410) { showExpired(res.data && res.data.error); }
        else { setResult('err', '页面加载失败', (res.data && res.data.error) || '请回到板子重新生成二维码'); }
        return;
      }
      var d = res.data;
      renderProviders(d.providers, d.ai || {});
      applyAiState(d.ai || {});
      startCountdown((d.session && d.session.expires_in) || 0);
    }).catch(function () {
      setResult('err', '连不上板子', '请确认手机/电脑和板子在同一个网络，然后刷新页面重试。');
    });
  }

  $('form').addEventListener('submit', saveConfig);
  $('testBtn').addEventListener('click', testConnection);
  $('eyeBtn').addEventListener('click', function () {
    var isPw = inputs.key.type === 'password';
    inputs.key.type = isPw ? 'text' : 'password';
    this.textContent = isPw ? '隐藏' : '显示';
  });
  inputs.endpoint.addEventListener('input', markCustomIfChanged);
  inputs.model.addEventListener('input', markCustomIfChanged);
  $('againBtn').addEventListener('click', function () {
    $('donePanel').classList.add('hide');
    $('form').classList.remove('hide');
    $('footnote').classList.remove('hide');
    clearResult();
    if (!inputs.key.value) { inputs.key.value = ''; }
  });
  boot();
})();
</script>
</body>
</html>
"""