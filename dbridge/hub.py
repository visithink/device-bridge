"""电脑 Hub：设备注册表、同步路由、ACL、链路保护、日志与统计。"""
from __future__ import annotations

import json
import threading
import time
import uuid
from collections import deque
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, unquote, urlsplit

from .remote import RemoteRegistry

from .common import (
    BridgeError,
    DEFAULT_HUB_PORT,
    DEFAULT_MAX_DEPTH,
    DEFAULT_TIMEOUT_MS,
    MAX_BODY_BYTES,
    MAX_TIMEOUT_MS,
    PROTOCOL_VERSION,
    JsonlLogger,
    ReplayCache,
    error_envelope,
    http_request,
    json_text,
    ok_envelope,
    verify_auth_headers,
)


@dataclass
class HubConfig:
    token: str
    bind: str = "127.0.0.1"
    port: int = DEFAULT_HUB_PORT
    devices: dict[str, dict[str, Any]] = field(default_factory=dict)
    allow: dict[str, list[str]] = field(default_factory=dict)
    max_depth: int = DEFAULT_MAX_DEPTH
    default_timeout_ms: int = DEFAULT_TIMEOUT_MS
    max_timeout_ms: int = MAX_TIMEOUT_MS
    log_file: str | None = None
    registry_file: str | None = None
    agent_port: int = 17800
    use_tunnels: bool = True

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "HubConfig":
        token = str(data.get("token") or "")
        if not token:
            raise BridgeError("config_error", "hub config requires token")
        devices = data.get("devices")
        if devices is None:
            devices = {}
        allow = data.get("allow") or {}
        if not isinstance(devices, dict):
            raise BridgeError("config_error", "hub devices must be an object")
        if not isinstance(allow, dict):
            raise BridgeError("config_error", "allow must be an object mapping caller -> [targets]")
        cleaned_devices: dict[str, dict[str, Any]] = {}
        for dev_id, raw in devices.items():
            if not isinstance(raw, dict):
                raise BridgeError("config_error", f"device {dev_id} must be an object")
            ssh = raw.get("ssh")
            url = raw.get("url")
            if ssh is not None and not isinstance(ssh, dict):
                raise BridgeError("config_error", f"device {dev_id} ssh must be an object")
            if ssh and "host" in ssh:
                if "local_port" not in ssh:
                    raise BridgeError("config_error", f"device {dev_id} ssh requires local_port")
            elif not url:
                raise BridgeError("config_error", f"device {dev_id} requires url or ssh.host")
            cleaned_devices[str(dev_id)] = raw
        cleaned_allow: dict[str, list[str]] = {}
        for caller, targets in allow.items():
            if not isinstance(targets, list):
                raise BridgeError("config_error", f"allow[{caller}] must be a list")
            cleaned_allow[str(caller)] = [str(item) for item in targets]
        return cls(
            token=token,
            bind=str(data.get("bind") or "127.0.0.1"),
            port=int(data.get("port", DEFAULT_HUB_PORT)),
            devices=cleaned_devices,
            allow=cleaned_allow,
            max_depth=int(data.get("max_depth", DEFAULT_MAX_DEPTH)),
            default_timeout_ms=int(data.get("default_timeout_ms", DEFAULT_TIMEOUT_MS)),
            max_timeout_ms=int(data.get("max_timeout_ms", MAX_TIMEOUT_MS)),
            log_file=data.get("log_file"),
            registry_file=data.get("registry_file"),
            agent_port=int(data.get("agent_port", 17800)),
            use_tunnels=bool(data.get("use_tunnels", True)),
        )


