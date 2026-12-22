"""DeviceBridge Python SDK：供板端应用 / 电脑脚本同步调用其他设备的工具。"""
from __future__ import annotations

import time
import uuid
from typing import Any

from .common import (
    BridgeError,
    DEFAULT_TIMEOUT_MS,
    DEFAULT_HUB_PORT,
    http_request,
    load_json_file,
)


class BridgeClient:
    """通过 Hub 发起同步调用。

    板端应用：BridgeClient(hub_url="http://127.0.0.1:17900", token=..., device="a")
    电脑脚本：BridgeClient.from_config(".maixpy/device_bridge.json")（默认 device="pc"）
    """

    def __init__(
        self,
        token: str,
        *,
        hub_url: str = f"http://127.0.0.1:{DEFAULT_HUB_PORT}",
        device: str = "pc",
        default_timeout_ms: int = DEFAULT_TIMEOUT_MS,
    ):
        self.token = token
        self.hub_url = hub_url.rstrip("/")
        self.device = device
        self.default_timeout_ms = default_timeout_ms

    @classmethod
    def from_config(cls, path: str, *, device: str = "pc") -> "BridgeClient":
        data = load_json_file(path)
        token = str(data.get("token") or "")
        if not token:
            raise BridgeError("config_error", "config is missing token")
        host = str(data.get("bind") or "127.0.0.1")
        if host in ("0.0.0.0", "::"):
            host = "127.0.0.1"
        port = int(data.get("port", DEFAULT_HUB_PORT))
        return cls(token, hub_url=f"http://{host}:{port}", device=device, default_timeout_ms=int(data.get("default_timeout_ms", DEFAULT_TIMEOUT_MS)))

    def call(
        self,
        target: str,
        tool: str,
        arguments: dict[str, Any] | None = None,
        *,
        timeout_ms: int | None = None,
        trace_id: str | None = None,
        chain: list[str] | None = None,
    ) -> dict[str, Any]:
        """同步调用；返回完整响应信封（不抛工具错误），网络层失败抛 BridgeError。"""
        timeout = int(timeout_ms or self.default_timeout_ms)
        payload = {
            "target": target,
            "tool": tool,
            "arguments": arguments or {},
            "timeout_ms": timeout,
            "request_id": uuid.uuid4().hex,
            "trace_id": trace_id or uuid.uuid4().hex,
            "chain": chain or [],
            "caller_device": self.device,
        }
        status, data = http_request(
            "POST",
            self.hub_url + "/call",
            payload,
            token=self.token,
            device=self.device,
            timeout=timeout / 1000.0 + 2.0,
        )
        if not isinstance(data, dict):
            raise BridgeError("bad_gateway", f"hub returned HTTP {status}")
        if status != 200 and "error" not in data:
            raise BridgeError("bad_gateway", f"hub returned HTTP {status}")
        return data

    def call_ok(
        self,
        target: str,
        tool: str,
        arguments: dict[str, Any] | None = None,
        *,
        timeout_ms: int | None = None,
        trace_id: str | None = None,
    ) -> Any:
        """同步调用；失败时抛出带 code 的 BridgeError，成功返回 result。"""
        data = self.call(target, tool, arguments, timeout_ms=timeout_ms, trace_id=trace_id)
        if data.get("ok"):
            return data.get("result")
        err = data.get("error") if isinstance(data.get("error"), dict) else {}
        raise BridgeError(
            str(err.get("code") or "tool_error"),
            str(err.get("message") or "call failed"),
            details=err.get("details"),
            http_status=200,
        )

    def ping(self, target: str, *, message: str = "", timeout_ms: int | None = None) -> dict[str, Any]:
        return self.call_ok(target, "ping", {"message": message} if message else {}, timeout_ms=timeout_ms)

    def devices(self) -> list[dict[str, Any]]:
        result = self._get("/devices")
        return result if isinstance(result, list) else []

    def tools(self, target: str) -> list[dict[str, Any]]:
        result = self._get("/tools?target=" + target)
        return result if isinstance(result, list) else []

    def health(self) -> dict[str, Any]:
        status, data = http_request("GET", self.hub_url + "/health", None, timeout=3.0)
        if status != 200 or not isinstance(data, dict):
            raise BridgeError("unavailable", f"hub health returned HTTP {status}")
        return data

    def _get(self, path: str) -> Any:
        status, data = http_request(
            "GET",
            self.hub_url + path,
            None,
            token=self.token,
            device=self.device,
            timeout=10.0,
        )
        if not isinstance(data, dict):
            raise BridgeError("bad_gateway", f"hub returned HTTP {status}")
        if not data.get("ok"):
            err = data.get("error") if isinstance(data.get("error"), dict) else {}
            raise BridgeError(str(err.get("code") or "tool_error"), str(err.get("message") or f"hub returned HTTP {status}"), details=err.get("details"))
        return data.get("result")


def wait_for_agent(agent_url: str, timeout_s: float = 5.0) -> dict[str, Any]:
    """轮询 /health，直到 Agent 就绪；主要用于测试与部署后检查。"""
    deadline = time.monotonic() + timeout_s
    last_error: Exception | None = None
    while time.monotonic() < deadline:
        try:
            status, data = http_request("GET", agent_url.rstrip("/") + "/health", None, timeout=1.0)
            if status == 200 and isinstance(data, dict) and data.get("ok"):
                return data
        except BridgeError as exc:
            last_error = exc
        time.sleep(0.15)
    raise BridgeError("unavailable", f"agent not ready at {agent_url}: {last_error}")