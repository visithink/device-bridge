"""DeviceBridge 公共协议：错误、鉴权、JSON、参数校验、日志。

只使用 Python 标准库，电脑与 MaixCAM2 板端共用。
"""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import secrets
import socket
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

PROTOCOL_VERSION = "1"
DEFAULT_AGENT_PORT = 17800
DEFAULT_HUB_PORT = 17900
DEFAULT_TIMEOUT_MS = 5000
MAX_TIMEOUT_MS = 60000
MAX_BODY_BYTES = 4 * 1024 * 1024
DEFAULT_MAX_DEPTH = 3
NONCE_TTL_SECONDS = 600
MAX_CLOCK_SKEW_SECONDS = 86400
MAX_RESULT_CHARS = 4000


class BridgeError(Exception):
    """带稳定错误码的调用错误。"""

    def __init__(self, code: str, message: str, *, details: Any = None, http_status: int = 200):
        super().__init__(message)
        self.code = code
        self.message = message
        self.details = details
        self.http_status = http_status

    def to_dict(self) -> dict[str, Any]:
        data: dict[str, Any] = {"code": self.code, "message": self.message}
        if self.details is not None:
            data["details"] = self.details
        return data


def json_bytes(value: Any) -> bytes:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


def json_text(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False)


def load_json_file(path: str | os.PathLike[str]) -> dict[str, Any]:
    p = Path(path)
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except OSError as exc:
        raise BridgeError("config_error", f"cannot read config {p}: {exc}")
    except ValueError as exc:
        raise BridgeError("config_error", f"invalid JSON in {p}: {exc}")
    if not isinstance(data, dict):
        raise BridgeError("config_error", f"config {p} must be a JSON object")
    return data


def request_target(url: str) -> str:
    parts = urlsplit(url)
    target = parts.path or "/"
    if parts.query:
        target += "?" + parts.query
    return target


def _signature(token: str, device: str, method: str, path: str, ts: str, nonce: str, body: bytes) -> str:
    digest = hashlib.sha256(body).hexdigest()
    message = "\n".join([device, method.upper(), path, ts, nonce, digest]).encode("utf-8")
    return hmac.new(token.encode("utf-8"), message, hashlib.sha256).hexdigest()


def make_auth_headers(
    token: str,
    device: str,
    method: str,
    path: str,
    body: bytes = b"",
    *,
    ts: str | None = None,
    nonce: str | None = None,
) -> dict[str, str]:
    ts = ts if ts is not None else str(int(time.time()))
    nonce = nonce if nonce is not None else secrets.token_hex(12)
    return {
        "X-DBridge-Device": device,
        "X-DBridge-Ts": ts,
        "X-DBridge-Nonce": nonce,
        "X-DBridge-Sig": _signature(token, device, method, path, ts, nonce, body),
    }


class ReplayCache:
    """内存 nonce 去重表；同一 nonce 在 TTL 内只接受一次。"""

    def __init__(self, ttl: int = NONCE_TTL_SECONDS, capacity: int = 2048):
        self._ttl = ttl
        self._capacity = capacity
        self._lock = threading.Lock()
        self._items: dict[str, float] = {}

    def accept(self, nonce: str, ts: int) -> bool:
        if not nonce or len(nonce) > 128:
            return False
        now = time.time()
        if abs(now - ts) > MAX_CLOCK_SKEW_SECONDS:
            return False
        with self._lock:
            expired = [key for key, expiry in self._items.items() if expiry <= now]
            for key in expired:
                self._items.pop(key, None)
            if nonce in self._items:
                return False
            while len(self._items) >= self._capacity:
                self._items.pop(next(iter(self._items)))
            self._items[nonce] = now + self._ttl
            return True