class Hub:
    def __init__(self, config: HubConfig):
        self.config = config
        self.device_urls: dict[str, str] = {}
        for dev_id, raw in config.devices.items():
            ssh = raw.get("ssh") or {}
            if ssh.get("host") and ssh.get("local_port"):
                self.device_urls[dev_id] = f"http://127.0.0.1:{int(ssh['local_port'])}"
            else:
                self.device_urls[dev_id] = str(raw["url"]).rstrip("/")
        self.replay = ReplayCache()
        self.logger = JsonlLogger(config.log_file)
        registry_path = config.registry_file
        if not registry_path and config.log_file:
            registry_path = str(Path(config.log_file).with_name("devices.json"))
        self.registry = RemoteRegistry(registry_path)
        self.started_mono = time.monotonic()
        self.lock = threading.Lock()
        self.stats: dict[str, Any] = {"calls": 0, "ok": 0, "errors": {}, "by_target": {}}
        self.recent: deque[dict[str, Any]] = deque(maxlen=100)
        self._server: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None
        self.port = config.port

    # ---------------------------------------------------------------- helpers
    def _update_stats(self, target: str, ok: bool, code: str | None, elapsed_ms: float) -> None:
        with self.lock:
            self.stats["calls"] += 1
            if ok:
                self.stats["ok"] += 1
            elif code:
                errors = self.stats["errors"]
                errors[code] = int(errors.get(code, 0)) + 1
            entry = self.stats["by_target"].setdefault(
                target, {"calls": 0, "ok": 0, "errors": {}, "last_elapsed_ms": None}
            )
            entry["calls"] += 1
            if ok:
                entry["ok"] += 1
            elif code:
                entry["errors"][code] = int(entry["errors"].get(code, 0)) + 1
            entry["last_elapsed_ms"] = elapsed_ms

    def health(self) -> dict[str, Any]:
        return {
            "ok": True,
            "service": "devicebridge-hub",
            "protocol": PROTOCOL_VERSION,
            "pid": __import__("os").getpid(),
            "uptime_s": round(time.monotonic() - self.started_mono, 1),
            "devices": {
                dev_id: {"url": self.device_urls[dev_id], "ssh": bool((raw.get("ssh") or {}).get("host"))}
                for dev_id, raw in self.config.devices.items()
            },
            "port": self.port,
            "remote_count": self.registry.count,
        }

    def register_remote(self, body: dict[str, Any]) -> dict[str, Any]:
        """设备注册/心跳（免鉴权）：由 RemoteRegistry 强制 device_id 与名称唯一。"""
        if not isinstance(body, dict):
            raise BridgeError("invalid_request", "request body must be a JSON object", http_status=400)
        device_id = body.get("device_id")
        name = body.get("name")
        if name is None:
            name = body.get("device_name")
        try:
            result = self.registry.register(device_id, name)
        except BridgeError as exc:
            self.logger.log(
                {
                    "event": "remote_register",
                    "ok": False,
                    "device_id": device_id if isinstance(device_id, str) else None,
                    "name": name if isinstance(name, str) else None,
                    "code": exc.code,
                    "message": exc.message,
                }
            )
            raise
        self.logger.log(
            {
                "event": "remote_register",
                "ok": True,
                "device_id": result["device"]["device_id"],
                "name": result["device"]["name"],
                "created": bool(result.get("created")),
            }
        )
        return result

    def _known_callers(self) -> set[str]:
        return set(self.config.allow) | {"pc"}

    # ------------------------------------------------------------- call route
    def route(self, body: dict[str, Any], auth_device: str) -> dict[str, Any]:
        started = time.monotonic()
        trace_id = str(body.get("trace_id") or uuid.uuid4().hex)
        request_id = str(body.get("request_id") or uuid.uuid4().hex)
        target = body.get("target")
        tool = body.get("tool")
        caller = auth_device
        meta = {
            "trace_id": trace_id,
            "request_id": request_id,
            "caller": caller,
            "callee": target if isinstance(target, str) else None,
            "tool": tool if isinstance(tool, str) else None,
        }
        code: str | None = None
        chain: list[str] = []
        try:
            if caller not in self._known_callers():
                raise BridgeError("unauthorized", f"unknown caller device: {caller}", http_status=401)
            if not isinstance(target, str) or not target:
                raise BridgeError("invalid_request", "target is required", http_status=400)
            if not isinstance(tool, str) or not tool:
                raise BridgeError("invalid_request", "tool is required", http_status=400)
            arguments = body.get("arguments", {})
            if not isinstance(arguments, dict):
                raise BridgeError("invalid_args", "arguments must be an object")
            if target not in self.config.devices:
                raise BridgeError("unknown_target", f"unknown target device: {target}", http_status=404)
            allowed = self.config.allow.get(caller, [])
            if target not in allowed:
                raise BridgeError(
                    "forbidden",
                    f"device {caller} is not allowed to call {target}",
                    details={"caller": caller, "target": target, "allow": allowed},
                    http_status=403,
                )
            raw_chain = body.get("chain") or []
            if not isinstance(raw_chain, list) or not all(isinstance(item, str) for item in raw_chain):
                raise BridgeError("invalid_request", "chain must be a list of strings")
            chain = list(raw_chain)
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
            raw_timeout = body.get("timeout_ms")
            if raw_timeout is None:
                timeout_ms = self.config.default_timeout_ms
            else:
                if isinstance(raw_timeout, bool) or not isinstance(raw_timeout, (int, float)):
                    raise BridgeError("invalid_request", "timeout_ms must be a number", http_status=400)
                timeout_ms = int(raw_timeout)
            timeout_ms = max(1, min(timeout_ms, self.config.max_timeout_ms))
            deadline = started + timeout_ms / 1000.0
            remaining_ms = max(1, int((deadline - time.monotonic()) * 1000))
            forward = {
                "tool": tool,
                "arguments": arguments,
                "timeout_ms": remaining_ms,
                "budget_ms": remaining_ms,
                "request_id": request_id,
                "trace_id": trace_id,
                "chain": chain,
                "depth": len(chain),
                "caller": caller,
            }
            url = self.device_urls[target] + "/call"
            try:
                status, data = http_request(
                    "POST",
                    url,
                    forward,
                    token=self.config.token,
                    device="hub",
                    timeout=max(0.05, deadline - time.monotonic()),
                    extra_headers={"X-DBridge-Caller": caller},
                )
            except BridgeError as exc:
                if exc.code == "timeout":
                    raise BridgeError(
                        "timeout",
                        f"call {caller} -> {target}:{tool} timed out after {timeout_ms} ms",
                    ) from None
                raise BridgeError(
                    "unavailable",
                    f"target device {target} unavailable: {exc.message}",
                ) from None
            if not isinstance(data, dict):
                raise BridgeError("bad_gateway", f"agent {target} returned HTTP {status}")
            elapsed = round((time.monotonic() - started) * 1000.0, 2)
            extra_meta = {
                "elapsed_ms": elapsed,
                "trace_id": trace_id,
                "request_id": request_id,
                "caller": caller,
                "callee": target,
                "tool": tool,
                "chain": chain,
                "depth": len(chain),
            }
            if status == 200 and data.get("ok"):
                result = data.get("result")
                self._update_stats(target, True, None, elapsed)
                self._remember(trace_id, request_id, caller, target, tool, chain, True, None, elapsed)
                return ok_envelope(result, **extra_meta)
            err = data.get("error") if isinstance(data.get("error"), dict) else {}
            code = str(err.get("code") or f"http_{status}")
            message = str(err.get("message") or f"agent {target} returned HTTP {status}")
            details = err.get("details")
            self._update_stats(target, False, code, elapsed)
            self._remember(trace_id, request_id, caller, target, tool, chain, False, code, elapsed)
            envelope = error_envelope(code, message, details=details, **extra_meta)
            envelope["_http_status"] = 200
            return envelope
        except BridgeError as exc:
            code = exc.code
            elapsed = round((time.monotonic() - started) * 1000.0, 2)
            target_key = target if isinstance(target, str) and target in self.config.devices else "_hub"
            self._update_stats(target_key, False, code, elapsed)
            self._remember(trace_id, request_id, caller, target if isinstance(target, str) else None, tool if isinstance(tool, str) else None, chain, False, code, elapsed)
            envelope = error_envelope(exc.code, exc.message, details=exc.details, elapsed_ms=elapsed, chain=chain or None, **meta)
            envelope["_http_status"] = exc.http_status
            return envelope

    def _remember(
        self,
        trace_id: str,
        request_id: str,
        caller: str,
        target: str | None,
        tool: str | None,
        chain: list[str],
        ok: bool,
        code: str | None,
        elapsed_ms: float,
    ) -> None:
        record = {
            "ts": round(time.time(), 3),
            "trace_id": trace_id,
            "request_id": request_id,
            "caller": caller,
            "target": target,
            "tool": tool,
            "chain": chain,
            "ok": ok,
            "code": code,
            "elapsed_ms": elapsed_ms,
        }
        with self.lock:
            self.recent.append(record)
        self.logger.log({"event": "hub_call", **record})

    # ----------------------------------------------------------- tools proxy
    def fetch_tools(self, target: str, caller: str) -> dict[str, Any]:
        if target not in self.config.devices:
            raise BridgeError("unknown_target", f"unknown target device: {target}", http_status=404)
        status, data = http_request(
            "GET",
            self.device_urls[target] + "/tools",
            None,
            token=self.config.token,
            device="hub",
            timeout=5.0,
            extra_headers={"X-DBridge-Caller": caller},
        )
        if not isinstance(data, dict):
            raise BridgeError("unavailable", f"agent {target} returned HTTP {status}")
        return data

    # ------------------------------------------------------------- server mgmt
    def make_server(self) -> ThreadingHTTPServer:
        server = ThreadingHTTPServer((self.config.bind, self.config.port), _make_handler(self))
        server.daemon_threads = True
        self._server = server
        self.port = int(server.server_address[1])
        return server

    def start_background(self) -> int:
        server = self.make_server()
        self._thread = threading.Thread(target=server.serve_forever, name="devicebridge-hub", daemon=True)
        self._thread.start()
        return self.port

    def serve_forever(self) -> None:
        server = self.make_server()
        print(
            json_text(
                {
                    "event": "hub_started",
                    "bind": self.config.bind,
                    "port": self.port,
                    "devices": {dev: self.device_urls[dev] for dev in self.device_urls},
                }
            ),
            flush=True,
        )
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
        finally:
            server.server_close()

    def shutdown(self) -> None:
        if self._server is not None:
            self._server.shutdown()
            self._server.server_close()
            self._server = None
        if self._thread is not None:
            self._thread.join(timeout=3)
            self._thread = None


