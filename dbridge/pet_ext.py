"""松果灵宠的外部工具层：HTTP 工具注册表 + 统一执行器（pet_ext）。

配置文件默认 `<根目录>/pet_tools.json`（板端 `/root/devicebridge/pet/pet_tools.json`，
权限 0600），结构：

    {"tools": [
      {"name": "weather_now", "description": "查询当前天气",
       "method": "GET", "url": "http://192.168.1.30/api/weather",
       "params": {}, "required": [], "timeout_s": 8,
       "risk": "read", "max_response_chars": 800}
    ]}

- 每个工具校验后单独暴露成 OpenAI function schema（仅本机 owner 可见）；
- URL 只能来自配置，模型不能传任意地址；只允许 http/https，禁跳转、禁代理；
- `risk=read` 直接执行；`risk=write/dangerous` 必须由主人在屏幕点「确认执行」；
- 认证 token 只从 0600 文件读取，不进配置正文、不进模型上下文/日志；
- 结果按外部不可信数据处理，超长截断、密钥脱敏后回给模型。
"""
from __future__ import annotations

import contextlib
import json
import os
import re
import tempfile
import time
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from .common import BridgeError, http_request, validate_args
from .pet_board import _root_dir
from .pet_policy import redact_text

MAX_EXTERNAL_TOOLS = 10
NAME_RE = re.compile(r"^[a-z][a-z0-9_]{1,31}$")
ALLOWED_METHODS = {"GET", "POST", "PUT", "PATCH", "DELETE"}
ALLOWED_RISKS = {"read", "write", "dangerous"}
ALLOWED_PARAM_TYPES = {"string", "integer", "number", "boolean"}
SENSITIVE_HEADERS = {"authorization", "cookie", "x-api-key", "api-key", "proxy-authorization"}
BLOCKED_HOSTS = {"169.254.169.254", "metadata.google.internal"}


def default_registry_path() -> Path:
    return _root_dir() / "pet_tools.json"


def _truncate(data: Any, limit: int) -> tuple[Any, bool]:
    if isinstance(data, str):
        return (data[:limit], len(data) > limit)
    try:
        s = json.dumps(data, ensure_ascii=False, default=str)
    except Exception:
        s = str(data)
    if len(s) <= limit:
        return data, False
    return s[:limit], True


def _preview(data: Any, limit: int = 140) -> str:
    if isinstance(data, str):
        s = data
    else:
        try:
            s = json.dumps(data, ensure_ascii=False, default=str)
        except Exception:
            s = str(data)
    return " ".join(s.split())[:limit]


def _validate_props(params: Any) -> dict[str, Any]:
    if params is None:
        return {}
    if not isinstance(params, dict):
        raise BridgeError("invalid_args", "params 必须是 {参数名: JSON Schema} 对象")
    out: dict[str, Any] = {}
    for key, schema in params.items():
        if not isinstance(key, str) or not re.match(r"^[a-zA-Z_][a-zA-Z0-9_]{0,31}$", key):
            raise BridgeError("invalid_args", f"参数名不合法：{key!r}")
        if not isinstance(schema, dict):
            raise BridgeError("invalid_args", f"参数 {key} 的 schema 必须是对象")
        ptype = schema.get("type")
        if ptype not in ALLOWED_PARAM_TYPES:
            raise BridgeError("invalid_args", f"参数 {key} 的 type 只支持 {sorted(ALLOWED_PARAM_TYPES)}")
        clean: dict[str, Any] = {"type": ptype}
        if "description" in schema:
            clean["description"] = str(schema.get("description") or "")[:80]
        if ptype == "string":
            if "enum" in schema and isinstance(schema["enum"], list) and schema["enum"]:
                clean["enum"] = [str(x) for x in schema["enum"]][:20]
            if "maxLength" in schema:
                clean["maxLength"] = max(1, min(int(schema["maxLength"]), 1000))
            if "minLength" in schema:
                clean["minLength"] = max(0, min(int(schema["minLength"]), 1000))
        elif ptype in ("integer", "number"):
            for k in ("minimum", "maximum"):
                if k in schema and isinstance(schema[k], (int, float)) and not isinstance(schema[k], bool):
                    clean[k] = schema[k]
        out[key] = clean
    if len(out) > 20:
        raise BridgeError("invalid_args", "单个外部工具参数最多 20 个")
    return out


