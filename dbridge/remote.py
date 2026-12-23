"""远端服务器配置：设备注册表、设备侧自动注册与本地配置持久化。

约定：
- 设备端配置的“远端服务器”可以是域名、IP、host:port，或带 http(s):// 的完整地址；
  未写协议时默认 http://，落盘时规范化为 ``scheme://host[:port]``。
- 服务端 ``/remote/*`` 接口当前不做鉴权（按需求原型阶段），但强制：
  * device_id 合法且全局唯一（大小写不敏感）；
  * 设备名称合法且全局唯一（大小写不敏感）；
  * 同一 device_id + 同一名称的重复注册视为心跳（幂等）。
"""
from __future__ import annotations

import json
import os
import re
import threading
import time
import unicodedata
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from .common import BridgeError, DEFAULT_HUB_PORT, load_json_file, json_text, http_request

ONLINE_TTL_SECONDS = 90.0
HEARTBEAT_INTERVAL_S = 30.0
REGISTER_TIMEOUT_S = 4.0
RETRY_MIN_S = 2.0
RETRY_MAX_S = 30.0
MAX_DEVICE_ID_LEN = 32
MAX_DEVICE_NAME_LEN = 32
MAX_REMOTE_URL_LEN = 200
DEVICE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]*$")


# ------------------------------------------------------------------ validation
def validate_device_id(value: Any) -> str:
    if not isinstance(value, str):
        raise BridgeError("invalid_device_id", "设备 ID 必须是字符串", http_status=400)
    text = value.strip()
    if not text:
        raise BridgeError("invalid_device_id", "设备 ID 不能为空", http_status=400)
    if len(text) > MAX_DEVICE_ID_LEN or not DEVICE_ID_RE.fullmatch(text):
        raise BridgeError(
            "invalid_device_id",
            f"设备 ID 需为 1~{MAX_DEVICE_ID_LEN} 位字母、数字、下划线、点或短横线，且以字母或数字开头",
            http_status=400,
        )
    return text


def validate_device_name(value: Any) -> str:
    if not isinstance(value, str):
        raise BridgeError("invalid_device_name", "设备名称必须是字符串", http_status=400)
    for ch in value:
        if ch != " " and ch.isspace():
            raise BridgeError("invalid_device_name", "设备名称不能包含换行、制表符或其他特殊空白字符", http_status=400)
        if unicodedata.category(ch).startswith("C"):
            raise BridgeError("invalid_device_name", "设备名称不能包含控制字符", http_status=400)
    text = " ".join(value.strip().split())
    if not text:
        raise BridgeError("invalid_device_name", "设备名称不能为空", http_status=400)
    if len(text) > MAX_DEVICE_NAME_LEN:
        raise BridgeError("invalid_device_name", f"设备名称不能超过 {MAX_DEVICE_NAME_LEN} 个字符", http_status=400)
    return text


def normalize_remote_url(value: Any) -> str:
    """把域名/IP/host:port/完整 URL 规范化为 ``scheme://host[:port]``。"""
    if not isinstance(value, str):
        raise BridgeError("invalid_remote_url", "远端服务器地址必须是字符串", http_status=400)
    raw = value.strip()
    if not raw:
        raise BridgeError("invalid_remote_url", "远端服务器地址不能为空", http_status=400)
    if len(raw) > MAX_REMOTE_URL_LEN:
        raise BridgeError("invalid_remote_url", f"远端服务器地址不能超过 {MAX_REMOTE_URL_LEN} 个字符", http_status=400)
    for ch in raw:
        if ch.isspace() or unicodedata.category(ch).startswith("C"):
            raise BridgeError("invalid_remote_url", "远端服务器地址不能包含空白或控制字符", http_status=400)
    candidate = raw if "://" in raw else f"http://{raw}"
    try:
        parts = urlsplit(candidate)
        port = parts.port
    except ValueError:
        raise BridgeError("invalid_remote_url", f"远端服务器地址格式不正确：{raw}") from None
    scheme = (parts.scheme or "").lower()
    if scheme not in ("http", "https"):
        raise BridgeError("invalid_remote_url", "远端服务器地址只支持 http:// 或 https://", http_status=400)
    if parts.username is not None or parts.password is not None:
        raise BridgeError("invalid_remote_url", "远端服务器地址不支持包含用户名或密码", http_status=400)
    if parts.query or parts.fragment:
        raise BridgeError("invalid_remote_url", "远端服务器地址不能包含查询参数或 # 片段", http_status=400)
    if parts.path not in ("", "/"):
        raise BridgeError("invalid_remote_url", "远端服务器地址只需填写域名/IP 与可选端口，不要带路径", http_status=400)
    host = (parts.hostname or "").strip()
    if not host:
        raise BridgeError("invalid_remote_url", "远端服务器地址缺少域名或 IP", http_status=400)
    if len(host) > 253:
        raise BridgeError("invalid_remote_url", "远端服务器域名过长", http_status=400)
    host = host.lower()
    if ":" in host:
        netloc = f"[{host}]"
    else:
        netloc = host
    if port is not None:
        if port < 1 or port > 65535:
            raise BridgeError("invalid_remote_url", "远端服务器端口需在 1~65535 之间", http_status=400)
        netloc = f"{netloc}:{port}"
    return f"{scheme}://{netloc}"