def _make_handler(hub: Hub) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        server_version = "DeviceBridgeHub/" + PROTOCOL_VERSION

        def log_message(self, fmt: str, *args: Any) -> None:  # noqa: A003
            return

        def _send_json(self, status: int, payload: Any) -> None:
            body = json_text(payload).encode("utf-8")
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

        def _authenticate(self, method: str, path: str, body: bytes) -> str | None:
            device, reason = verify_auth_headers(hub.config.token, method, path, body, self.headers, hub.replay)
            if device is None:
                self._send_error("unauthorized", f"authentication failed: {reason}", status=401)
                return None
            return device

        def do_GET(self) -> None:  # noqa: N802
            parts = urlsplit(self.path)
            path = parts.path
            if path == "/health":
                self._send_json(200, hub.health())
                return
            if path == "/remote/devices":
                devices = hub.registry.list_devices()
                self._send_json(200, ok_envelope({"devices": devices, "count": len(devices)}))
                return
            if path.startswith("/remote/devices/"):
                raw_id = unquote(path[len("/remote/devices/") :]).strip("/")
                try:
                    device = hub.registry.get(raw_id)
                except BridgeError as exc:
                    self._send_error(exc.code, exc.message, status=exc.http_status, details=exc.details)
                    return
                if device is None:
                    self._send_error("not_found", f"未注册的设备：{raw_id}", status=404)
                    return
                self._send_json(200, ok_envelope(device))
                return
            device = self._authenticate("GET", self.path, b"")
            if device is None:
                return
            if path == "/devices":
                data = []
                for dev_id, raw in hub.config.devices.items():
                    with hub.lock:
                        target_stats = json.loads(json_text(hub.stats.get("by_target", {}).get(dev_id, {})))
                    ssh = raw.get("ssh") or {}
                    data.append(
                        {
                            "id": dev_id,
                            "url": hub.device_urls[dev_id],
                            "ssh_host": ssh.get("host"),
                            "stats": target_stats,
                        }
                    )
                self._send_json(200, ok_envelope(data))
            elif path == "/calls":
                query = parse_qs(parts.query)
                try:
                    limit = int((query.get("limit") or ["20"])[0])
                except ValueError:
                    limit = 20
                limit = max(1, min(limit, 100))
                with hub.lock:
                    recent = list(hub.recent)[-limit:]
                self._send_json(200, ok_envelope(recent))
            elif path == "/stats":
                with hub.lock:
                    stats = json.loads(json_text(hub.stats))
                self._send_json(200, ok_envelope(stats))
            elif path == "/tools":
                query = parse_qs(parts.query)
                target = (query.get("target") or [""])[0]
                try:
                    data = hub.fetch_tools(target, device)
                except BridgeError as exc:
                    self._send_error(exc.code, exc.message, status=exc.http_status)
                    return
                self._send_json(200, data)
            else:
                self._send_error("not_found", f"unknown path: {path}", status=404)

        def do_POST(self) -> None:  # noqa: N802
            path = urlsplit(self.path).path
            try:
                body = self._read_body()
            except BridgeError as exc:
                self._send_error(exc.code, exc.message, status=exc.http_status)
                return
            if path == "/remote/register":
                try:
                    data = json.loads(body.decode("utf-8")) if body else {}
                except (ValueError, UnicodeDecodeError):
                    self._send_error("invalid_request", "request body must be valid JSON", status=400)
                    return
                if not isinstance(data, dict):
                    self._send_error("invalid_request", "request body must be a JSON object", status=400)
                    return
                try:
                    result = hub.register_remote(data)
                except BridgeError as exc:
                    self._send_error(exc.code, exc.message, status=exc.http_status, details=exc.details)
                    return
                self._send_json(200, ok_envelope(result))
                return
            device = self._authenticate("POST", self.path, body)
            if device is None:
                return
            if path != "/call":
                self._send_error("not_found", f"unknown path: {path}", status=404)
                return
            try:
                data = json.loads(body.decode("utf-8")) if body else {}
            except (ValueError, UnicodeDecodeError):
                self._send_error("invalid_request", "request body must be valid JSON", status=400)
                return
            if not isinstance(data, dict):
                self._send_error("invalid_request", "request body must be a JSON object", status=400)
                return
            result = hub.route(data, device)
            status = int(result.pop("_http_status", 200))
            self._send_json(status, result)

    return Handler