def verify_auth_headers(
    token: str,
    method: str,
    path: str,
    body: bytes,
    headers: Any,
    replay: ReplayCache,
) -> tuple[str | None, str | None]:
    """返回 (device, None) 或 (None, 失败原因)。headers 需支持 .get（大小写不敏感）。"""
    device = headers.get("X-DBridge-Device") or ""
    ts = headers.get("X-DBridge-Ts") or ""
    nonce = headers.get("X-DBridge-Nonce") or ""
    sig = headers.get("X-DBridge-Sig") or ""
    if not device or not ts or not nonce or not sig:
        return None, "missing_auth_headers"
    try:
        ts_int = int(ts)
    except ValueError:
        return None, "bad_timestamp"
    expected = _signature(token, device, method, path, ts, nonce, body)
    if not hmac.compare_digest(expected, sig):
        return None, "bad_signature"
    if not replay.accept(nonce, ts_int):
        return None, "replay_or_stale"
    return device, None


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: D401
        return None


def http_request(
    method: str,
    url: str,
    payload: Any = None,
    *,
    token: str | None = None,
    device: str = "pc",
    timeout: float = 5.0,
    extra_headers: dict[str, str] | None = None,
    max_response: int = MAX_BODY_BYTES,
) -> tuple[int, Any]:
    """发送 JSON 请求，返回 (status, parsed)。网络失败/超时抛出 BridgeError。"""
    method = method.upper()
    body = b"" if payload is None else json_bytes(payload)
    headers: dict[str, str] = {"Accept": "application/json", "Connection": "close"}
    if payload is not None:
        headers["Content-Type"] = "application/json"
    if token:
        headers.update(make_auth_headers(token, device, method, request_target(url), body))
    if extra_headers:
        headers.update(extra_headers)
    request = urllib.request.Request(url, data=body if method != "GET" else None, headers=headers, method=method)
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect())
    try:
        with opener.open(request, timeout=max(0.05, float(timeout))) as response:
            raw = response.read(max_response + 1)
            status = int(response.status)
    except urllib.error.HTTPError as exc:
        raw = exc.read(max_response + 1)
        status = int(exc.code)
    except (socket.timeout, TimeoutError):
        raise BridgeError("timeout", f"request to {url} timed out after {timeout:.3f}s") from None
    except urllib.error.URLError as exc:
        reason = exc.reason
        if isinstance(reason, (socket.timeout, TimeoutError)):
            raise BridgeError("timeout", f"request to {url} timed out after {timeout:.3f}s") from None
        raise BridgeError("unavailable", f"cannot reach {url}: {reason}") from None
    except OSError as exc:
        raise BridgeError("unavailable", f"cannot reach {url}: {exc}") from None
    if len(raw) > max_response:
        raise BridgeError("bad_gateway", f"response from {url} exceeds {max_response} bytes")
    if not raw:
        return status, {}
    try:
        return status, json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        return status, {"raw": raw.decode("utf-8", "replace")[:2000]}


def error_envelope(code: str, message: str, *, details: Any = None, **meta: Any) -> dict[str, Any]:
    data = {"ok": False, "result": None, "error": {"code": code, "message": message}}
    if details is not None:
        data["error"]["details"] = details
    data.update(meta)
    return data


def ok_envelope(result: Any, **meta: Any) -> dict[str, Any]:
    data = {"ok": True, "result": result, "error": None}
    data.update(meta)
    return data


def _type_ok(expected: str, value: Any) -> bool:
    if expected == "object":
        return isinstance(value, dict)
    if expected == "array":
        return isinstance(value, list)
    if expected == "string":
        return isinstance(value, str)
    if expected == "integer":
        return isinstance(value, int) and not isinstance(value, bool)
    if expected == "number":
        return isinstance(value, (int, float)) and not isinstance(value, bool)
    if expected == "boolean":
        return isinstance(value, bool)
    if expected == "null":
        return value is None
    return True