def effective_device_name(config: Any) -> str:
    """未显式配置 device_name 时生成默认唯一友好名（宠物名-ID）。"""
    explicit = str(getattr(config, "device_name", "") or "").strip()
    if explicit:
        try:
            return validate_device_name(explicit)
        except BridgeError:
            return explicit[:MAX_DEVICE_NAME_LEN]
    did = str(getattr(config, "device_id", "") or "device").strip() or "device"
    pet = getattr(config, "pet", None)
    pet_name = str(pet.get("name") or "").strip() if isinstance(pet, dict) else ""
    base = f"{pet_name}-{did}" if pet_name else f"松果-{did}"
    return base[:MAX_DEVICE_NAME_LEN]


# -------------------------------------------------------------------- registry
class RemoteRegistry:
    """持久化的远端设备注册表，保证 device_id 与设备名称在服务端唯一。"""

    def __init__(self, path: str | os.PathLike[str] | None = None):
        self.path = Path(path) if path else None
        self._lock = threading.RLock()
        self._by_id: dict[str, dict[str, Any]] = {}
        self._name_to_id: dict[str, str] = {}
        self._load()

    @property
    def count(self) -> int:
        with self._lock:
            return len(self._by_id)

    def _load(self) -> None:
        if self.path is None or not self.path.exists():
            return
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except OSError as exc:
            raise BridgeError("registry_error", f"无法读取设备注册表 {self.path}：{exc}", http_status=500)
        except ValueError as exc:
            raise BridgeError("registry_error", f"设备注册表 {self.path} 不是合法 JSON：{exc}", http_status=500)
        if not isinstance(raw, dict) or not isinstance(raw.get("devices"), list):
            raise BridgeError("registry_error", f"设备注册表 {self.path} 格式不正确（需要 devices 数组）", http_status=500)
        for item in raw["devices"]:
            if not isinstance(item, dict):
                raise BridgeError("registry_error", f"设备注册表 {self.path} 包含非法条目", http_status=500)
            device_id = validate_device_id(item.get("device_id"))
            name = validate_device_name(item.get("name"))
            id_key = device_id.casefold()
            name_key = name.casefold()
            if id_key in self._by_id:
                raise BridgeError("registry_error", f"设备注册表中 device_id 重复：{device_id}", http_status=500)
            if name_key in self._name_to_id:
                raise BridgeError("registry_error", f"设备注册表中设备名称重复：{name}", http_status=500)
            registered_at = float(item.get("registered_at") or 0.0)
            last_seen = float(item.get("last_seen") or registered_at)
            self._by_id[id_key] = {
                "device_id": device_id,
                "name": name,
                "registered_at": round(registered_at, 3),
                "last_seen": round(last_seen, 3),
            }
            self._name_to_id[name_key] = id_key

    def _persist_locked(self) -> None:
        if self.path is None:
            return
        payload = {
            "version": 1,
            "updated_at": round(time.time(), 3),
            "devices": sorted(self._by_id.values(), key=lambda rec: str(rec["device_id"]).casefold()),
        }
        tmp = self.path.with_name(f".{self.path.name}.tmp-{os.getpid()}-{threading.get_ident()}")
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp.write_text(json_text(payload) + "\n", encoding="utf-8")
            os.replace(tmp, self.path)
        except OSError as exc:
            try:
                if tmp.exists():
                    tmp.unlink()
            except OSError:
                pass
            raise BridgeError("registry_error", f"无法写入设备注册表 {self.path}：{exc}", http_status=500) from None

    def _public(self, record: dict[str, Any], now: float) -> dict[str, Any]:
        cloned = dict(record)
        cloned["online"] = (now - float(record.get("last_seen") or 0.0)) <= ONLINE_TTL_SECONDS
        return cloned

    def register(
        self,
        device_id: Any,
        name: Any,
        *,
        now: float | None = None,
    ) -> dict[str, Any]:
        """注册或心跳。返回 {"created", "updated", "device"}；冲突抛 409 BridgeError。"""
        did = validate_device_id(device_id)
        dname = validate_device_name(name)
        stamp = round(time.time() if now is None else float(now), 3)
        id_key = did.casefold()
        name_key = dname.casefold()
        with self._lock:
            existing = self._by_id.get(id_key)
            if existing is not None:
                if str(existing["name"]).casefold() != name_key:
                    raise BridgeError(
                        "device_id_conflict",
                        f"设备 ID「{existing['device_id']}」已被设备「{existing['name']}」占用",
                        details={"device_id": existing["device_id"], "name": existing["name"]},
                        http_status=409,
                    )
                existing["last_seen"] = stamp
                self._persist_locked()
                return {"created": False, "updated": True, "device": self._public(existing, stamp)}
            owner_key = self._name_to_id.get(name_key)
            if owner_key is not None:
                owner = self._by_id[owner_key]
                raise BridgeError(
                    "name_conflict",
                    f"设备名称「{owner['name']}」已被设备 ID「{owner['device_id']}」占用",
                    details={"device_id": owner["device_id"], "name": owner["name"]},
                    http_status=409,
                )
            record = {
                "device_id": did,
                "name": dname,
                "registered_at": stamp,
                "last_seen": stamp,
            }
            self._by_id[id_key] = record
            self._name_to_id[name_key] = id_key
            try:
                self._persist_locked()
            except BridgeError:
                self._by_id.pop(id_key, None)
                self._name_to_id.pop(name_key, None)
                raise
            return {"created": True, "updated": False, "device": self._public(record, stamp)}

    def list_devices(self, *, now: float | None = None) -> list[dict[str, Any]]:
        stamp = time.time() if now is None else float(now)
        with self._lock:
            records = sorted(self._by_id.values(), key=lambda rec: str(rec["device_id"]).casefold())
            return [self._public(record, stamp) for record in records]

    def get(self, device_id: Any, *, now: float | None = None) -> dict[str, Any] | None:
        did = validate_device_id(device_id)
        stamp = time.time() if now is None else float(now)
        with self._lock:
            record = self._by_id.get(did.casefold())
            return self._public(record, stamp) if record is not None else None

    def remove(self, device_id: Any) -> bool:
        did = validate_device_id(device_id)
        id_key = did.casefold()
        with self._lock:
            record = self._by_id.pop(id_key, None)
            if record is None:
                return False
            self._name_to_id.pop(str(record["name"]).casefold(), None)
            self._persist_locked()
            return True


