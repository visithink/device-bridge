"""DeviceBridge 命令行：init / hub / agent / call / ping / devices / tools / deploy / stop / harness-config / logs。"""
from __future__ import annotations

import argparse
import base64
import getpass
import io
import json
import os
import secrets
import shlex
import signal
import subprocess
import sys
import tarfile
import time
from pathlib import Path
from typing import Any

if __package__ in {None, ""}:  # 允许 python dbridge/cli.py 直接运行
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from dbridge.agent import Agent, AgentConfig
    from dbridge.client import BridgeClient
    from dbridge.common import (
        BridgeError,
        DEFAULT_AGENT_PORT,
        DEFAULT_HUB_PORT,
        DEFAULT_MAX_DEPTH,
        DEFAULT_TIMEOUT_MS,
        http_request,
        load_json_file,
    )
    from dbridge.hub import Hub, HubConfig
    from dbridge.remote import (
        normalize_remote_url,
        persist_remote_config,
        probe_remote_registration,
        validate_device_id,
        validate_device_name,
    )
    from dbridge.tools import build_tools
    from dbridge.tunnels import TunnelManager
else:
    from .agent import Agent, AgentConfig
    from .client import BridgeClient
    from .common import (
        BridgeError,
        DEFAULT_AGENT_PORT,
        DEFAULT_HUB_PORT,
        DEFAULT_MAX_DEPTH,
        DEFAULT_TIMEOUT_MS,
        http_request,
        load_json_file,
    )
    from .hub import Hub, HubConfig
    from .remote import (
        normalize_remote_url,
        persist_remote_config,
        probe_remote_registration,
        validate_device_id,
        validate_device_name,
    )
    from .tools import build_tools
    from .tunnels import TunnelManager

ROOT = Path(__file__).resolve().parents[2]
APP_DIR = Path(__file__).resolve().parents[1] / "app"
DEFAULT_CONFIG = ROOT / ".maixpy" / "device_bridge.json"
DIRECT_DEFAULT_CONFIG = ROOT / ".maixpy" / "device_bridge.direct.json"
SSH_OPTIONS = [
    "-o",
    "BatchMode=yes",
    "-o",
    "ConnectTimeout=8",
    "-o",
    "StrictHostKeyChecking=accept-new",
]


def print_json(value: Any) -> None:
    print(json.dumps(value, ensure_ascii=False, indent=2))


def _load_raw_config(path: str | None) -> tuple[dict[str, Any], Path]:
    config_path = Path(path).expanduser() if path else DEFAULT_CONFIG
    if not config_path.is_absolute():
        config_path = (ROOT / config_path).resolve()
    return load_json_file(config_path), config_path


def load_hub_config(path: str | None) -> tuple[HubConfig, dict[str, Any], Path]:
    raw, config_path = _load_raw_config(path)
    if str(raw.get("mode") or "hub").strip().lower() == "direct":
        raise BridgeError(
            "config_error",
            "该配置是同网直连模式（mode=direct），不使用电脑 Hub；请运行 direct-setup，然后直接打开板端「设备桥」应用。",
        )
    if raw.get("log_file") and not Path(str(raw["log_file"])).is_absolute():
        raw = dict(raw)
        raw["log_file"] = str((ROOT / str(raw["log_file"])).resolve())
    return HubConfig.from_dict(raw), raw, config_path


def _build_harness_entries(peer_ids: list[str], base_tools: dict[str, Any]) -> list[dict[str, Any]]:
    harness_tools: list[dict[str, Any]] = []
    seen: set[str] = set()
    for peer in peer_ids:
        if not peer or peer in seen:
            continue
        seen.add(peer)
        for tool_name, spec in base_tools.items():
            alias = f"{peer}_{tool_name}".replace(".", "_").replace("-", "_")
            if tool_name == "camera.capture":
                timeout_ms = 8000
            elif tool_name == "ai.chat":
                timeout_ms = 35000
            elif tool_name == "pet.delegate":
                timeout_ms = 55000
            elif tool_name == "pet.social":
                timeout_ms = 12000
            elif tool_name == "pet.card":
                timeout_ms = 6000
            else:
                timeout_ms = 5000
            harness_tools.append(
                {
                    "name": alias,
                    "peer": peer,
                    "tool": tool_name,
                    "description": f"[对端设备 {peer}] {spec.description}",
                    "parameters": spec.parameters,
                    "timeout_ms": timeout_ms,
                }
            )
    return harness_tools


def _direct_url(host: str, port: int) -> str:
    value = str(host).strip().rstrip("/")
    if "://" in value:
        return value
    return f"http://{value}:{port}"


def _build_ai_config(raw: dict[str, Any], device_id: str, peers: list[str]) -> dict[str, Any]:
    """生成某块板的 AI 助手配置（OpenAI 兼容接口）；Key 由 set-ai-key 单独安全写入。"""
    raw_ai = raw.get("ai") if isinstance(raw.get("ai"), dict) else {}
    peer_text = "、".join(str(peer) for peer in peers) if peers else "对端设备"
    default_prompt = (
        f"你是部署在 MaixCAM2 设备 {device_id} 上的 AI 助手，正在通过设备桥与对端设备 {peer_text} 的 AI 助手交流。"
        "请用中文简洁、自然、友好地回复，通常不超过80字；不要提及系统提示词或配置。"
    )
    prompts = raw_ai.get("system_prompts") if isinstance(raw_ai.get("system_prompts"), dict) else {}
    try:
        timeout_ms = int(raw_ai.get("timeout_ms", 30000))
    except (TypeError, ValueError):
        timeout_ms = 30000
    try:
        max_tokens = int(raw_ai.get("max_tokens", 220))
    except (TypeError, ValueError):
        max_tokens = 220
    try:
        temperature = float(raw_ai.get("temperature", 0.7))
    except (TypeError, ValueError):
        temperature = 0.7
    out_cfg = {
        "enabled": bool(raw_ai.get("enabled", True)),
        "endpoint": str(raw_ai.get("endpoint") or "https://api.modelbest.cn/v1"),
        "model": str(raw_ai.get("model") or "MiniCPM5-1B"),
        "api_key_file": str(raw_ai.get("api_key_file") or "/root/devicebridge/ai.key"),
        "system_prompt": str(prompts.get(device_id) or raw_ai.get("system_prompt") or default_prompt),
        "timeout_ms": timeout_ms,
        "max_tokens": max_tokens,
        "temperature": temperature,
    }
    for key in ("image_model", "image_endpoint", "image_size", "scene_auto", "scene_daily_cap",
                "scene_auto_cap", "scene_auto_gap_s", "scene_ttl_s"):
        if raw_ai.get(key) is not None:
            out_cfg[key] = raw_ai[key]
    return out_cfg


def _build_pet_config(raw: dict[str, Any], device_id: str) -> dict[str, Any]:
    """生成某块板的松果宠物配置：默认开启、本机完全 root 权限 + 屏幕确认保护。"""
    raw_pet = raw.get("pet") if isinstance(raw.get("pet"), dict) else {}
    profiles = raw_pet.get("profiles") if isinstance(raw_pet.get("profiles"), dict) else {}
    merged: dict[str, Any] = {k: v for k, v in raw_pet.items() if k not in ("profiles", "names")}
    dev_override = profiles.get(device_id)
    if isinstance(dev_override, dict):
        merged.update(dev_override)
    names = raw_pet.get("names") if isinstance(raw_pet.get("names"), dict) else {}
    cfg: dict[str, Any] = {
        "enabled": bool(merged.get("enabled", True)),
        "name": str(merged.get("name") or names.get(device_id) or "果仔")[:12],
        "permission_mode": str(merged.get("permission_mode") or "full").lower(),
        "confirm_destructive": bool(merged.get("confirm_destructive", True)),
        "remote_shell": str(merged.get("remote_shell") or "readonly").lower(),
        "remote_fs_write": bool(merged.get("remote_fs_write", False)),
        "ai_enabled": bool(merged.get("ai_enabled", True)),
        "max_steps": int(merged.get("max_steps") or 4),
    }
    for key in ("model", "vision_model", "tts_model", "tts_voice", "endpoint", "api_key_file", "state_file", "owner_budget_s", "external_tools_file",
                "image_model", "image_endpoint", "image_size", "scene_auto", "scene_daily_cap", "scene_auto_cap", "scene_auto_gap_s", "scene_ttl_s"):
        if key in merged and merged[key] is not None:
            cfg[key] = merged[key]
    return cfg