def normalize_tool_spec(spec: Any) -> dict[str, Any]:
    """校验并规范化一条外部工具配置，返回内部存储结构（不含读取后的 token）。"""
    if not isinstance(spec, dict):
        raise BridgeError("invalid_args", "工具配置必须是 JSON 对象")
    name = str(spec.get("name") or "").strip().lower()
    if not NAME_RE.match(name):
        raise BridgeError("invalid_args", "name 需为 2~32 位小写字母/数字/下划线，且以字母开头（如 weather_now）")
    description = " ".join(str(spec.get("description") or "").split()).strip()
    if not description:
        raise BridgeError("invalid_args", "description 不能为空")
    if len(description) > 120:
        description = description[:120]
    method = str(spec.get("method") or "GET").strip().upper()
    if method not in ALLOWED_METHODS:
        raise BridgeError("invalid_args", f"method 只支持 {sorted(ALLOWED_METHODS)}")
    url = str(spec.get("url") or "").strip()
    if not url or len(url) > 600:
        raise BridgeError("invalid_args", "url 不能为空且不超过 600 字符")
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise BridgeError("invalid_args", "url 只支持 http:// 或 https:// 绝对地址")
    if parts.username or parts.password:
        raise BridgeError("invalid_args", "url 里不能内嵌用户名/密码，认证请用 auth.token_file")
    if parts.hostname.lower() in BLOCKED_HOSTS:
        raise BridgeError("invalid_args", "不允许访问云元数据地址")
    if parts.fragment:
        url = urlunsplit((parts.scheme, parts.netloc, parts.path, parts.query, ""))
        parts = urlsplit(url)
    params = _validate_props(spec.get("params"))
    required = spec.get("required") or []
    if not isinstance(required, list) or any(not isinstance(x, str) for x in required):
        raise BridgeError("invalid_args", "required 必须是参数名数组")
    required = [x for x in required if x in params]
    missing_required = [x for x in (spec.get("required") or []) if isinstance(x, str) and x not in params]
    if missing_required:
        raise BridgeError("invalid_args", f"required 里的参数未在 params 定义：{missing_required}")
    try:
        timeout_s = float(spec.get("timeout_s") or 8.0)
    except (TypeError, ValueError):
        raise BridgeError("invalid_args", "timeout_s 必须是数字") from None
    timeout_s = max(1.0, min(timeout_s, 15.0))
    risk = str(spec.get("risk") or "read").strip().lower()
    if risk not in ALLOWED_RISKS:
        raise BridgeError("invalid_args", f"risk 只支持 {sorted(ALLOWED_RISKS)}")
    try:
        max_chars = int(spec.get("max_response_chars") or 800)
    except (TypeError, ValueError):
        raise BridgeError("invalid_args", "max_response_chars 必须是整数") from None
    max_chars = max(100, min(max_chars, 4000))
    param_in = str(spec.get("param_in") or "").strip().lower()
    if not param_in:
        param_in = "query" if method in ("GET", "DELETE") else "json"
    if param_in not in ("query", "json"):
        raise BridgeError("invalid_args", "param_in 只支持 query 或 json")
    if param_in == "query" and method not in ("GET", "DELETE", "POST", "PUT", "PATCH"):
        raise BridgeError("invalid_args", "param_in 配置不合法")
    out: dict[str, Any] = {
        "name": name,
        "description": description,
        "method": method,
        "url": url,
        "params": params,
        "required": required,
        "param_in": param_in,
        "timeout_s": timeout_s,
        "risk": risk,
        "max_response_chars": max_chars,
        "enabled": bool(spec.get("enabled", True)),
    }
    headers = spec.get("headers")
    if headers:
        if not isinstance(headers, dict):
            raise BridgeError("invalid_args", "headers 必须是对象")
        clean_headers: dict[str, str] = {}
        for hk, hv in list(headers.items())[:10]:
            hk_s = str(hk).strip()
            if not hk_s or re.search(r"[\r\n:]", hk_s):
                raise BridgeError("invalid_args", f"header 名不合法：{hk!r}")
            if hk_s.lower() in SENSITIVE_HEADERS:
                raise BridgeError("invalid_args", f"敏感 header {hk_s} 请用 auth.token_file，不要写进配置正文")
            clean_headers[hk_s] = str(hv)[:500]
        out["headers"] = clean_headers
    auth = spec.get("auth")
    if auth:
        if not isinstance(auth, dict):
            raise BridgeError("invalid_args", "auth 必须是对象")
        atype = str(auth.get("type") or "bearer").strip().lower()
        if atype not in ("bearer", "header"):
            raise BridgeError("invalid_args", "auth.type 只支持 bearer 或 header")
        token_file = str(auth.get("token_file") or "").strip()
        if not token_file:
            raise BridgeError("invalid_args", "auth.token_file 不能为空")
        clean_auth: dict[str, Any] = {"type": atype, "token_file": token_file}
        if atype == "header":
            hname = str(auth.get("name") or "").strip()
            if not hname or re.search(r"[\r\n:]", hname):
                raise BridgeError("invalid_args", "auth.name 不合法（header 认证必填）")
            clean_auth["name"] = hname
            clean_auth["prefix"] = str(auth.get("prefix") or "")[:30]
        out["auth"] = clean_auth
    return out