# ------------------------------------------------------------ device-side HTTP
def probe_remote_registration(
    remote_url: str,
    device_id: str,
    device_name: str,
    *,
    timeout: float = REGISTER_TIMEOUT_S,
) -> dict[str, Any]:
    """向远端服务器注册一次（不做本地保存）。冲突/不可达抛 BridgeError。"""
    base = normalize_remote_url(remote_url)
    did = validate_device_id(device_id)
    dname = validate_device_name(device_name)
    url = base.rstrip("/") + "/remote/register"
    try:
        status, data = http_request(
            "POST",
            url,
            {"device_id": did, "name": dname},
            timeout=timeout,
        )
    except BridgeError as exc:
        if exc.code == "timeout":
            raise BridgeError(
                "remote_unreachable",
                f"连接远端服务器超时：{base}",
                details={"remote_url": base, "cause": "timeout"},
            ) from None
        raise BridgeError(
            "remote_unreachable",
            f"无法连接远端服务器 {base}：{exc.message}",
            details={"remote_url": base, "cause": exc.code},
        ) from None
    if not isinstance(data, dict):
        raise BridgeError(
            "bad_gateway",
            f"远端服务器返回 HTTP {status}",
            details={"remote_url": base, "http_status": status},
            http_status=502,
        )
    if status == 200 and data.get("ok"):
        result = data.get("result")
        if not isinstance(result, dict):
            raise BridgeError("bad_gateway", "远端服务器返回格式不正确", details={"remote_url": base}, http_status=502)
        return result
    err = data.get("error") if isinstance(data.get("error"), dict) else {}
    raise BridgeError(
        str(err.get("code") or f"remote_http_{status}"),
        str(err.get("message") or f"远端服务器返回 HTTP {status}"),
        details=err.get("details") or {"remote_url": base, "http_status": status},
        http_status=status,
    )