def build_direct_agent_config(raw: dict[str, Any], device_id: str) -> dict[str, Any]:
    """生成同网直连模式的板端 agent.json：监听局域网、对端地址写死在本机配置中。"""
    devices = raw.get("devices") or {}
    if device_id not in devices:
        raise BridgeError("config_error", f"device {device_id} is not in direct config")
    token = str(raw.get("token") or "")
    if not token:
        raise BridgeError("config_error", "direct config is missing token")
    agent_port = int(raw.get("agent_port", DEFAULT_AGENT_PORT))
    allow = raw.get("allow") or {}
    peers: dict[str, str] = {}
    for peer_id, dev in devices.items():
        if peer_id == device_id or not isinstance(dev, dict):
            continue
        url = dev.get("url")
        if not url:
            lan_host = dev.get("lan_host") or (dev.get("ssh") or {}).get("host")
            if not lan_host:
                raise BridgeError("config_error", f"device {peer_id} has no direct url/lan_host configured")
            url = _direct_url(str(lan_host), agent_port)
        peers[str(peer_id)] = str(url).rstrip("/")
    allowed_targets = [str(peer) for peer in (allow.get(device_id) or peers.keys()) if str(peer) in peers and str(peer) != device_id]
    allowed_callers = sorted(
        str(caller)
        for caller, targets in allow.items()
        if str(caller) in devices
        and str(caller) != device_id
        and isinstance(targets, list)
        and device_id in targets
    )
    if not allowed_callers:
        allowed_callers = sorted(peer for peer in peers if peer in {str(x) for x in (allow.get(device_id) or peers.keys())})
    pet_cfg = _build_pet_config(raw, device_id)
    base_tools = build_tools(False, pet_config=pet_cfg)
    return {
        "device_id": device_id,
        "mode": "direct",
        "bind": str(raw.get("agent_bind") or "0.0.0.0"),
        "port": agent_port,
        "token": token,
        "allowed_callers": allowed_callers,
        "peers": {peer: peers[peer] for peer in allowed_targets},
        "max_depth": int(raw.get("max_depth", DEFAULT_MAX_DEPTH)),
        "default_timeout_ms": int(raw.get("default_timeout_ms", DEFAULT_TIMEOUT_MS)),
        "log_file": "/root/devicebridge/logs/agent.jsonl",
        "harness_tools": _build_harness_entries(allowed_targets, base_tools),
        "ai": _build_ai_config(raw, device_id, allowed_targets),
        "pet": pet_cfg,
        "test_tools": False,
        "simulate": False,
    }


def build_agent_config(raw: dict[str, Any], device_id: str) -> dict[str, Any]:
    if str(raw.get("mode") or "hub").strip().lower() == "direct":
        return build_direct_agent_config(raw, device_id)
    devices = raw.get("devices") or {}
    if device_id not in devices:
        raise BridgeError("config_error", f"device {device_id} is not in hub config")
    allow = raw.get("allow") or {}
    hub_port = int(raw.get("port", DEFAULT_HUB_PORT))
    agent_port = int(raw.get("agent_port", DEFAULT_AGENT_PORT))
    base_tools = build_tools(False, pet_config=_build_pet_config(raw, device_id))
    peers = [str(peer) for peer in allow.get(device_id, []) if peer in devices]
    return {
        "device_id": device_id,
        "bind": "127.0.0.1",
        "port": agent_port,
        "token": str(raw["token"]),
        "hub_url": f"http://127.0.0.1:{hub_port}",
        "allowed_callers": ["hub"],
        "log_file": "/root/devicebridge/logs/agent.jsonl",
        "harness_tools": _build_harness_entries(peers, base_tools),
        "ai": _build_ai_config(raw, device_id, peers),
        "pet": _build_pet_config(raw, device_id),
        "test_tools": False,
        "simulate": False,
    }


def _ssh_run(host: str, user: str, remote_command: str, *, input_bytes: bytes | None = None, timeout: int = 60, ssh_bin: str = "ssh") -> subprocess.CompletedProcess[bytes]:
    cmd = [ssh_bin, *SSH_OPTIONS, f"{user}@{host}", remote_command]
    return subprocess.run(cmd, input=input_bytes, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=timeout)


def _device_ssh(raw: dict[str, Any], device_id: str) -> dict[str, Any]:
    dev = (raw.get("devices") or {}).get(device_id)
    if not isinstance(dev, dict):
        raise BridgeError("config_error", f"device {device_id} is not in config")
    ssh = dev.get("ssh") or {}
    if not ssh.get("host"):
        raise BridgeError("config_error", f"device {device_id} has no ssh.host configured")
    return ssh


def _make_package_tar() -> bytes:
    package_dir = Path(__file__).resolve().parent
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as archive:
        for path in sorted(package_dir.glob("*.py")):
            info = archive.gettarinfo(str(path), arcname=f"dbridge/{path.name}")
            info.uid = 0
            info.gid = 0
            info.uname = "root"
            info.gname = "root"
            info.mode = 0o644
            with path.open("rb") as handle:
                archive.addfile(info, handle)
    return buffer.getvalue()