def _read_token(path: Path) -> str:
    try:
        text = path.read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        return ""
    return text[:2000]


class ExternalToolRegistry:
    """pet_tools.json 的读写、schema 生成与 HTTP 调用。"""

    def __init__(self, path: str | Path | None = None):
        self.path = Path(path) if path else default_registry_path()
        self.last_errors: list[str] = []

    # ------------------------------------------------------------ load / save
    def load(self) -> tuple[list[dict[str, Any]], list[str]]:
        errors: list[str] = []
        if not self.path.is_file():
            self.last_errors = []
            return [], []
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            errors.append(f"pet_tools.json 无法读取或不是合法 JSON：{type(exc).__name__}")
            self.last_errors = errors
            return [], errors
        raw_list = raw.get("tools") if isinstance(raw, dict) else raw
        if not isinstance(raw_list, list):
            errors.append("pet_tools.json 缺少 tools 数组")
            self.last_errors = errors
            return [], errors
        tools: list[dict[str, Any]] = []
        seen: set[str] = set()
        for i, item in enumerate(raw_list[: MAX_EXTERNAL_TOOLS + 5]):
            try:
                t = normalize_tool_spec(item)
            except BridgeError as exc:
                errors.append(f"第 {i + 1} 条：{exc.message}")
                continue
            if t["name"] in seen:
                errors.append(f"第 {i + 1} 条：工具名重复 {t['name']}")
                continue
            seen.add(t["name"])
            tools.append(t)
        if len(tools) > MAX_EXTERNAL_TOOLS:
            errors.append(f"外部工具超过上限 {MAX_EXTERNAL_TOOLS}，多余的已忽略")
            tools = tools[:MAX_EXTERNAL_TOOLS]
        self.last_errors = errors
        return tools, errors

    def save(self, tools: list[dict[str, Any]]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        data = json.dumps({"tools": tools}, ensure_ascii=False, indent=2)
        fd, tmp_name = tempfile.mkstemp(prefix=".pet_tools_", dir=str(self.path.parent))
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(data)
                fh.flush()
                os.fsync(fh.fileno())
            if os.name != "nt":
                with contextlib.suppress(OSError):
                    os.chmod(tmp_name, 0o600)
            os.replace(tmp_name, self.path)
        finally:
            with contextlib.suppress(OSError):
                if os.path.exists(tmp_name):
                    os.remove(tmp_name)

    # ------------------------------------------------------------ query helpers
    def tools(self, include_disabled: bool = False) -> list[dict[str, Any]]:
        items, _ = self.load()
        if include_disabled:
            return items
        return [t for t in items if t.get("enabled", True)]

    def get(self, name: str) -> dict[str, Any] | None:
        key = str(name or "").strip()
        for t in self.tools(include_disabled=True):
            if t["name"] == key:
                return t
        return None

    def public_tool(self, tool: dict[str, Any]) -> dict[str, Any]:
        parts = urlsplit(str(tool.get("url") or ""))
        safe_url = urlunsplit((parts.scheme, parts.netloc, parts.path, "", ""))
        return {
            "name": tool["name"],
            "description": tool.get("description") or "",
            "method": tool.get("method"),
            "url": safe_url,
            "risk": tool.get("risk"),
            "enabled": bool(tool.get("enabled", True)),
            "timeout_s": tool.get("timeout_s"),
            "param_in": tool.get("param_in"),
            "params": list((tool.get("params") or {}).keys()),
            "required": list(tool.get("required") or []),
            "has_auth": bool(tool.get("auth")),
            "kind": "external",
        }

    def snapshot(self) -> dict[str, Any]:
        items, errors = self.load()
        return {
            "ok": True,
            "count": len(items),
            "max": MAX_EXTERNAL_TOOLS,
            "tools": [self.public_tool(t) for t in items],
            "errors": list(errors),
            "path": str(self.path),
        }

    def schemas(self) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for t in self.tools():
            params: dict[str, Any] = {
                "type": "object",
                "properties": dict(t.get("params") or {}),
                "required": list(t.get("required") or []),
                "additionalProperties": False,
            }
            out.append({
                "type": "function",
                "function": {
                    "name": t["name"],
                    "description": f"[外部工具·{t.get('risk')}] {t.get('description')}"[:200],
                    "parameters": params,
                },
            })
        return out

    def secret_values(self) -> list[str]:
        vals: list[str] = []
        for t in self.tools(include_disabled=True):
            auth = t.get("auth")
            if not isinstance(auth, dict):
                continue
            tf = self._resolve_token_path(str(auth.get("token_file") or ""))
            tok = _read_token(tf) if tf else ""
            if tok:
                vals.append(tok)
        return vals

    # ------------------------------------------------------------ management
    def add(self, spec: Any, reserved_names: set[str] | None = None) -> dict[str, Any]:
        try:
            tool = normalize_tool_spec(spec)
        except BridgeError as exc:
            return {"ok": False, "code": "invalid_args", "error": exc.message}
        if reserved_names and tool["name"] in reserved_names:
            return {"ok": False, "code": "name_conflict", "error": f"「{tool['name']}」和已有内建工具重名，请换一个名字。"}
        items, _ = self.load()
        if len(items) >= MAX_EXTERNAL_TOOLS:
            return {"ok": False, "code": "too_many", "error": f"外部工具最多 {MAX_EXTERNAL_TOOLS} 个，请先删掉一些。"}
        for i, t in enumerate(items):
            if t["name"] == tool["name"]:
                items[i] = tool
                self.save(items)
                return {"ok": True, "updated": True, "tool": self.public_tool(tool), "count": len(items)}
        items.append(tool)
        self.save(items)
        return {"ok": True, "updated": False, "tool": self.public_tool(tool), "count": len(items)}

    def remove(self, name: str) -> dict[str, Any]:
        key = str(name or "").strip().lower()
        items, _ = self.load()
        keep = [t for t in items if t["name"] != key]
        if len(keep) == len(items):
            return {"ok": False, "code": "not_found", "error": f"没有找到外部工具「{name}」。"}
        self.save(keep)
        return {"ok": True, "removed": key, "count": len(keep)}

    def toggle(self, name: str, enabled: bool | None = None) -> dict[str, Any]:
        key = str(name or "").strip().lower()
        items, _ = self.load()
        for t in items:
            if t["name"] == key:
                t["enabled"] = (not bool(t.get("enabled", True))) if enabled is None else bool(enabled)
                self.save(items)
                return {"ok": True, "tool": self.public_tool(t), "count": len(items)}
        return {"ok": False, "code": "not_found", "error": f"没有找到外部工具「{name}」。"}

    # ------------------------------------------------------------ execution
    def _resolve_token_path(self, token_file: str) -> Path | None:
        if not token_file:
            return None
        p = Path(token_file).expanduser()
        if not p.is_absolute():
            p = (self.path.parent / p).resolve()
        return p

    def _auth_headers(self, tool: dict[str, Any]) -> tuple[dict[str, str], str]:
        auth = tool.get("auth")
        if not isinstance(auth, dict):
            return {}, ""
        tf = self._resolve_token_path(str(auth.get("token_file") or ""))
        token = _read_token(tf) if tf else ""
        if not token:
            return {}, f"认证文件不可用（{auth.get('token_file')}）"
        if auth.get("type") == "header":
            name = str(auth.get("name") or "X-API-Key")
            prefix = str(auth.get("prefix") or "")
            return {name: (prefix + token)}, ""
        return {"Authorization": f"Bearer {token}"}, ""

    def _build_request(self, tool: dict[str, Any], args: dict[str, Any]) -> tuple[str, Any]:
        url = str(tool["url"])
        if tool.get("param_in") == "query":
            parts = urlsplit(url)
            pairs = parse_qsl(parts.query, keep_blank_values=True)
            for k, v in args.items():
                if isinstance(v, bool):
                    pairs.append((k, "true" if v else "false"))
                elif isinstance(v, (dict, list)):
                    pairs.append((k, json.dumps(v, ensure_ascii=False)))
                elif v is not None:
                    pairs.append((k, str(v)))
            url = urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(pairs), ""))
            return url, None
        return url, dict(args)

    def call(self, name: str, args: dict[str, Any] | None = None, *, timeout_s: float | None = None) -> dict[str, Any]:
        """执行一次外部工具调用；返回给模型/引擎的结果（已脱敏、已截断）。"""
        tool = self.get(name)
        if tool is None:
            return {"ok": False, "code": "unknown_tool", "error": f"没有找到外部工具「{name}」。"}
        if not tool.get("enabled", True):
            return {"ok": False, "code": "disabled", "error": f"外部工具「{name}」已停用。"}
        call_args = dict(args or {})
        schema = {
            "type": "object",
            "properties": tool.get("params") or {},
            "required": tool.get("required") or [],
            "additionalProperties": False,
        }
        try:
            validate_args(schema, call_args)
        except BridgeError as exc:
            return {"ok": False, "code": "invalid_args", "error": f"参数不对：{exc.message}"}

        headers = {"User-Agent": "PineaPet-Ext/1.0"}
        headers.update(tool.get("headers") or {})
        auth_err = ""
        auth_headers, auth_err = self._auth_headers(tool)
        if auth_err:
            return {"ok": False, "code": "auth_unavailable", "error": f"外部工具「{name}」{auth_err}"}
        headers.update(auth_headers)

        url, payload = self._build_request(tool, call_args)
        tmo = float(tool.get("timeout_s") or 8.0)
        if timeout_s is not None:
            tmo = max(0.5, min(tmo, float(timeout_s)))
        max_chars = int(tool.get("max_response_chars") or 800)
        t0 = time.monotonic()
        try:
            status, data = http_request(
                str(tool["method"]), url, payload, timeout=tmo,
                extra_headers=headers, max_response=min(65536, max(16384, max_chars * 8)),
            )
        except BridgeError as exc:
            msg = redact_text(f"{exc.code}: {exc.message}", self.secret_values())[:240]
            return {
                "ok": False, "external": True, "tool": name, "code": exc.code,
                "error": f"外部工具「{name}」调用失败：{msg}",
                "summary": f"外部工具「{name}」调用失败：{exc.code}",
                "duration_ms": int((time.monotonic() - t0) * 1000),
            }
        except Exception as exc:  # noqa: BLE001
            msg = redact_text(f"{type(exc).__name__}: {exc}", self.secret_values())[:240]
            return {
                "ok": False, "external": True, "tool": name, "code": "tool_error",
                "error": f"外部工具「{name}」调用出错：{msg}",
                "summary": f"外部工具「{name}」出错",
                "duration_ms": int((time.monotonic() - t0) * 1000),
            }
        dur = int((time.monotonic() - t0) * 1000)
        if isinstance(data, dict) and set(data.keys()) == {"raw"} and isinstance(data.get("raw"), str):
            data = data["raw"]
        if status >= 400 or status < 200:
            brief, _ = _truncate(data, min(max_chars, 300))
            text = redact_text(_preview(brief, 200), self.secret_values())
            return {
                "ok": False, "external": True, "tool": name, "status": status, "code": "http_error",
                "error": f"外部工具「{name}」返回 HTTP {status}：{text}",
                "data": brief,
                "summary": f"外部工具「{name}」返回 HTTP {status}：{text[:80]}",
                "duration_ms": dur,
            }
        out_data, truncated = _truncate(data, max_chars)
        secrets = self.secret_values()
        try:
            raw_json = json.dumps(out_data, ensure_ascii=False, default=str)
            safe_json = redact_text(raw_json, secrets)
            if safe_json != raw_json:
                out_data = json.loads(safe_json)
        except Exception:  # noqa: BLE001
            with contextlib.suppress(Exception):
                out_data = redact_text(str(out_data), secrets)[:max_chars]
        summary = redact_text(f"外部工具「{name}」返回（HTTP {status}）：{_preview(out_data, 120)}", secrets)
        return {
            "ok": True, "external": True, "tool": name, "status": status,
            "data": out_data, "truncated": truncated, "summary": summary[:200], "duration_ms": dur,
        }