class RemoteRegistrar:
    """设备侧后台注册/心跳线程：启动后向远端注册，失败自动退避重试。"""

    def __init__(self, agent: Any):
        self.agent = agent
        self._lock = threading.RLock()
        self._wake = threading.Event()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._backoff = RETRY_MIN_S
        self._state: dict[str, Any] = {
            "registered": False,
            "registered_at": None,
            "last_attempt_ts": None,
            "last_ok_ts": None,
            "last_error": "",
            "last_error_code": "",
            "server_name": "",
            "server_device_id": "",
        }

    @property
    def configured(self) -> bool:
        return bool(getattr(self.agent.config, "remote_url", ""))

    def _log(self, record: dict[str, Any]) -> None:
        logger = getattr(self.agent, "logger", None)
        if logger is not None:
            try:
                logger.log(record)
            except Exception:
                pass

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, name="devicebridge-remote", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        self._wake.set()
        thread = self._thread
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=2.5)
        self._thread = None

    def wake(self) -> None:
        self._wake.set()

    def config_changed(self) -> None:
        with self._lock:
            self._backoff = RETRY_MIN_S
            self._state.update(
                {
                    "registered": False,
                    "registered_at": None,
                    "last_error": "",
                    "last_error_code": "",
                    "server_name": "",
                    "server_device_id": "",
                }
            )
        self._wake.set()

    def snapshot(self) -> dict[str, Any]:
        config = self.agent.config
        server = str(getattr(config, "remote_url", "") or "")
        now = time.time()
        with self._lock:
            state = dict(self._state)
        last_ok = state.get("last_ok_ts")
        online = bool(state.get("registered") and last_ok and (now - float(last_ok)) <= ONLINE_TTL_SECONDS)
        state["online"] = online
        state["configured"] = bool(server)
        state["server"] = server
        state["device_id"] = str(config.device_id)
        state["device_name"] = effective_device_name(config)
        state["last_ok_ts"] = round(float(last_ok), 3) if last_ok else None
        state["last_attempt_ts"] = (
            round(float(state["last_attempt_ts"]), 3) if state.get("last_attempt_ts") else None
        )
        return state

    def register_once(self) -> bool:
        """同步执行一次注册（测试与配置前探测使用）。成功返回 True，否则记录错误并返回 False。"""
        config = self.agent.config
        server = str(getattr(config, "remote_url", "") or "")
        if not server:
            return False
        device_id = str(config.device_id)
        device_name = effective_device_name(config)
        with self._lock:
            previous_code = self._state.get("last_error_code")
            self._state["last_attempt_ts"] = time.time()
        try:
            result = probe_remote_registration(server, device_id, device_name)
            canonical = result.get("device") if isinstance(result.get("device"), dict) else {}
            now = time.time()
            with self._lock:
                self._state.update(
                    {
                        "registered": True,
                        "registered_at": canonical.get("registered_at") or self._state.get("registered_at"),
                        "last_ok_ts": now,
                        "last_error": "",
                        "last_error_code": "",
                        "server_name": str(canonical.get("name") or device_name),
                        "server_device_id": str(canonical.get("device_id") or device_id),
                    }
                )
                self._backoff = RETRY_MIN_S
            self._log(
                {
                    "event": "remote_register",
                    "device": device_id,
                    "ok": True,
                    "server": server,
                    "device_name": device_name,
                    "created": bool(result.get("created")),
                }
            )
            return True
        except BridgeError as exc:
            with self._lock:
                self._state.update(
                    {
                        "registered": False,
                        "last_error": exc.message,
                        "last_error_code": exc.code,
                    }
                )
            if previous_code != exc.code:
                self._log(
                    {
                        "event": "remote_register",
                        "device": device_id,
                        "ok": False,
                        "server": server,
                        "code": exc.code,
                        "message": exc.message,
                    }
                )
            return False
        except Exception as exc:  # noqa: BLE001
            with self._lock:
                self._state.update(
                    {
                        "registered": False,
                        "last_error": f"{type(exc).__name__}: {exc}",
                        "last_error_code": "unexpected_error",
                    }
                )
            self._log(
                {
                    "event": "remote_register",
                    "device": device_id,
                    "ok": False,
                    "server": server,
                    "code": "unexpected_error",
                    "message": self._state["last_error"],
                }
            )
            return False

    def _run(self) -> None:
        while not self._stop.is_set():
            wait_s = 2.0
            if self.configured:
                ok = self.register_once()
                if ok:
                    wait_s = HEARTBEAT_INTERVAL_S
                else:
                    with self._lock:
                        wait_s = self._backoff
                        self._backoff = min(RETRY_MAX_S, self._backoff * 2.0)
            self._wake.wait(wait_s)
            self._wake.clear()