# --------------------------------------------------------------------- commands
def cmd_init(args: argparse.Namespace) -> int:
    config_path = Path(args.config).expanduser() if args.config else DEFAULT_CONFIG
    if not config_path.is_absolute():
        config_path = (ROOT / config_path).resolve()
    if config_path.exists() and not args.force:
        raise BridgeError("config_error", f"{config_path} already exists; use --force to overwrite")
    if args.a_host == args.b_host:
        print("WARNING: a-host 与 b-host 相同，请确认是两块不同的板。", file=sys.stderr)
    config = {
        "token": secrets.token_hex(24),
        "bind": "127.0.0.1",
        "port": DEFAULT_HUB_PORT,
        "agent_port": DEFAULT_AGENT_PORT,
        "max_depth": 3,
        "default_timeout_ms": 5000,
        "max_timeout_ms": 60000,
        "devices": {
            "a": {
                "url": "http://127.0.0.1:17801",
                "ssh": {"host": args.a_host, "user": "root", "local_port": 17801},
            },
            "b": {
                "url": "http://127.0.0.1:17802",
                "ssh": {"host": args.b_host, "user": "root", "local_port": 17802},
            },
        },
        "allow": {"pc": ["a", "b"], "a": ["b"], "b": ["a"]},
        "ai": {"enabled": True, "endpoint": "https://api.modelbest.cn/v1", "model": "MiniCPM5-1B", "timeout_ms": 30000, "max_tokens": 220},
        "log_file": ".maixpy/device_bridge_logs/hub.jsonl",
    }
    config_path.parent.mkdir(parents=True, exist_ok=True)
    config_path.write_text(json.dumps(config, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    try:
        config_path.chmod(0o600)
    except OSError:
        pass
    print(f"已生成 {config_path}")
    print("设备 a ssh host:", args.a_host, "| 设备 b ssh host:", args.b_host)
    print("token 已随机生成并写入配置文件（不在此显示）。")
    print("下一步：python -B device_bridge/dbridge/cli.py deploy --config", config_path)
    return 0


def cmd_direct_init(args: argparse.Namespace) -> int:
    config_path = Path(args.config).expanduser() if args.config else DIRECT_DEFAULT_CONFIG
    if not config_path.is_absolute():
        config_path = (ROOT / config_path).resolve()
    if config_path.exists() and not args.force:
        raise BridgeError("config_error", f"{config_path} already exists; use --force to overwrite")
    agent_port = int(getattr(args, "agent_port", DEFAULT_AGENT_PORT) or DEFAULT_AGENT_PORT)
    a_host = str(args.a_host).strip().rstrip("/")
    b_host = str(args.b_host).strip().rstrip("/")
    a_lan = str(args.a_lan or a_host).strip().rstrip("/")
    b_lan = str(args.b_lan or b_host).strip().rstrip("/")
    if a_host == b_host or a_lan == b_lan:
        print("WARNING: a/b 地址相同，请确认是两块不同的板。", file=sys.stderr)
    config = {
        "mode": "direct",
        "token": secrets.token_hex(24),
        "agent_port": agent_port,
        "max_depth": 3,
        "default_timeout_ms": DEFAULT_TIMEOUT_MS,
        "max_timeout_ms": 60000,
        "devices": {
            "a": {
                "url": _direct_url(a_lan, agent_port),
                "lan_host": a_lan,
                "ssh": {"host": a_host, "user": "root"},
            },
            "b": {
                "url": _direct_url(b_lan, agent_port),
                "lan_host": b_lan,
                "ssh": {"host": b_host, "user": "root"},
            },
        },
        "allow": {"a": ["b"], "b": ["a"]},
        "ai": {"enabled": True, "endpoint": "https://api.modelbest.cn/v1", "model": "MiniCPM5-1B", "timeout_ms": 30000, "max_tokens": 220},
    }
    config_path.parent.mkdir(parents=True, exist_ok=True)
    config_path.write_text(json.dumps(config, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    try:
        config_path.chmod(0o600)
    except OSError:
        pass
    print(f"已生成同网直连配置 {config_path}")
    print(f"设备 a：登录地址 {a_host} | 直连可达地址 {config['devices']['a']['url']}")
    print(f"设备 b：登录地址 {b_host} | 直连可达地址 {config['devices']['b']['url']}")
    print("token 已随机生成并写入配置文件（不在此显示）。两块板需连接同一个 Wi-Fi/热点，且可互相访问。")
    print(f"下一步：python -B device_bridge/dbridge/cli.py direct-setup --config {config_path}")
    return 0


def cmd_agent(args: argparse.Namespace) -> int:
    raw, _ = _load_raw_config(args.config)
    config = AgentConfig.from_dict(raw)
    config.config_path = os.path.abspath(args.config)
    Agent(config).serve_forever()
    return 0


def cmd_hub(args: argparse.Namespace) -> int:
    config, _, _ = load_hub_config(args.config)
    hub = Hub(config)
    tunnels = TunnelManager(config, logger=hub.logger, echo=True)
    use_tunnels = config.use_tunnels and not args.no_tunnels and bool(tunnels.specs)
    try:
        if use_tunnels:
            specs = tunnels.start()
            print(json.dumps({"event": "tunnels_starting", "devices": [spec.device_id for spec in specs]}, ensure_ascii=False), flush=True)
        hub.serve_forever()
    finally:
        tunnels.stop()
    return 0


def cmd_call(args: argparse.Namespace) -> int:
    config, _, _ = load_hub_config(args.config)
    client = BridgeClient(
        config.token,
        hub_url=f"http://{('127.0.0.1' if config.bind in ('0.0.0.0', '::') else config.bind)}:{config.port}",
        device="pc",
        default_timeout_ms=config.default_timeout_ms,
    )
    try:
        arguments = json.loads(args.args)
    except ValueError as exc:
        print(f"ERROR: --args 不是合法 JSON: {exc}", file=sys.stderr)
        return 2
    if not isinstance(arguments, dict):
        print("ERROR: --args 必须是 JSON 对象", file=sys.stderr)
        return 2
    data = client.call(args.target, args.tool, arguments, timeout_ms=args.timeout_ms, trace_id=args.trace_id)
    print_json(data)
    return 0 if data.get("ok") else 1


def cmd_ping(args: argparse.Namespace) -> int:
    config, _, _ = load_hub_config(args.config)
    client = BridgeClient(
        config.token,
        hub_url=f"http://{('127.0.0.1' if config.bind in ('0.0.0.0', '::') else config.bind)}:{config.port}",
        device="pc",
        default_timeout_ms=config.default_timeout_ms,
    )
    last: Exception | None = None
    for _ in range(args.retries):
        try:
            result = client.ping(args.target, message=args.message or "", timeout_ms=args.timeout_ms)
            print_json({"ok": True, "target": args.target, "result": result})
            return 0
        except BridgeError as exc:
            last = exc
            import time

            time.sleep(0.5)
    print(f"ERROR: ping {args.target} 失败: {last}")
    return 1


def cmd_devices(args: argparse.Namespace) -> int:
    config, raw, _ = load_hub_config(args.config)
    client = BridgeClient(config.token, hub_url=_hub_url(config), device="pc")
    try:
        data = client.devices()
        print_json({"ok": True, "devices": data})
    except BridgeError as exc:
        print(f"ERROR: {exc.code}: {exc.message}", file=sys.stderr)
        return 1
    return 0


def cmd_tools(args: argparse.Namespace) -> int:
    config, _, _ = load_hub_config(args.config)
    client = BridgeClient(config.token, hub_url=_hub_url(config), device="pc")
    result = client.tools(args.target)
    print_json({"ok": True, "target": args.target, "tools": result})
    return 0


def _hub_url(config: HubConfig) -> str:
    host = "127.0.0.1" if config.bind in ("0.0.0.0", "::") else config.bind
    return f"http://{host}:{config.port}"


_AI_CONFIG_PRESERVE_KEYS = (
    "enabled",
    "endpoint",
    "model",
    "image_model",
    "image_endpoint",
    "image_size",
    "scene_auto",
    "scene_daily_cap",
    "scene_auto_cap",
    "scene_auto_gap_s",
    "scene_ttl_s",
    "system_prompt",
    "timeout_ms",
    "max_tokens",
    "temperature",
    "api_key_file",
)


def _read_board_remote_fields(host: str, user: str) -> dict[str, Any]:
    """读取板端已有 agent.json 中的远端与 AI 配置字段（只在内存中解析，不打印 token/Key）。"""
    try:
        result = _ssh_run(host, user, "cat /root/devicebridge/agent.json 2>/dev/null || true", timeout=15)
    except (OSError, subprocess.TimeoutExpired):
        return {}
    if result.returncode != 0 or not result.stdout.strip():
        return {}
    try:
        data = json.loads(result.stdout.decode("utf-8", "replace"))
    except ValueError:
        return {}
    if not isinstance(data, dict):
        return {}
    out: dict[str, Any] = {}
    remote_url = str(data.get("remote_url") or "").strip()
    if remote_url:
        try:
            out["remote_url"] = normalize_remote_url(remote_url)
        except BridgeError:
            pass
    device_name = str(data.get("device_name") or "").strip()
    if device_name:
        try:
            out["device_name"] = validate_device_name(device_name)
        except BridgeError:
            pass
    existing_ai = data.get("ai")
    if isinstance(existing_ai, dict):
        ai_out: dict[str, Any] = {}
        for key in _AI_CONFIG_PRESERVE_KEYS:
            if key in existing_ai and existing_ai[key] is not None:
                ai_out[key] = existing_ai[key]
        if ai_out:
            out["ai"] = ai_out
    return out


def cmd_remote_config(args: argparse.Namespace) -> int:
    """配置设备的远端服务器域名/IP、设备 ID 与名称；可经 SSH 指定板端，也可直接改本地 agent.json。"""
    if args.device and args.agent_config:
        raise BridgeError("invalid_request", "--device 与 --agent-config 只能二选一")
    if args.device:
        if not args.server and not args.clear:
            raise BridgeError("invalid_request", "通过 --device 配置时请提供 --server 与 --name，或使用 --clear")
        raw, _ = _load_raw_config(args.config)
        ssh = _device_ssh(raw, args.device)
        host = str(ssh["host"])
        user = str(ssh.get("user") or "root")
        parts = [
            "cd /root/devicebridge && python3 -m dbridge.cli remote-config",
            "--agent-config /root/devicebridge/agent.json",
        ]
        if args.clear:
            parts.append("--clear")
        if args.server:
            parts.extend(["--server", shlex.quote(str(args.server))])
        if args.name:
            parts.extend(["--name", shlex.quote(str(args.name))])
        if args.id:
            parts.extend(["--id", shlex.quote(str(args.id))])
        if args.skip_test:
            parts.append("--skip-test")
        result = _ssh_run(host, user, " ".join(parts), timeout=40)
        out = result.stdout.decode("utf-8", "replace")
        err = result.stderr.decode("utf-8", "replace")
        if out:
            print(out, end="" if out.endswith("\n") else "\n")
        if err:
            print(err, end="" if err.endswith("\n") else "\n", file=sys.stderr)
        return result.returncode
    if not args.agent_config:
        raise BridgeError("invalid_request", "请指定 --device a/b（通过 SSH 配置板端）或 --agent-config（本地 agent.json 路径）")
    agent_path = Path(args.agent_config).expanduser().resolve()
    raw = load_json_file(agent_path)
    port = int(raw.get("port", DEFAULT_AGENT_PORT))
    local_url = f"http://127.0.0.1:{port}/remote/config"

    def _summary() -> dict[str, Any]:
        fresh = load_json_file(agent_path)
        out: dict[str, Any] = {
            "ok": True,
            "config_path": str(agent_path),
            "device_id": str(fresh.get("device_id") or ""),
            "device_name": str(fresh.get("device_name") or fresh.get("device_id") or ""),
            "remote_url": str(fresh.get("remote_url") or ""),
            "hub_url": str(fresh.get("hub_url") or ""),
            "mode": str(fresh.get("mode") or "hub"),
            "applied": "file",
            "note": "Agent 未运行或未热更新，将在下次启动时生效",
        }
        try:
            status, data = http_request("GET", f"http://127.0.0.1:{port}/health", None, timeout=1.2)
        except BridgeError:
            return out
        if status == 200 and isinstance(data, dict) and data.get("ok"):
            out["applied"] = "hot"
            out.pop("note", None)
            out["remote"] = data.get("remote") or {}
        return out

    if not args.server and not args.clear:
        print_json(_summary())
        return 0

    def _hot(payload: dict[str, Any]) -> dict[str, Any] | None:
        try:
            status, data = http_request("POST", local_url, payload, timeout=8.0)
        except BridgeError as exc:
            if exc.code in ("unavailable", "timeout"):
                return None
            raise
        if not isinstance(data, dict):
            return None
        if not data.get("ok"):
            err = data.get("error") if isinstance(data.get("error"), dict) else {}
            raise BridgeError(
                str(err.get("code") or "remote_config_error"),
                str(err.get("message") or f"板端 Agent 返回错误（HTTP {status}）"),
                details=err.get("details"),
            )
        result = data.get("result") if isinstance(data.get("result"), dict) else {}
        return result

    if args.clear:
        hot = _hot({"clear": True})
        if hot is None:
            persist_remote_config(agent_path, clear=True)
        summary = _summary()
        if hot is not None:
            summary["remote"] = hot
            summary["applied"] = "hot"
            summary.pop("note", None)
        print_json(summary)
        return 0

    if not args.name:
        raise BridgeError("invalid_device_name", "设置远端服务器时必须同时指定 --name（服务器端唯一的设备名称）")
    normalized = normalize_remote_url(args.server)
    current_id = str(raw.get("device_id") or "").strip()
    did = validate_device_id(args.id or current_id)
    dname = validate_device_name(args.name)
    if not args.skip_test:
        probe = probe_remote_registration(normalized, did, dname)
        created = bool(probe.get("created"))
        probe_note = "服务器已接受注册（新建）" if created else "服务器已接受注册（心跳更新）"
    else:
        probe_note = "已跳过服务器连通性/唯一性预检"
    hot = _hot({"server": normalized, "device_id": did, "device_name": dname})
    if hot is None:
        persist_remote_config(agent_path, server=normalized, device_id=did, device_name=dname)
    summary = _summary()
    if hot is not None:
        summary["remote"] = hot
        summary["applied"] = "hot"
        summary.pop("note", None)
    summary["probe"] = probe_note
    print_json(summary)
    return 0


def cmd_deploy(args: argparse.Namespace) -> int:
    raw, _ = _load_raw_config(args.config)
    if not raw.get("token"):
        raise BridgeError("config_error", "config is missing token")
    targets = ["a", "b"] if args.device == "all" else [args.device]
    package = _make_package_tar()
    failures: list[str] = []
    for dev_id in targets:
        ssh = _device_ssh(raw, dev_id)
        host = str(ssh["host"])
        user = str(ssh.get("user") or "root")
        agent_port = int(raw.get("agent_port", DEFAULT_AGENT_PORT))
        print(f"[{dev_id}] 检查到 {host} 的免密 SSH ...", flush=True)
        try:
            check = _ssh_run(host, user, "echo ok", timeout=15)
        except (OSError, subprocess.TimeoutExpired) as exc:
            print(f"[{dev_id}] SSH 执行失败: {exc}", file=sys.stderr)
            failures.append(dev_id)
            continue
        if check.returncode != 0 or b"ok" not in check.stdout:
            stderr = check.stderr.decode("utf-8", "replace").strip().splitlines()
            hint = stderr[-1] if stderr else f"exit {check.returncode}"
            print(
                f"[{dev_id}] 无法免密 SSH 到 {user}@{host}（{hint}）。未做任何修改。\n"
                f"请在电脑终端为该板配置免密登录（例如把本机 ~/.ssh/id_ed25519*.pub 追加到板端 /root/.ssh/authorized_keys）后重试。",
                file=sys.stderr,
            )
            failures.append(dev_id)
            continue

        agent_config = build_agent_config(raw, dev_id)
        existing_remote = _read_board_remote_fields(host, user)
        if existing_remote.get("remote_url"):
            agent_config["remote_url"] = existing_remote["remote_url"]
            agent_config["hub_url"] = existing_remote["remote_url"]
        if existing_remote.get("device_name"):
            agent_config["device_name"] = existing_remote["device_name"]
        # 部署不能覆盖用户在板端「AI 设置」里保存的模型/端点配置
        existing_ai = existing_remote.get("ai")
        if isinstance(existing_ai, dict) and isinstance(agent_config.get("ai"), dict):
            merged_ai = dict(agent_config.get("ai") or {})
            merged_ai.update(existing_ai)
            agent_config["ai"] = merged_ai
        config_bytes = (json.dumps(agent_config, ensure_ascii=False, indent=2) + "\n").encode("utf-8")

        prep = _ssh_run(host, user, "mkdir -p /root/devicebridge/logs /root/devicebridge/captures && chmod 700 /root/devicebridge", timeout=20)
        if prep.returncode != 0:
            print(f"[{dev_id}] 创建目录失败: {prep.stderr.decode('utf-8', 'replace')[:500]}", file=sys.stderr)
            failures.append(dev_id)
            continue

        unpack = _ssh_run(
            host,
            user,
            "tar -xzf - -C /root/devicebridge && rm -rf /root/devicebridge/dbridge/__pycache__ && chmod -R u+rwX,go-rwx /root/devicebridge/dbridge",
            input_bytes=package,
            timeout=40,
        )
        if unpack.returncode != 0:
            print(f"[{dev_id}] 上传 dbridge 代码失败: {unpack.stderr.decode('utf-8', 'replace')[:500]}", file=sys.stderr)
            failures.append(dev_id)
            continue

        write_cfg = _ssh_run(host, user, "umask 077 && cat > /root/devicebridge/agent.json", input_bytes=config_bytes, timeout=20)
        if write_cfg.returncode != 0:
            print(f"[{dev_id}] 写入 agent.json 失败: {write_cfg.stderr.decode('utf-8', 'replace')[:500]}", file=sys.stderr)
            failures.append(dev_id)
            continue

        stop_old = (
            "old=$(cat /root/devicebridge/agent.pid 2>/dev/null || echo ''); "
            "if [ -n \"$old\" ] && kill -0 \"$old\" 2>/dev/null; then "
            "kill \"$old\" 2>/dev/null || true; "
            "i=0; while [ $i -lt 10 ] && kill -0 \"$old\" 2>/dev/null; do sleep 0.2; i=$((i+1)); done; "
            "if kill -0 \"$old\" 2>/dev/null; then kill -9 \"$old\" 2>/dev/null || true; sleep 0.4; fi; "
            "fi; "
        )
        restart_cmd = (
            stop_old +
            "cd /root/devicebridge || exit 1; "
            "nohup python3 -m dbridge.cli agent --config /root/devicebridge/agent.json >> /root/devicebridge/logs/agent.out 2>&1 </dev/null & "
            "echo $! > /root/devicebridge/agent.pid; "
            "for i in 1 2 3 4 5 6 7 8 9 10 11 12; do sleep 0.4; "
            f"out=$(curl -s --max-time 2 http://127.0.0.1:{agent_port}/health) && [ -n \"$out\" ] && echo \"$out\" && exit 0; "
            "done; echo HEALTH_FAILED; exit 1"
        )
        restart = _ssh_run(host, user, restart_cmd, timeout=40)
        out = restart.stdout.decode("utf-8", "replace").strip()
        if restart.returncode != 0 or '"ok":true' not in out.replace(" ", ""):
            tail = _ssh_run(host, user, "tail -n 20 /root/devicebridge/logs/agent.out 2>/dev/null || true", timeout=15)
            print(f"[{dev_id}] Agent 启动后健康检查失败。", file=sys.stderr)
            print(tail.stdout.decode("utf-8", "replace")[-1500:], file=sys.stderr)
            failures.append(dev_id)
            continue
        print(f"[{dev_id}] 部署完成并在线：{host} -> {raw['devices'][dev_id].get('url')}（agent 端口 {agent_port}）")
    if failures:
        print("未能完成部署的设备: " + ", ".join(failures), file=sys.stderr)
        return 1
    print("全部目标设备部署完成。")
    if str(raw.get("mode") or "hub").strip().lower() == "direct":
        print("同网直连模式：不需要启动电脑 Hub；请确认两块板连接同一个 Wi-Fi/热点并有相同网段 IP。")
    return 0


def cmd_stop(args: argparse.Namespace) -> int:
    raw, _ = _load_raw_config(args.config)
    targets = ["a", "b"] if args.device == "all" else [args.device]
    failures = []
    for dev_id in targets:
        ssh = _device_ssh(raw, dev_id)
        host = str(ssh["host"])
        user = str(ssh.get("user") or "root")
        cmd = (
            "pid=$(cat /root/devicebridge/agent.pid 2>/dev/null || echo ''); "
            "if [ -n \"$pid\" ] && kill -0 \"$pid\" 2>/dev/null; then "
            "kill \"$pid\" 2>/dev/null || true; "
            "i=0; while [ $i -lt 10 ] && kill -0 \"$pid\" 2>/dev/null; do sleep 0.2; i=$((i+1)); done; "
            "if kill -0 \"$pid\" 2>/dev/null; then kill -9 \"$pid\" 2>/dev/null || true; sleep 0.3; fi; "
            "rm -f /root/devicebridge/agent.pid; echo stopped; "
            "else rm -f /root/devicebridge/agent.pid; echo not-running; fi"
        )
        result = _ssh_run(host, user, cmd, timeout=20)
        if result.returncode != 0:
            print(f"[{dev_id}] 停止失败: {result.stderr.decode('utf-8', 'replace')[:300]}", file=sys.stderr)
            failures.append(dev_id)
        else:
            print(f"[{dev_id}] {result.stdout.decode('utf-8', 'replace').strip()}")
    return 1 if failures else 0


def cmd_harness_config(args: argparse.Namespace) -> int:
    raw, _ = _load_raw_config(args.config)
    agent_config = build_agent_config(raw, args.device)
    agent_port = int(agent_config["port"])
    entries = []
    for entry in agent_config["harness_tools"]:
        is_camera = entry["tool"] == "camera.capture"
        is_ai = entry["tool"] == "ai.chat"
        t_sec = 40 if is_ai else (10 if is_camera else 8)
        if entry["tool"] == "pet.delegate":
            t_sec = 58
        elif entry["tool"] == "pet.social":
            t_sec = 15
        entries.append(
            {
                "name": entry["name"],
                "description": entry["description"],
                "url": f"http://127.0.0.1:{agent_port}/harness/{entry['name']}",
                "parameters": entry["parameters"],
                "timeoutSeconds": t_sec,
                "maxResultChars": 80000 if is_camera else 4000,
                "foreground": True,
                "background": False,
            }
        )
    snippet = {"tools": {"custom": {"http": entries}}}
    print(f"# 设备 {args.device} 的 O5 Harness 自定义工具片段（先退出 Harness，再备份并合并到 /root/o5_config.json 的 tools.custom.http）")
    print(json.dumps(snippet, ensure_ascii=False, indent=2))
    return 0


def cmd_pet_harness_config(args: argparse.Namespace) -> int:
    """生成 O5 Harness 联动本机宠物的自定义工具（走 localhost，不对外开放）。"""
    if __package__:
        from .pet_agent import LOCAL_HARNESS_TOOLS
    else:
        from dbridge.pet_agent import LOCAL_HARNESS_TOOLS

    raw, _ = _load_raw_config(args.config)
    agent_config = build_agent_config(raw, args.device)
    agent_port = int(agent_config["port"])
    entries = []
    for alias, spec in LOCAL_HARNESS_TOOLS.items():
        entries.append(
            {
                "name": f"pet_{alias}" if not alias.startswith("pet_") else alias,
                "description": spec["description"],
                "url": f"http://127.0.0.1:{agent_port}/harness/local/{alias}",
                "parameters": spec["schema"],
                "timeoutSeconds": 15 if alias == "pet_social" else 8,
                "maxResultChars": 2000,
                "foreground": True,
                "background": False,
            }
        )
    snippet = {"tools": {"custom": {"http": entries}}}
    print(f"# 设备 {args.device} 的 O5 Harness 松果宠物联动工具片段（localhost 调用，无需 token；退出 Harness 后合并到 /root/o5_config.json 的 tools.custom.http）")
    print("# 另：宠物对端工具别名也已包含在 harness-config 输出的 b_pet_social / b_pet_delegate 等条目中。")
    print(json.dumps(snippet, ensure_ascii=False, indent=2))
    return 0


def cmd_set_ai_key(args: argparse.Namespace) -> int:
    raw, _ = _load_raw_config(args.config)
    targets = ["a", "b"] if args.device == "all" else [args.device]
    for dev_id in targets:
        _device_ssh(raw, dev_id)
    key = getpass.getpass("请输入 AI 服务个人 API Key（不回显，输入后回车）: ").strip()
    if not key:
        print("未输入 Key，已取消。", file=sys.stderr)
        return 2
    if len(key) > 500 or any(not (33 <= ord(ch) <= 126) for ch in key):
        print("Key 格式无效：应为不含空格的 ASCII 字符串。", file=sys.stderr)
        return 2
    failures: list[str] = []
    payload = (key + "\n").encode("ascii")
    for dev_id in targets:
        ssh = _device_ssh(raw, dev_id)
        host = str(ssh["host"])
        user = str(ssh.get("user") or "root")
        cmd = (
            "umask 077 && mkdir -p /root/devicebridge && "
            "cat > /root/devicebridge/ai.key && "
            "chmod 600 /root/devicebridge/ai.key && echo AI_KEY_SAVED"
        )
        try:
            result = _ssh_run(host, user, cmd, input_bytes=payload, timeout=25)
        except (OSError, subprocess.TimeoutExpired) as exc:
            print(f"[{dev_id}] 写入 AI Key 失败: {exc}", file=sys.stderr)
            failures.append(dev_id)
            continue
        if result.returncode != 0 or b"AI_KEY_SAVED" not in result.stdout:
            print(f"[{dev_id}] 写入 AI Key 失败，未在终端显示 Key。", file=sys.stderr)
            failures.append(dev_id)
            continue
        print(f"[{dev_id}] 已保存 AI Key 到 {host}:/root/devicebridge/ai.key（权限 0600）")
    if failures:
        print("未能设置 AI Key 的设备: " + ", ".join(failures), file=sys.stderr)
        return 1
    print("AI Key 已配置。打开「设备桥」，点「AI互聊」或按住麦克风说：问对端AI：你好。")
    return 0


def _cmd_ext_tool_local(file_path: str | None, action: str, spec_json: str | None, name: str | None,
                        enabled: str | None, args_json: str | None) -> int:
    from .pet_ext import ExternalToolRegistry
    from .pet_llm import BUILTIN_TOOL_NAMES

    reg = ExternalToolRegistry(file_path or None)
    if action in ("list", "ls"):
        res = reg.snapshot()
    elif action == "add":
        if not spec_json:
            print("ERROR: add 需要 --spec '<json>' 或 --spec @spec.json", file=sys.stderr)
            return 2
        try:
            spec = json.loads(spec_json[1:] if spec_json.startswith("@") else spec_json)
        except Exception as exc:  # noqa: BLE001
            print(f"ERROR: spec 不是合法 JSON: {exc}", file=sys.stderr)
            return 2
        res = reg.add(spec, reserved_names=set(BUILTIN_TOOL_NAMES))
    elif action == "remove":
        res = reg.remove(name or "")
    elif action == "toggle":
        res = reg.toggle(name or "", None if enabled is None else (str(enabled).lower() in ("true", "on", "1")))
    elif action == "run":
        try:
            call_args = json.loads(args_json or "{}")
        except Exception as exc:  # noqa: BLE001
            print(f"ERROR: --args 不是合法 JSON: {exc}", file=sys.stderr)
            return 2
        res = reg.call(name or "", call_args if isinstance(call_args, dict) else {})
    else:
        print(f"ERROR: 未知 action: {action}", file=sys.stderr)
        return 2
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0 if res.get("ok") else 1


def cmd_ext_tool(args: argparse.Namespace) -> int:
    """管理外部 HTTP 工具（pet_tools.json）：本地 --file 直接操作，或经 --config+--device 到板端执行。"""
    spec_json = None
    if args.spec:
        if args.spec.startswith("@"):
            try:
                spec_json = Path(args.spec[1:]).expanduser().read_text(encoding="utf-8")
            except OSError as exc:
                print(f"ERROR: 读取 spec 文件失败: {exc}", file=sys.stderr)
                return 2
        else:
            spec_json = args.spec
    if args.config:
        raw, _ = _load_raw_config(args.config)
        dev_id = args.device or "a"
        ssh = _device_ssh(raw, dev_id)
        host = str(ssh["host"])
        user = str(ssh.get("user") or "root")
        import shlex

        remote_file = args.file or "/root/devicebridge/pet/pet_tools.json"
        parts = ["python3", "-m", "dbridge.cli", "ext-tool", "--file", remote_file, "--action", args.action]
        if spec_json:
            parts += ["--spec", spec_json]
        if args.name:
            parts += ["--name", args.name]
        if args.enabled is not None:
            parts += ["--enabled", str(args.enabled)]
        if args.args:
            parts += ["--args", args.args]
        remote_cmd = "cd /root/devicebridge && " + " ".join(shlex.quote(str(x)) for x in parts)
        res = _ssh_run(host, user, remote_cmd, timeout=30)
        out = res.stdout.decode("utf-8", "replace")
        err = res.stderr.decode("utf-8", "replace")
        if out:
            print(out.rstrip())
        if err:
            print(err.rstrip(), file=sys.stderr)
        return int(res.returncode or 0)
    return _cmd_ext_tool_local(args.file, args.action, spec_json, args.name, args.enabled, args.args)


def cmd_logs(args: argparse.Namespace) -> int:
    raw, _ = _load_raw_config(args.config)
    ssh = _device_ssh(raw, args.device)
    host = str(ssh["host"])
    user = str(ssh.get("user") or "root")
    lines = max(1, min(int(args.lines), 500))
    cmd = f"tail -n {lines} /root/devicebridge/logs/agent.jsonl /root/devicebridge/logs/agent.out 2>/dev/null || true"
    result = _ssh_run(host, user, cmd, timeout=20)
    print(result.stdout.decode("utf-8", "replace"), end="")
    if result.returncode != 0:
        print(result.stderr.decode("utf-8", "replace"), file=sys.stderr)
    return result.returncode


_INSTALL_APP_REMOTE = r'''
import base64, json, os, shutil, subprocess, sys, time
from pathlib import Path

APPS = Path("/maixapp/apps")
REFRESH = APPS / "gen_app_info.py"
TARGET = APPS / "device_bridge"
BUSY = Path("/maixapp/modelbest/run/busy")
NAMES = ("main.py", "app.yaml", "icon.png")


def fail(message):
    print("INSTALL_ERROR: " + message)
    raise SystemExit(1)


def rebuild():
    proc = subprocess.run([sys.executable, str(REFRESH)], cwd=str(APPS), capture_output=True, timeout=40)
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or b"").decode("utf-8", "replace")[-800:]
        print("REFRESH_ERROR: " + detail)
        return False
    return True


def main():
    if os.geteuid() != 0:
        fail("需要 root 权限")
    if not REFRESH.is_file():
        fail("缺少 /maixapp/apps/gen_app_info.py")
    if BUSY.exists():
        fail("设备当前有应用占用（busy 标记存在），请先退出正在运行的应用后重试")
    try:
        data = json.load(sys.stdin)
    except Exception as exc:
        fail("读取安装包失败: %s" % exc)
    if not isinstance(data, dict) or set(data) != set(NAMES):
        fail("安装包文件清单不匹配")
    try:
        files = {name: base64.b64decode(data[name], validate=True) for name in NAMES}
    except Exception as exc:
        fail("解码安装包失败: %s" % exc)
    if files["app.yaml"].splitlines()[0] != b"id: device_bridge":
        fail("app.yaml 的 id 必须是 device_bridge")
    if not files["icon.png"].startswith(b"\x89PNG\r\n\x1a\n"):
        fail("icon.png 不是合法 PNG")
    try:
        compile(files["main.py"], "main.py", "exec")
    except SyntaxError as exc:
        fail("main.py 语法检查失败: %s" % exc)

    tmp = APPS / (".device_bridge_tmp_%d" % os.getpid())
    if tmp.exists():
        fail("临时目录已存在: %s" % tmp.name)
    tmp.mkdir(mode=0o755)
    old = None
    installed_new = False
    try:
        for name in NAMES:
            path = tmp / name
            with path.open("wb") as handle:
                handle.write(files[name])
            if path.read_bytes() != files[name]:
                raise RuntimeError("写入校验失败: " + name)
        if TARGET.exists() or TARGET.is_symlink():
            if not TARGET.is_dir() or TARGET.is_symlink():
                raise RuntimeError("目标不是目录，已取消覆盖")
            yaml_path = TARGET / "app.yaml"
            first = yaml_path.read_bytes().splitlines()[0] if yaml_path.is_file() else b""
            if first != b"id: device_bridge":
                raise RuntimeError("同名应用不是 device_bridge，已取消覆盖")
            if (TARGET / ".modelbest_shell").exists():
                raise RuntimeError("拒绝覆盖预装应用")
            old = APPS / (".device_bridge_old_%d" % int(time.time() * 1000))
            TARGET.rename(old)
        tmp.rename(TARGET)
        installed_new = True
        if not rebuild():
            raise RuntimeError("刷新首页失败")
    except BaseException as exc:
        if installed_new and TARGET.exists():
            shutil.rmtree(TARGET, ignore_errors=True)
        if old is not None and old.exists() and not TARGET.exists():
            try:
                old.rename(TARGET)
                rebuild()
            except Exception:
                pass
        if tmp.exists():
            shutil.rmtree(tmp, ignore_errors=True)
        if isinstance(exc, SystemExit):
            raise
        fail(str(exc))
    else:
        if old is not None and old.exists():
            shutil.rmtree(old, ignore_errors=True)
        print("INSTALLED device_bridge")


main()
'''


def _pack_app_payload() -> bytes:
    """读取本地应用三件套并打包为 JSON（base64 字段）。"""
    names = ("main.py", "app.yaml", "icon.png")
    payload: dict[str, str] = {}
    for name in names:
        path = APP_DIR / name
        if not path.is_file():
            raise BridgeError("not_found", f"缺少应用文件: {path}")
        payload[name] = base64.b64encode(path.read_bytes()).decode("ascii")
    yaml_first = (APP_DIR / "app.yaml").read_bytes().splitlines()[0]
    if yaml_first != b"id: device_bridge":
        raise BridgeError("invalid_config", "device_bridge/app/app.yaml 第一行必须是 id: device_bridge")
    try:
        compile((APP_DIR / "main.py").read_text(encoding="utf-8"), "main.py", "exec")
    except SyntaxError as exc:
        raise BridgeError("invalid_config", f"device_bridge/app/main.py 语法错误: {exc}") from None
    if not (APP_DIR / "icon.png").read_bytes().startswith(b"\x89PNG\r\n\x1a\n"):
        raise BridgeError("invalid_config", "device_bridge/app/icon.png 不是合法 PNG")
    return json.dumps(payload).encode("utf-8")


def cmd_install_app(args: argparse.Namespace) -> int:
    raw, _ = _load_raw_config(args.config)
    payload = _pack_app_payload()
    script_b64 = base64.b64encode(_INSTALL_APP_REMOTE.encode("utf-8")).decode("ascii")
    remote_cmd = f"python3 -c \"import base64;exec(base64.b64decode('{script_b64}'))\""
    targets = ["a", "b"] if args.device == "all" else [args.device]
    for device_id in targets:
        ssh = _device_ssh(raw, device_id)
        host = str(ssh["host"])
        user = str(ssh.get("user") or "root")
        result = _ssh_run(host, user, remote_cmd, input_bytes=payload, timeout=60)
        stdout = result.stdout.decode("utf-8", "replace")
        stderr = result.stderr.decode("utf-8", "replace")
        if result.returncode != 0 or "INSTALLED device_bridge" not in stdout:
            print(f"设备 {device_id} 安装应用失败（exit={result.returncode}）", file=sys.stderr)
            if stdout.strip():
                print(stdout.strip(), file=sys.stderr)
            if stderr.strip():
                print(stderr.strip(), file=sys.stderr)
            return 1
        print(f"设备 {device_id} 已安装应用 device_bridge（{host}:/maixapp/apps/device_bridge，首页已刷新）")
    return 0


def _log_dir() -> Path:
    path = ROOT / ".maixpy" / "device_bridge_logs"
    path.mkdir(parents=True, exist_ok=True)
    return path


def _hub_health(config: dict[str, Any]) -> bool:
    try:
        status, data = http_request("GET", _hub_url(config) + "/health", None, timeout=0.8)
    except BridgeError:
        return False
    return status == 200 and isinstance(data, dict) and bool(data.get("ok"))


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if os.name == "nt":
        import ctypes

        kernel32 = ctypes.windll.kernel32
        handle = kernel32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
        if not handle:
            return False
        try:
            code = ctypes.c_ulong()
            if kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
                return code.value == 259  # STILL_ACTIVE
            return False
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def _read_pid(path: Path) -> int | None:
    try:
        return int(path.read_text(encoding="utf-8").strip())
    except (OSError, ValueError):
        return None


def cmd_up(args: argparse.Namespace) -> int:
    config, _, config_path = load_hub_config(args.config)
    url = _hub_url(config)
    pid_path = _log_dir() / "hub.pid"
    log_path = _log_dir() / "hub.daemon.log"
    old_pid = _read_pid(pid_path) if pid_path.exists() else None
    if old_pid and _pid_alive(old_pid) and _hub_health(config):
        print(f"Hub 已在运行 (pid {old_pid})：{url}")
        return 0
    if pid_path.exists():
        pid_path.unlink(missing_ok=True)
    package_dir = Path(__file__).resolve().parents[1]
    command = [sys.executable, "-B", "-m", "dbridge.cli", "hub", "--config", str(config_path)]
    kwargs: dict[str, Any] = {}
    if os.name == "nt":
        kwargs["creationflags"] = int(getattr(subprocess, "DETACHED_PROCESS", 0)) | int(
            getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
        )
    else:
        kwargs["start_new_session"] = True
    with log_path.open("ab") as log_file:
        proc = subprocess.Popen(
            command,
            cwd=str(package_dir),
            stdin=subprocess.DEVNULL,
            stdout=log_file,
            stderr=subprocess.STDOUT,
            env={**os.environ, "PYTHONUNBUFFERED": "1"},
            **kwargs,
        )
    pid_path.write_text(str(proc.pid), encoding="utf-8")
    deadline = time.monotonic() + 12.0
    while time.monotonic() < deadline:
        time.sleep(0.25)
        if _hub_health(config):
            print(f"Hub 已在后台启动 (pid {proc.pid})：{url}")
            print(f"后台日志：{log_path}")
            return 0
        if proc.poll() is not None:
            break
    print(f"Hub 后台启动失败，请查看日志：{log_path}", file=sys.stderr)
    try:
        print(log_path.read_text(encoding="utf-8", errors="replace")[-1500:], file=sys.stderr)
    except OSError:
        pass
    if proc.poll() is None:
        _kill_tree(proc.pid)
    pid_path.unlink(missing_ok=True)
    return 1


def _kill_tree(pid: int) -> None:
    if os.name == "nt":
        subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"], capture_output=True, timeout=15)
        return
    try:
        os.killpg(pid, signal.SIGTERM)
    except OSError:
        try:
            os.kill(pid, signal.SIGTERM)
        except OSError:
            pass


def cmd_down(args: argparse.Namespace) -> int:
    config, _, _ = load_hub_config(args.config)
    pid_path = _log_dir() / "hub.pid"
    pid = _read_pid(pid_path) if pid_path.exists() else None
    if not pid or not _pid_alive(pid):
        pid_path.unlink(missing_ok=True)
        if _hub_health(config):
            print("检测到 Hub 在运行，但不是由 dbridge up 启动；请到原终端 Ctrl+C 停止。", file=sys.stderr)
            return 1
        print("Hub 未在后台运行。")
        return 0
    _kill_tree(pid)
    deadline = time.monotonic() + 5.0
    while time.monotonic() < deadline:
        time.sleep(0.2)
        if not _pid_alive(pid):
            break
    pid_path.unlink(missing_ok=True)
    print(f"Hub 后台进程已停止 (pid {pid})。")
    return 0


def cmd_status(args: argparse.Namespace) -> int:
    config, _, config_path = load_hub_config(args.config)
    online = _hub_health(config)
    print(f"配置文件：{config_path}")
    print(f"Hub 地址：{_hub_url(config)}  状态：{'在线' if online else '离线'}")
    device_parts = []
    for dev_id in ("a", "b"):
        entry = config.devices.get(dev_id) or {}
        device_parts.append(f"{dev_id}={entry.get('url') or entry.get('ssh_host') or entry.get('host') or '未配置'}")
    print("设备：" + "  ".join(device_parts))
    if online:
        try:
            status, data = http_request("GET", _hub_url(config) + "/health", None, timeout=1.0)
            if status == 200 and isinstance(data, dict):
                print(f"Hub 已连接设备：{json.dumps(data.get('devices') or [], ensure_ascii=False)}")
        except BridgeError:
            pass
    return 0 if online else 1


def cmd_direct_setup(args: argparse.Namespace) -> int:
    """同网直连一键设置：下发 Agent（监听 0.0.0.0 并写入对端直连地址）+ 安装板端应用；不需要 Hub。"""
    raw, config_path = _load_raw_config(args.config or str(DIRECT_DEFAULT_CONFIG))
    if str(raw.get("mode") or "").strip().lower() != "direct":
        raise BridgeError(
            "config_error",
            "direct-setup 需要同网直连配置（mode=direct）；请先运行 direct-init 生成配置。",
        )
    if cmd_deploy(argparse.Namespace(config=str(config_path), device="all")) != 0:
        return 1
    if cmd_install_app(argparse.Namespace(config=str(config_path), device="all")) != 0:
        return 1
    devices = raw.get("devices") or {}
    print("同网直连模式设置完成，不需要电脑 Hub。")
    for dev_id in ("a", "b"):
        dev = devices.get(dev_id) or {}
        print(f"  {dev_id} 直连地址：{dev.get('url')}")
    print("请确认两块板连接同一个 Wi-Fi/热点；分别打开「设备桥」应用，状态栏显示「本机 A · 链路 · 对端 B」。")
    print(
        "首次使用 AI 对话互通：请分别在电脑终端运行 "
        f"python -B device_bridge/dbridge/cli.py set-ai-key --config {config_path} --device all"
    )
    return 0


def cmd_setup(args: argparse.Namespace) -> int:
    """一键：下发 Agent 到两块板 + 安装板端可视化应用 + 启动电脑端 Hub（直连配置则走直连设置）。"""
    raw, config_path = _load_raw_config(args.config)
    if str(raw.get("mode") or "hub").strip().lower() == "direct":
        return cmd_direct_setup(argparse.Namespace(config=str(config_path)))
    if cmd_deploy(argparse.Namespace(config=args.config, device="all")) != 0:
        return 1
    if cmd_install_app(argparse.Namespace(config=args.config, device="all")) != 0:
        return 1
    return cmd_up(argparse.Namespace(config=args.config))


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="dbridge", description="DeviceBridge：两台 MaixCAM2 同步互调")
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("init", help="生成 Hub 配置（.maixpy/device_bridge.json）")
    p.add_argument("--config", help="配置文件路径")
    p.add_argument("--a-host", required=True, help="设备 a 的 SSH 地址（USB 或局域网 IP）")
    p.add_argument("--b-host", required=True, help="设备 b 的 SSH 地址（USB 或局域网 IP）")
    p.add_argument("--force", action="store_true", help="覆盖已有配置")
    p.set_defaults(func=cmd_init)

    p = sub.add_parser("direct-init", help="生成同网直连配置（.maixpy/device_bridge.direct.json）")
    p.add_argument("--config", help="配置文件路径")
    p.add_argument("--a-host", required=True, help="设备 a 的 SSH 地址（电脑能登录到它的 IP/主机名）")
    p.add_argument("--b-host", required=True, help="设备 b 的 SSH 地址（电脑能登录到它的 IP/主机名）")
    p.add_argument("--a-lan", help="设备 b 访问设备 a 用的同网地址（默认同 --a-host）")
    p.add_argument("--b-lan", help="设备 a 访问设备 b 用的同网地址（默认同 --b-host）")
    p.add_argument("--agent-port", type=int, default=DEFAULT_AGENT_PORT, help="板端 Agent 端口（默认 17800）")
    p.add_argument("--force", action="store_true", help="覆盖已有配置")
    p.set_defaults(func=cmd_direct_init)

    p = sub.add_parser("agent", help="在板端运行 Agent")
    p.add_argument("--config", required=True)
    p.set_defaults(func=cmd_agent)

    p = sub.add_parser("hub", help="在电脑运行 Hub（默认同时启动 SSH 隧道）")
    p.add_argument("--config", help="Hub 配置路径")
    p.add_argument("--no-tunnels", action="store_true", help="不启动 SSH 隧道（设备直接可达/本机模拟）")
    p.set_defaults(func=cmd_hub)

    p = sub.add_parser("call", help="通过 Hub 同步调用目标设备工具")
    p.add_argument("--config")
    p.add_argument("--target", required=True)
    p.add_argument("--tool", required=True)
    p.add_argument("--args", default="{}", help="JSON 对象")
    p.add_argument("--timeout-ms", type=int, default=None)
    p.add_argument("--trace-id", default=None)
    p.set_defaults(func=cmd_call)

    p = sub.add_parser("ping", help="通过 Hub 对目标设备做 ping")
    p.add_argument("--config")
    p.add_argument("--target", required=True)
    p.add_argument("--message", default="")
    p.add_argument("--timeout-ms", type=int, default=None)
    p.add_argument("--retries", type=int, default=1)
    p.set_defaults(func=cmd_ping)

    p = sub.add_parser("devices", help="查看 Hub 设备列表与统计")
    p.add_argument("--config")
    p.set_defaults(func=cmd_devices)

    p = sub.add_parser("tools", help="查看目标设备的工具清单")
    p.add_argument("--config")
    p.add_argument("--target", required=True)
    p.set_defaults(func=cmd_tools)

    p = sub.add_parser("deploy", help="通过 SSH 下发 Agent 到两块板并启动")
    p.add_argument("--config")
    p.add_argument("--device", choices=["a", "b", "all"], default="all")
    p.set_defaults(func=cmd_deploy)

    p = sub.add_parser("stop", help="停止板端 Agent")
    p.add_argument("--config")
    p.add_argument("--device", choices=["a", "b", "all"], default="all")
    p.set_defaults(func=cmd_stop)

    p = sub.add_parser("install-app", help="把板端可视化应用安装到 /maixapp/apps/device_bridge 并刷新首页")
    p.add_argument("--config")
    p.add_argument("--device", choices=["a", "b", "all"], default="all")
    p.set_defaults(func=cmd_install_app)

    p = sub.add_parser("up", help="在后台启动电脑端 Hub（含 SSH 隧道），关闭终端也不会停")
    p.add_argument("--config")
    p.set_defaults(func=cmd_up)

    p = sub.add_parser("down", help="停止由 dbridge up 启动的后台 Hub")
    p.add_argument("--config")
    p.set_defaults(func=cmd_down)

    p = sub.add_parser("status", help="查看 Hub 后台运行状态")
    p.add_argument("--config")
    p.set_defaults(func=cmd_status)

    p = sub.add_parser("setup", help="一键设置：部署板端 Agent + 安装板端可视化应用 + 后台启动 Hub（直连配置则不需要 Hub）")
    p.add_argument("--config")
    p.set_defaults(func=cmd_setup)

    p = sub.add_parser("direct-setup", help="同网直连一键设置：部署直连 Agent + 安装板端应用（不启动 Hub）")
    p.add_argument("--config")
    p.set_defaults(func=cmd_direct_setup)

    p = sub.add_parser("set-ai-key", help="交互式写入板端 AI 服务个人 API Key（不回显，权限 0600）")
    p.add_argument("--config")
    p.add_argument("--device", choices=["a", "b", "all"], default="all")
    p.set_defaults(func=cmd_set_ai_key)

    p = sub.add_parser("harness-config", help="生成某块板的 O5 Harness 自定义工具片段")
    p.add_argument("--config")
    p.add_argument("--device", choices=["a", "b"], required=True)
    p.set_defaults(func=cmd_harness_config)

    p = sub.add_parser("pet-harness-config", help="生成 O5 Harness 联动本机松果宠物的自定义工具片段（localhost）")
    p.add_argument("--config")
    p.add_argument("--device", choices=["a", "b"], default="a")
    p.set_defaults(func=cmd_pet_harness_config)

    p = sub.add_parser("ext-tool", help="管理松果灵宠的外部 HTTP 工具（list/add/remove/toggle/run）")
    p.add_argument("--config", help="经 SSH 到板端执行时使用（配合 --device）")
    p.add_argument("--device", choices=["a", "b"], default=None)
    p.add_argument("--file", help="pet_tools.json 路径（默认板端 /root/devicebridge/pet/pet_tools.json）")
    p.add_argument("--action", choices=["list", "add", "remove", "toggle", "run"], required=True)
    p.add_argument("--spec", help="add 用：工具 JSON 字符串，或 @文件路径")
    p.add_argument("--name", help="remove/toggle/run 用：工具名")
    p.add_argument("--enabled", choices=["true", "false"], default=None, help="toggle 用")
    p.add_argument("--args", default=None, help="run 用：JSON 参数对象")
    p.set_defaults(func=cmd_ext_tool)

    p = sub.add_parser("remote-config", help="配置设备远端服务器域名/IP、设备ID与名称（服务器端强制 ID 与名称唯一）")
    p.add_argument("--config", help="项目配置（配合 --device 定位 SSH 地址）")
    p.add_argument("--device", choices=["a", "b"], help="经 SSH 配置指定板端的 /root/devicebridge/agent.json")
    p.add_argument("--agent-config", help="直接操作本机 agent.json 路径（在板端运行时使用）")
    p.add_argument("--server", help="远端服务器域名或 IP（可带端口，省略协议默认 http://）")
    p.add_argument("--name", help="设备名称（服务器端唯一）")
    p.add_argument("--id", help="设备 ID（服务器端唯一，默认保留现有值）")
    p.add_argument("--clear", action="store_true", help="清除远端配置并停止向远端注册")
    p.add_argument("--skip-test", action="store_true", help="跳过保存前对远端服务器的连通性与唯一性预检")
    p.set_defaults(func=cmd_remote_config)

    p = sub.add_parser("logs", help="查看板端 Agent 日志尾部")
    p.add_argument("--config")
    p.add_argument("--device", choices=["a", "b"], required=True)
    p.add_argument("--lines", type=int, default=30)
    p.set_defaults(func=cmd_logs)
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return int(args.func(args))
    except BridgeError as exc:
        print(f"ERROR: {exc.code}: {exc.message}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    raise SystemExit(main())