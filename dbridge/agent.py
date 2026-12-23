"""板端 Agent：HTTP 服务，暴露本板工具并接受 Hub 路由或同网对端的同步调用。"""
from __future__ import annotations

import json
import os
import threading
import time
import traceback
import uuid
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import unquote, urlsplit

from .common import (
    BridgeError,
    DEFAULT_AGENT_PORT,
    DEFAULT_HUB_PORT,
    DEFAULT_MAX_DEPTH,
    DEFAULT_TIMEOUT_MS,
    MAX_BODY_BYTES,
    PROTOCOL_VERSION,
    JsonlLogger,
    ReplayCache,
    error_envelope,
    http_request,
    json_text,
    ok_envelope,
    verify_auth_headers,
)
from .ai_setup import AiSetupManager
from .pet_bridge import handle_local_harness, handle_pet_action, handle_pet_get, is_loopback_ip
from .remote import (
    RemoteRegistrar,
    effective_device_name,
    normalize_remote_url,
    persist_remote_config,
    validate_device_id,
    validate_device_name,
)
from .remote_setup import RemoteSetupManager
from .tools import CallContext, ToolSpec, build_tools, context_scope, preload_maix, validate_tool_args


@dataclass
class AgentConfig:
    device_id: str
    token: str
    bind: str = "127.0.0.1"
    port: int = DEFAULT_AGENT_PORT
    hub_url: str = f"http://127.0.0.1:{DEFAULT_HUB_PORT}"
    allowed_callers: list[str] = field(default_factory=list)
    log_file: str | None = None
    harness_tools: list[dict[str, Any]] = field(default_factory=list)
    test_tools: bool = False
    simulate: bool = False
    default_timeout_ms: int = DEFAULT_TIMEOUT_MS
    mode: str = "hub"  # hub：经电脑 Hub 中继；direct：同网直连对端 Agent
    peers: dict[str, str] = field(default_factory=dict)  # direct 模式：peer_id -> http://<lan-ip>:17800
    max_depth: int = DEFAULT_MAX_DEPTH
    ai: dict[str, Any] = field(default_factory=dict)
    pet: dict[str, Any] = field(default_factory=dict)
    device_name: str = ""
    remote_url: str = ""
    config_path: str | None = None

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "AgentConfig":
        device_id = str(data.get("device_id") or "").strip()
        token = str(data.get("token") or "")
        if not device_id:
            raise BridgeError("config_error", "agent config requires device_id")
        if not token:
            raise BridgeError("config_error", "agent config requires token")
        allowed = data.get("allowed_callers") or []
        if not isinstance(allowed, list):
            raise BridgeError("config_error", "allowed_callers must be a list")
        harness = data.get("harness_tools") or []
        if not isinstance(harness, list):
            raise BridgeError("config_error", "harness_tools must be a list")
        mode = str(data.get("mode") or "hub").strip().lower()
        if mode not in ("hub", "direct"):
            raise BridgeError("config_error", "mode must be 'hub' or 'direct'")
        raw_peers = data.get("peers") or {}
        if not isinstance(raw_peers, dict):
            raise BridgeError("config_error", "peers must be an object mapping peer id to url")
        peers: dict[str, str] = {}
        for peer_id, url in raw_peers.items():
            if not isinstance(peer_id, str) or not peer_id.strip() or not isinstance(url, str) or not url.strip():
                raise BridgeError("config_error", "peers must map non-empty peer ids to non-empty urls")
            peers[peer_id.strip()] = url.strip().rstrip("/")
        try:
            max_depth = int(data.get("max_depth", DEFAULT_MAX_DEPTH))
            default_timeout_ms = int(data.get("default_timeout_ms", DEFAULT_TIMEOUT_MS))
        except (TypeError, ValueError):
            raise BridgeError("config_error", "max_depth/default_timeout_ms must be integers") from None
        if max_depth < 1:
            raise BridgeError("config_error", "max_depth must be >= 1")
        if default_timeout_ms < 1:
            raise BridgeError("config_error", "default_timeout_ms must be >= 1")
        raw_ai = data.get("ai")
        if raw_ai is None:
            raw_ai = {}
        if not isinstance(raw_ai, dict):
            raise BridgeError("config_error", "ai must be an object")
        raw_pet = data.get("pet")
        if raw_pet is None:
            raw_pet = {}
        if not isinstance(raw_pet, dict):
            raise BridgeError("config_error", "pet must be an object")
        raw_remote = data.get("remote_url")
        if raw_remote is None:
            raw_remote = ""
        if not isinstance(raw_remote, str):
            raise BridgeError("config_error", "remote_url must be a string")
        remote_url = ""
        if raw_remote.strip():
            try:
                remote_url = normalize_remote_url(raw_remote)
            except BridgeError as exc:
                raise BridgeError("config_error", f"remote_url: {exc.message}") from None
        raw_name = data.get("device_name")
        if raw_name is None:
            raw_name = ""
        if not isinstance(raw_name, str):
            raise BridgeError("config_error", "device_name must be a string")
        device_name = ""
        if raw_name.strip():
            try:
                device_name = validate_device_name(raw_name)
            except BridgeError as exc:
                raise BridgeError("config_error", f"device_name: {exc.message}") from None
        raw_hub = str(data.get("hub_url") or "").strip().rstrip("/")
        hub_url = raw_hub or remote_url or f"http://127.0.0.1:{DEFAULT_HUB_PORT}"
        return cls(
            device_id=device_id,
            token=token,
            bind=str(data.get("bind") or "127.0.0.1"),
            port=int(data.get("port", DEFAULT_AGENT_PORT)),
            hub_url=hub_url,
            allowed_callers=[str(item) for item in allowed],
            log_file=data.get("log_file"),
            harness_tools=harness,
            test_tools=bool(data.get("test_tools", False)),
            simulate=bool(data.get("simulate", False)),
            default_timeout_ms=default_timeout_ms,
            mode=mode,
            peers=peers,
            max_depth=max_depth,
            ai=dict(raw_ai),
            pet=dict(raw_pet),
            device_name=device_name,
            remote_url=remote_url,
        )