def validate_args(schema: Any, value: Any, path: str = "$") -> None:
    """校验 JSON Schema 的常用子集（object/array/string/integer/number/boolean/enum/required 等）。"""
    if not isinstance(schema, dict):
        return
    expected = schema.get("type")
    if isinstance(expected, str) and not _type_ok(expected, value):
        raise BridgeError("invalid_args", f"{path} must be {expected}")
    if "enum" in schema and value not in schema["enum"]:
        raise BridgeError("invalid_args", f"{path} must be one of {schema['enum']}")
    if isinstance(value, dict):
        properties = schema.get("properties") or {}
        for key in schema.get("required") or []:
            if key not in value:
                raise BridgeError("invalid_args", f"{path}.{key} is required")
        if schema.get("additionalProperties") is False:
            extra = [key for key in value if key not in properties]
            if extra:
                raise BridgeError("invalid_args", f"{path} has unexpected field(s): {', '.join(map(str, extra))}")
        for key, subschema in properties.items():
            if key in value:
                validate_args(subschema, value[key], f"{path}.{key}")
    elif isinstance(value, list):
        if "minItems" in schema and len(value) < int(schema["minItems"]):
            raise BridgeError("invalid_args", f"{path} must have at least {schema['minItems']} item(s)")
        if "maxItems" in schema and len(value) > int(schema["maxItems"]):
            raise BridgeError("invalid_args", f"{path} must have at most {schema['maxItems']} item(s)")
        items = schema.get("items")
        if items is not None:
            for index, item in enumerate(value):
                validate_args(items, item, f"{path}[{index}]")
    elif isinstance(value, str):
        if "minLength" in schema and len(value) < int(schema["minLength"]):
            raise BridgeError("invalid_args", f"{path} is too short")
        if "maxLength" in schema and len(value) > int(schema["maxLength"]):
            raise BridgeError("invalid_args", f"{path} is too long")
    elif isinstance(value, (int, float)) and not isinstance(value, bool):
        if "minimum" in schema and value < schema["minimum"]:
            raise BridgeError("invalid_args", f"{path} must be >= {schema['minimum']}")
        if "maximum" in schema and value > schema["maximum"]:
            raise BridgeError("invalid_args", f"{path} must be <= {schema['maximum']}")


def truncate_result(value: Any, max_chars: int | None) -> tuple[Any, bool]:
    """只在 max_chars > 0 且结果是字符串时截断。"""
    if not max_chars or max_chars <= 0:
        return value, False
    if isinstance(value, str) and len(value) > max_chars:
        return value[:max_chars], True
    return value, False


class JsonlLogger:
    """线程安全的 JSONL 日志，按大小轮转。path 为 None 时静默丢弃。"""

    def __init__(self, path: str | os.PathLike[str] | None = None, *, max_bytes: int = 1_000_000, backups: int = 2):
        self.path = Path(path) if path else None
        self.max_bytes = max_bytes
        self.backups = backups
        self._lock = threading.Lock()
        if self.path is not None:
            try:
                self.path.parent.mkdir(parents=True, exist_ok=True)
            except OSError:
                self.path = None

    def log(self, record: dict[str, Any]) -> None:
        if self.path is None:
            return
        payload = {"ts": round(time.time(), 3), **record}
        line = json.dumps(payload, ensure_ascii=False) + "\n"
        data = line.encode("utf-8")
        with self._lock:
            try:
                if self.path.exists() and self.path.stat().st_size + len(data) > self.max_bytes:
                    self._rotate()
                with self.path.open("a", encoding="utf-8") as handle:
                    handle.write(line)
            except OSError:
                pass

    def _rotate(self) -> None:
        assert self.path is not None
        for index in range(self.backups - 1, 0, -1):
            src = self.path.with_name(f"{self.path.name}.{index}")
            dst = self.path.with_name(f"{self.path.name}.{index + 1}")
            if src.exists():
                os.replace(src, dst)
        if self.path.exists():
            os.replace(self.path, self.path.with_name(self.path.name + ".1"))