# ------------------------------------------------------ local config persistence
def persist_remote_config(
    config_path: str | os.PathLike[str],
    *,
    server: str | None = None,
    device_id: str | None = None,
    device_name: str | None = None,
    clear: bool = False,
) -> dict[str, Any]:
    """更新 agent.json 中的远端配置（不打印 token），原子写回。"""
    path = Path(config_path)
    if path.is_symlink():
        raise BridgeError("config_error", "agent 配置文件不能是符号链接")
    raw = load_json_file(path)
    default_hub = f"http://127.0.0.1:{DEFAULT_HUB_PORT}"
    if clear:
        old_remote = str(raw.get("remote_url") or "").strip().rstrip("/")
        raw.pop("remote_url", None)
        raw.pop("remote_server", None)
        if old_remote and str(raw.get("hub_url") or "").strip().rstrip("/") == old_remote:
            raw["hub_url"] = default_hub
        _write_json_atomic(path, raw)
        return {
            "remote_url": "",
            "device_id": str(raw.get("device_id") or ""),
            "device_name": str(raw.get("device_name") or ""),
            "hub_url": str(raw.get("hub_url") or default_hub),
        }
    normalized = normalize_remote_url(server)
    existing_id = str(raw.get("device_id") or "").strip()
    did = validate_device_id(device_id if device_id is not None and str(device_id).strip() else existing_id)
    existing_name = str(raw.get("device_name") or "").strip()
    dname = validate_device_name(device_name if device_name is not None and str(device_name).strip() else (existing_name or did))
    raw["remote_url"] = normalized
    raw["hub_url"] = normalized
    raw["device_id"] = did
    raw["device_name"] = dname
    _write_json_atomic(path, raw)
    return {
        "remote_url": normalized,
        "device_id": did,
        "device_name": dname,
        "hub_url": normalized,
    }


def _write_json_atomic(path: Path, payload: dict[str, Any]) -> None:
    try:
        mode = path.stat().st_mode & 0o777
    except OSError:
        mode = 0o600
    tmp = path.with_name(f".{path.name}.tmp-{os.getpid()}-{threading.get_ident()}")
    try:
        tmp.write_text(json_text(payload) + "\n", encoding="utf-8")
        try:
            os.chmod(tmp, mode)
        except OSError:
            pass
        os.replace(tmp, path)
    except OSError as exc:
        try:
            if tmp.exists():
                tmp.unlink()
        except OSError:
            pass
        raise BridgeError("config_error", f"无法写入配置文件 {path}：{exc}") from None