class Agent:
    def __init__(self, config: AgentConfig):
        self.config = config
        if config.simulate:
            os.environ["DBRIDGE_SIMULATE"] = "1"
        # 必须在主线程完成 MaixPy 模块导入（其内部会注册 signal）。
        preload_maix()
        self.tools: dict[str, ToolSpec] = build_tools(config.test_tools, ai_config=config.ai, pet_config=config.pet)
        self._pet_engine: Any = None
        self._pet_lock = threading.Lock()
        self.semaphores = {
            name: threading.BoundedSemaphore(max(1, spec.max_concurrency)) for name, spec in self.tools.items()
        }
        self.replay = ReplayCache()
        self.logger = JsonlLogger(config.log_file)
        self.started_mono = time.monotonic()
        self.lock = threading.Lock()
        self.stats: dict[str, Any] = {"requests": 0, "ok": 0, "errors": {}}
        self.harness_map: dict[str, dict[str, Any]] = {}
        for entry in config.harness_tools:
            if isinstance(entry, dict) and entry.get("name") and entry.get("peer") and entry.get("tool"):
                self.harness_map[str(entry["name"])] = entry
        self._server: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None
        self.port = config.port
        self._ui_probe_lock = threading.Lock()
        self._ui_probe_cache: tuple[float, bool] = (0.0, False)
        self.ai_setup = AiSetupManager(self)
        self.remote = RemoteRegistrar(self)
        self.remote_setup = RemoteSetupManager(self)

    # ---------------------------------------------------------------- helpers
    def _count(self, ok: bool, code: str | None = None) -> None:
        with self.lock:
            self.stats["requests"] += 1
            if ok:
                self.stats["ok"] += 1
            elif code:
                errors = self.stats["errors"]
                errors[code] = int(errors.get(code, 0)) + 1

    @property
    def pet_engine(self) -> Any:
        """惰性创建常驻宠物引擎（首次访问宠物接口/工具时才启动状态线程与存档）。"""
        if self.config.pet.get("enabled") is False:
            return None
        if self._pet_engine is None:
            with self._pet_lock:
                if self._pet_engine is None:
                    from .pet_agent import PetEngine

                    self._pet_engine = PetEngine(self, self.config.pet, self.config.ai)
        return self._pet_engine

    def health(self) -> dict[str, Any]:
        data = {
            "ok": True,
            "service": "devicebridge-agent",
            "protocol": PROTOCOL_VERSION,
            "device_id": self.config.device_id,
            "device_name": effective_device_name(self.config),
            "remote_url": self.config.remote_url,
            "remote": self.remote.snapshot(),
            "pid": os.getpid(),
            "port": self.port,
            "uptime_s": round(time.monotonic() - self.started_mono, 1),
            "tools": sorted(self.tools),
            "harness_tools": sorted(self.harness_map),
            "simulated": self.config.simulate,
            "mode": self.config.mode,
        }
        if self.config.mode == "direct":
            data["peers"] = sorted(self.config.peers)
        return data

    def _direct_link_online(self) -> bool:
        """直连模式：探测已配置的对端 Agent /health，结果短缓存避免重复等待。"""
        urls = [url for url in self.config.peers.values() if url]
        if not urls:
            return False
        now = time.monotonic()
        with self._ui_probe_lock:
            cached_at, cached_ok = self._ui_probe_cache
            if now - cached_at < 1.0:
                return cached_ok
        online = False
        for url in urls:
            try:
                status, data = http_request("GET", url.rstrip("/") + "/health", None, timeout=0.8)
                if status == 200 and isinstance(data, dict) and bool(data.get("ok")):
                    online = True
                    break
            except BridgeError:
                continue
        with self._ui_probe_lock:
            self._ui_probe_cache = (time.monotonic(), online)
        return online

    def ui_status(self) -> dict[str, Any]:
        """给板端可视化应用使用的本机安全摘要（不包含 token 等敏感配置）。"""
        peers = sorted(
            {str(entry["peer"]) for entry in self.harness_map.values() if entry.get("peer")}
            | set(self.config.peers)
        )
        if self.config.mode == "direct":
            link_online = self._direct_link_online()
            return {
                "ok": True,
                "device_id": self.config.device_id,
                "device_name": effective_device_name(self.config),
                "mode": "direct",
                "hub_online": False,
                "link_online": link_online,
                "peers": peers,
                "remote": self.remote.snapshot(),
                "tools": sorted(self.tools),
                "harness_tools": sorted(self.harness_map),
                "test_tools": self.config.test_tools,
                "simulated": self.config.simulate,
            }
        hub_online = False
        try:
            status, data = http_request("GET", self.config.hub_url.rstrip("/") + "/health", None, timeout=0.8)
            hub_online = status == 200 and isinstance(data, dict) and bool(data.get("ok"))
        except BridgeError:
            hub_online = False
        return {
            "ok": True,
            "device_id": self.config.device_id,
            "device_name": effective_device_name(self.config),
            "mode": "hub",
            "hub_online": hub_online,
            "link_online": hub_online,
            "hub_url": self.config.hub_url,
            "peers": peers,
            "remote": self.remote.snapshot(),
            "tools": sorted(self.tools),
            "harness_tools": sorted(self.harness_map),
            "test_tools": self.config.test_tools,
            "simulated": self.config.simulate,
        }

    # ------------------------------------------------------------ remote config
    def apply_remote_config(
        self,
        *,
        server: Any = None,
        device_id: Any = None,
        device_name: Any = None,
        clear: bool = False,
    ) -> dict[str, Any]:
        """热更新远端配置并写回 agent.json；不打印、不修改 token。"""
        if clear:
            return self.clear_remote_config()
        if server is None:
            raise BridgeError("invalid_remote_url", "缺少远端服务器地址", http_status=400)
        normalized = normalize_remote_url(server)
        did_raw = device_id if isinstance(device_id, str) and device_id.strip() else self.config.device_id
        did = validate_device_id(did_raw)
        old_id = self.config.device_id
        name_raw = (
            device_name
            if isinstance(device_name, str) and device_name.strip()
            else effective_device_name(self.config)
        )
        dname = validate_device_name(name_raw)
        if self.config.config_path:
            persist_remote_config(
                self.config.config_path,
                server=normalized,
                device_id=did,
                device_name=dname,
            )
        self.config.device_id = did
        self.config.device_name = dname
        self.config.remote_url = normalized
        self.config.hub_url = normalized
        if did != old_id and self._pet_engine is not None:
            try:
                self._pet_engine.device_id = did
            except Exception:  # noqa: BLE001
                pass
        self.remote.config_changed()
        self.logger.log(
            {
                "event": "remote_config_changed",
                "device": did,
                "device_name": dname,
                "server": normalized,
            }
        )
        return self.remote.snapshot()

    def clear_remote_config(self) -> dict[str, Any]:
        if self.config.config_path:
            persist_remote_config(self.config.config_path, clear=True)
        old_remote = self.config.remote_url
        self.config.remote_url = ""
        if old_remote and self.config.hub_url.rstrip("/") == old_remote.rstrip("/"):
            self.config.hub_url = f"http://127.0.0.1:{DEFAULT_HUB_PORT}"
        self.remote.config_changed()
        self.logger.log({"event": "remote_config_cleared", "device": self.config.device_id})
        return self.remote.snapshot()

    def local_ai_chat(self, arguments: dict[str, Any]) -> Any:
        """板端 App 调用本机 AI 助手；不走网络鉴权，只接受 127.0.0.1 请求。"""
        spec = self.tools.get("ai.chat")
        if spec is None:
            raise BridgeError("unknown_tool", "ai.chat tool is not available")
        validate_tool_args(spec, arguments)
        semaphore = self.semaphores["ai.chat"]
        if not semaphore.acquire(blocking=False):
            raise BridgeError("busy", f"tool ai.chat on device {self.config.device_id} is busy")
        started = time.monotonic()
        try:
            ctx = CallContext(
                device_id=self.config.device_id,
                trace_id=uuid.uuid4().hex,
                request_id=uuid.uuid4().hex,
                caller="local",
                chain=[],
                budget_ms=self.config.default_timeout_ms,
                hub_url=self.config.hub_url,
                token=self.config.token,
                forward=self._nested_direct_call if self.config.mode == "direct" else None,
                agent=self,
            )
            with context_scope(ctx):
                result = spec.handler(arguments, ctx)
            elapsed = round((time.monotonic() - started) * 1000.0, 2)
            self.logger.log(
                {
                    "event": "local_ai_chat",
                    "device": self.config.device_id,
                    "ok": True,
                    "elapsed_ms": elapsed,
                }
            )
            return result
        except BridgeError as exc:
            self.logger.log(
                {
                    "event": "local_ai_chat",
                    "device": self.config.device_id,
                    "ok": False,
                    "code": exc.code,
                    "elapsed_ms": round((time.monotonic() - started) * 1000.0, 2),
                }
            )
            raise
        finally:
            semaphore.release()

    def _check_caller(self, auth_device: str) -> None:
        allowed = self.config.allowed_callers
        if allowed and auth_device not in allowed:
            raise BridgeError("forbidden", f"caller {auth_device} is not allowed on device {self.config.device_id}", http_status=403)

    # ------------------------------------------------------------- call logic
    def execute_tool(self, body: dict[str, Any], auth_device: str) -> dict[str, Any]:
        started = time.monotonic()
        trace_id = str(body.get("trace_id") or uuid.uuid4().hex)
        request_id = str(body.get("request_id") or uuid.uuid4().hex)
        tool_name = body.get("tool")
        arguments = body.get("arguments", {})
        # 直连模式下调用方身份来自 HMAC 签名，不能由请求体里的 caller 冒充。
        caller = auth_device if self.config.mode == "direct" else str(body.get("caller") or auth_device or "")
        chain = body.get("chain") or []
        raw_timeout = body.get("timeout_ms", self.config.default_timeout_ms)
        meta = {
            "trace_id": trace_id,
            "request_id": request_id,
            "device": self.config.device_id,
            "tool": tool_name,
            "caller": caller,
        }
        code: str | None = None
        try:
            self._check_caller(auth_device)
            if not isinstance(tool_name, str) or not tool_name:
                raise BridgeError("invalid_request", "tool is required")
            spec = self.tools.get(tool_name)
            if spec is None:
                raise BridgeError("unknown_tool", f"unknown tool: {tool_name}")
            validate_tool_args(spec, arguments)
            if isinstance(raw_timeout, bool) or not isinstance(raw_timeout, (int, float)):
                raise BridgeError("invalid_request", "timeout_ms must be a number")
            timeout_ms = int(raw_timeout)
            if timeout_ms <= 0:
                raise BridgeError("timeout", "timeout budget exhausted")
            if not isinstance(chain, list) or not all(isinstance(item, str) for item in chain):
                raise BridgeError("invalid_request", "chain must be a list of strings")
            if self.config.mode == "direct" and chain:
                if len(chain) != len(set(chain)):
                    raise BridgeError(
                        "loop_detected",
                        f"loop detected in direct call chain: {chain}",
                        details={"chain": chain},
                    )
                if len(chain) > self.config.max_depth:
                    raise BridgeError(
                        "depth_exceeded",
                        f"call chain depth {len(chain)} exceeds limit {self.config.max_depth}",
                        details={"chain": chain, "max_depth": self.config.max_depth},
                    )
            semaphore = self.semaphores[tool_name]
            if not semaphore.acquire(blocking=False):
                raise BridgeError("busy", f"tool {tool_name} on device {self.config.device_id} is busy")
            try:
                ctx = CallContext(
                    device_id=self.config.device_id,
                    trace_id=trace_id,
                    request_id=request_id,
                    caller=caller,
                    chain=list(chain),
                    budget_ms=timeout_ms,
                    hub_url=self.config.hub_url,
                    token=self.config.token,
                    forward=self._nested_direct_call if self.config.mode == "direct" else None,
                    agent=self,
                )
                with context_scope(ctx):
                    result = spec.handler(arguments, ctx)
            finally:
                semaphore.release()
            elapsed = round((time.monotonic() - started) * 1000.0, 2)
            self._count(True)
            self.logger.log(
                {
                    "event": "agent_call",
                    "trace_id": trace_id,
                    "request_id": request_id,
                    "caller": caller,
                    "device": self.config.device_id,
                    "tool": tool_name,
                    "ok": True,
                    "elapsed_ms": elapsed,
                }
            )
            return ok_envelope(result, elapsed_ms=elapsed, **meta)
        except BridgeError as exc:
            code = exc.code
            elapsed = round((time.monotonic() - started) * 1000.0, 2)
            self._count(False, code)
            self.logger.log(
                {
                    "event": "agent_call",
                    "trace_id": trace_id,
                    "request_id": request_id,
                    "caller": caller,
                    "device": self.config.device_id,
                    "tool": tool_name if isinstance(tool_name, str) else None,
                    "ok": False,
                    "code": code,
                    "elapsed_ms": elapsed,
                }
            )
            data = error_envelope(code, exc.message, details=exc.details, elapsed_ms=elapsed, **meta)
            data["_http_status"] = exc.http_status
            return data
        except Exception as exc:  # noqa: BLE001
            code = "tool_error"
            elapsed = round((time.monotonic() - started) * 1000.0, 2)
            self._count(False, code)
            self.logger.log(
                {
                    "event": "agent_call",
                    "trace_id": trace_id,
                    "request_id": request_id,
                    "caller": caller,
                    "device": self.config.device_id,
                    "tool": tool_name if isinstance(tool_name, str) else None,
                    "ok": False,
                    "code": code,
                    "elapsed_ms": elapsed,
                    "detail": f"{type(exc).__name__}: {exc}",
                    "traceback": traceback.format_exc(limit=4),
                }
            )
            data = error_envelope(
                code,
                f"{type(exc).__name__}: {exc}",
                elapsed_ms=elapsed,
                **meta,
            )
            data["_http_status"] = 200
            return data

    def _prepare_direct_chain(self, target: str, tool: str, base_chain: list[str] | None) -> list[str]:
        chain = list(base_chain or [])
        if not all(isinstance(item, str) for item in chain):
            raise BridgeError("invalid_request", "chain must be a list of strings")
        if len(chain) != len(set(chain)):
            raise BridgeError("loop_detected", f"loop detected in direct call chain: {chain}", details={"chain": chain})
        frame = f"{target}:{tool}"
        if frame in chain:
            raise BridgeError(
                "loop_detected",
                f"loop detected: {frame} is already in chain",
                details={"chain": chain + [frame]},
            )
        chain = chain + [frame]
        if len(chain) > self.config.max_depth:
            raise BridgeError(
                "depth_exceeded",
                f"call chain depth {len(chain)} exceeds limit {self.config.max_depth}",
                details={"chain": chain, "max_depth": self.config.max_depth},
            )
        return chain

    def _call_peer_direct(
        self,
        target: str,
        tool: str,
        arguments: dict[str, Any],
        timeout_ms: int,
        *,
        chain: list[str] | None = None,
        trace_id: str | None = None,
        request_id: str | None = None,
    ) -> dict[str, Any]:
        url = self.config.peers.get(target)
        if not url:
            raise BridgeError(
                "unknown_target",
                f"unknown direct peer: {target}",
                details={"peers": sorted(self.config.peers)},
            )
        trace_id = str(trace_id or uuid.uuid4().hex)
        request_id = str(request_id or uuid.uuid4().hex)
        full_chain = self._prepare_direct_chain(target, tool, chain)
        started = time.monotonic()
        payload = {
            "tool": tool,
            "arguments": arguments,
            "timeout_ms": int(timeout_ms),
            "request_id": request_id,
            "trace_id": trace_id,
            "chain": full_chain,
            "depth": len(full_chain),
            "caller": self.config.device_id,
        }
        try:
            status, data = http_request(
                "POST",
                url.rstrip("/") + "/call",
                payload,
                token=self.config.token,
                device=self.config.device_id,
                timeout=max(0.05, timeout_ms / 1000.0 + 0.2),
            )
        except BridgeError as exc:
            if exc.code == "timeout":
                raise BridgeError(
                    "timeout",
                    f"direct call {self.config.device_id} -> {target}:{tool} timed out after {timeout_ms} ms",
                ) from None
            raise BridgeError("unavailable", f"target device {target} unavailable: {exc.message}") from None
        if not isinstance(data, dict):
            raise BridgeError("bad_gateway", f"agent {target} returned HTTP {status}")
        elapsed = round((time.monotonic() - started) * 1000.0, 2)
        meta = {
            "elapsed_ms": elapsed,
            "trace_id": trace_id,
            "request_id": request_id,
            "caller": self.config.device_id,
            "callee": target,
            "tool": tool,
            "chain": full_chain,
            "depth": len(full_chain),
        }
        if status == 200 and data.get("ok"):
            return ok_envelope(data.get("result"), **meta)
        err = data.get("error") if isinstance(data.get("error"), dict) else {}
        raise BridgeError(
            str(err.get("code") or f"http_{status}"),
            str(err.get("message") or f"agent {target} returned HTTP {status}"),
            details=err.get("details"),
        )

    def _nested_direct_call(
        self,
        target: str,
        tool: str,
        arguments: dict[str, Any],
        timeout_ms: int,
        chain: list[str],
        trace_id: str,
    ) -> dict[str, Any]:
        """供 relay 等测试工具在直连模式下继续向对端发起嵌套调用。"""
        return self._call_peer_direct(target, tool, arguments, timeout_ms, chain=chain, trace_id=trace_id)

    def call_peer(
        self,
        target: str,
        tool: str,
        arguments: dict[str, Any],
        timeout_ms: int,
        *,
        chain: list[str] | None = None,
        trace_id: str | None = None,
        request_id: str | None = None,
    ) -> dict[str, Any]:
        if self.config.mode == "direct":
            return self._call_peer_direct(target, tool, arguments, timeout_ms, chain=chain, trace_id=trace_id, request_id=request_id)
        return self.call_peer_via_hub(target, tool, arguments, timeout_ms, chain=chain, trace_id=trace_id, request_id=request_id)

    def call_peer_via_hub(
        self,
        target: str,
        tool: str,
        arguments: dict[str, Any],
        timeout_ms: int,
        *,
        chain: list[str] | None = None,
        trace_id: str | None = None,
        request_id: str | None = None,
    ) -> dict[str, Any]:
        trace_id = str(trace_id or uuid.uuid4().hex)
        payload = {
            "target": target,
            "tool": tool,
            "arguments": arguments,
            "timeout_ms": timeout_ms,
            "request_id": str(request_id or uuid.uuid4().hex),
            "trace_id": trace_id,
            "chain": list(chain or []),
            "caller_device": self.config.device_id,
        }
        status, data = http_request(
            "POST",
            self.config.hub_url.rstrip("/") + "/call",
            payload,
            token=self.config.token,
            device=self.config.device_id,
            timeout=timeout_ms / 1000.0 + 1.0,
        )
        if not isinstance(data, dict):
            raise BridgeError("bad_gateway", f"hub returned HTTP {status}")
        if status != 200 or not data.get("ok"):
            err = data.get("error") if isinstance(data.get("error"), dict) else {}
            raise BridgeError(str(err.get("code") or "bad_gateway"), str(err.get("message") or f"hub returned HTTP {status}"), details=err.get("details"))
        return data

    # ----------------------------------------------------------- server mgmt
    def make_server(self) -> ThreadingHTTPServer:
        server = ThreadingHTTPServer((self.config.bind, self.config.port), _make_handler(self))
        server.daemon_threads = True
        self._server = server
        self.port = int(server.server_address[1])
        return server

    def start_background(self) -> int:
        server = self.make_server()
        self._thread = threading.Thread(target=server.serve_forever, name=f"agent-{self.config.device_id}", daemon=True)
        self._thread.start()
        self.remote.start()
        return self.port

    def serve_forever(self) -> None:
        server = self.make_server()
        self.remote.start()
        print(json_text({"event": "agent_started", "device_id": self.config.device_id, "bind": self.config.bind, "port": self.port, "tools": sorted(self.tools)}), flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
        finally:
            server.server_close()

    def shutdown(self) -> None:
        try:
            self.remote.stop()
            self.remote_setup.close()
        except Exception:
            pass
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
            self._server = None
        if self._thread is not None:
            self._thread.join(timeout=3)
            self._thread = None
        with self._pet_lock:
            eng, self._pet_engine = self._pet_engine, None
        if eng is not None:
            try:
                eng.close()
            except Exception:
                pass
        try:
            self.ai_setup.close()
        except Exception:
            pass


def _make_handler(agent: Agent) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        server_version = "DeviceBridgeAgent/" + PROTOCOL_VERSION

        def log_message(self, fmt: str, *args: Any) -> None:  # noqa: A003
            return

        def _send_json(self, status: int, payload: Any) -> None:
            try:
                body = json_text(payload).encode("utf-8")
            except TypeError:
                # 兜底：任何非 JSON 原生类型（如 bytes）转成字符串，避免一个响应把连接直接打崩
                body = json.dumps(payload, ensure_ascii=False, default=str).encode("utf-8")
            try:
                self.send_response(status)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Connection", "close")
                self.end_headers()
                self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError, OSError):
                pass
            finally:
                self.close_connection = True

        def _send_error(self, code: str, message: str, *, status: int = 200, details: Any = None) -> None:
            self._send_json(status, error_envelope(code, message, details=details))

        def _read_body(self) -> bytes:
            raw_len = self.headers.get("Content-Length")
            if raw_len is None:
                return b""
            try:
                length = int(raw_len)
            except ValueError:
                raise BridgeError("invalid_request", "bad Content-Length", http_status=400) from None
            if length < 0 or length > MAX_BODY_BYTES:
                raise BridgeError("invalid_request", f"request body too large (limit {MAX_BODY_BYTES})", http_status=413)
            return self.rfile.read(length) if length else b""

        def _parse_json(self, body: bytes) -> Any:
            if not body:
                return {}
            try:
                return json.loads(body.decode("utf-8"))
            except (ValueError, UnicodeDecodeError):
                raise BridgeError("invalid_request", "request body must be valid JSON", http_status=400) from None

        def _authenticate(self, method: str, path: str, body: bytes) -> str | None:
            device, reason = verify_auth_headers(agent.config.token, method, path, body, self.headers, agent.replay)
            if device is None:
                self._send_error("unauthorized", f"authentication failed: {reason}", status=401)
                return None
            return device

        def do_GET(self) -> None:  # noqa: N802
            path = urlsplit(self.path).path
            if path == "/health":
                self._send_json(200, agent.health())
                return
            if path == "/ui/status":
                remote = self.client_address[0] if self.client_address else ""
                if remote not in ("127.0.0.1", "::1"):
                    self._send_error("forbidden", "ui status is localhost only", status=403)
                    return
                self._send_json(200, agent.ui_status())
                return
            if path in ("/pet/status", "/pet/events", "/pet/tools", "/pet/tasks"):
                remote = self.client_address[0] if self.client_address else ""
                if not is_loopback_ip(remote):
                    self._send_error("forbidden", "pet endpoints are localhost only", status=403)
                    return
                status, payload = handle_pet_get(agent, path, urlsplit(self.path).query)
                self._send_json(status, payload)
                return
            device = self._authenticate("GET", self.path, b"")
            if device is None:
                return
            if path == "/tools":
                self._send_json(200, ok_envelope([spec.descriptor() for spec in agent.tools.values()]))
            elif path == "/stats":
                with agent.lock:
                    stats = json.loads(json_text(agent.stats))
                self._send_json(200, ok_envelope(stats))
            else:
                self._send_error("not_found", f"unknown path: {path}", status=404)

        def do_POST(self) -> None:  # noqa: N802
            path = urlsplit(self.path).path
            try:
                body = self._read_body()
            except BridgeError as exc:
                self._send_error(exc.code, exc.message, status=exc.http_status)
                return
            if path == "/pet/action" or path.startswith("/harness/local/"):
                self._handle_pet_local(path, body)
                return
            if path == "/remote/config":
                self._handle_remote_config(body)
                return
            if path.startswith("/harness/"):
                self._handle_harness(path, body)
                return
            if path == "/ai/chat":
                self._handle_local_ai(body)
                return
            device = self._authenticate("POST", self.path, body)
            if device is None:
                return
            if path == "/call":
                try:
                    data = self._parse_json(body)
                except BridgeError as exc:
                    self._send_error(exc.code, exc.message, status=exc.http_status)
                    return
                if not isinstance(data, dict):
                    self._send_error("invalid_request", "request body must be a JSON object", status=400)
                    return
                result = agent.execute_tool(data, device)
                status = int(result.pop("_http_status", 200))
                self._send_json(status, result)
            else:
                self._send_error("not_found", f"unknown path: {path}", status=404)

        def _handle_remote_config(self, body: bytes) -> None:
            remote = self.client_address[0] if self.client_address else ""
            if not is_loopback_ip(remote):
                self._send_error("forbidden", "remote config endpoint is localhost only", status=403)
                return
            try:
                data = self._parse_json(body)
            except BridgeError as exc:
                self._send_error(exc.code, exc.message, status=exc.http_status)
                return
            if not isinstance(data, dict):
                self._send_error("invalid_request", "request body must be a JSON object", status=400)
                return
            try:
                clear = bool(data.get("clear", False))
                snapshot = agent.apply_remote_config(
                    server=data.get("server"),
                    device_id=data.get("device_id"),
                    device_name=data.get("device_name"),
                    clear=clear,
                )
                if not clear and snapshot.get("configured"):
                    agent.remote.register_once()
                    snapshot = agent.remote.snapshot()
            except BridgeError as exc:
                status = exc.http_status if 400 <= exc.http_status < 500 else 200
                self._send_json(status, error_envelope(exc.code, exc.message, details=exc.details))
                return
            self._send_json(200, ok_envelope(snapshot))

        def _handle_local_ai(self, body: bytes) -> None:
            remote = self.client_address[0] if self.client_address else ""
            if remote not in ("127.0.0.1", "::1"):
                self._send_error("forbidden", "ai chat endpoint is localhost only", status=403)
                return
            try:
                data = self._parse_json(body)
            except BridgeError as exc:
                self._send_error(exc.code, exc.message, status=exc.http_status)
                return
            if not isinstance(data, dict):
                self._send_error("invalid_request", "request body must be a JSON object", status=400)
                return
            try:
                result = agent.local_ai_chat(data)
            except BridgeError as exc:
                self._send_json(200, error_envelope(exc.code, exc.message, details=exc.details))
                return
            self._send_json(200, ok_envelope(result))

        def _handle_pet_local(self, path: str, body: bytes) -> None:
            remote = self.client_address[0] if self.client_address else ""
            if not is_loopback_ip(remote):
                self._send_error("forbidden", "pet endpoints are localhost only", status=403)
                return
            try:
                data = self._parse_json(body)
            except BridgeError as exc:
                if path.startswith("/harness/local/"):
                    self._send_text(200, f"ERROR[{exc.code}]: {exc.message}")
                else:
                    self._send_json(200, {"ok": False, "code": exc.code, "error": exc.message, "reply": exc.message})
                return
            if data is None:
                data = {}
            if path == "/pet/action":
                status, payload = handle_pet_action(agent, data)
                self._send_json(status, payload)
                return
            self._send_text(200, handle_local_harness(agent, path, data))

        def _handle_harness(self, path: str, body: bytes) -> None:
            remote = self.client_address[0] if self.client_address else ""
            if remote not in ("127.0.0.1", "::1"):
                self._send_error("forbidden", "harness endpoint is localhost only", status=403)
                return
            alias = unquote(path[len("/harness/") :]).strip("/")
            entry = agent.harness_map.get(alias)
            if entry is None:
                self._send_error("unknown_tool", f"unknown harness tool: {alias}", status=404)
                return
            try:
                data = self._parse_json(body)
            except BridgeError as exc:
                self._send_json(200, {"error": exc.message})
                return
            if data is None:
                data = {}
            if not isinstance(data, dict):
                self._send_json(200, {"error": "arguments must be a JSON object"})
                return
            timeout_ms = int(entry.get("timeout_ms") or agent.config.default_timeout_ms)
            try:
                response = agent.call_peer(str(entry["peer"]), str(entry["tool"]), data, timeout_ms)
                # Harness 会把响应正文回填给模型；只返回结果本身的 JSON 文本。
                payload = response.get("result")
                text = json_text(payload) if not isinstance(payload, str) else payload
                self._send_text(200, text)
            except BridgeError as exc:
                self._send_text(200, f"ERROR[{exc.code}]: {exc.message}")

        def _send_text(self, status: int, text: str) -> None:
            body = text.encode("utf-8")
            try:
                self.send_response(status)
                self.send_header("Content-Type", "text/plain; charset=utf-8")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Connection", "close")
                self.end_headers()
                self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError, OSError):
                pass
            finally:
                self.close_connection = True

    return Handler