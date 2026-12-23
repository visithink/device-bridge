"""把松果宠物挂进 device_bridge：外部签名工具（pet.*）与 localhost 控制接口。"""
from __future__ import annotations

import contextlib
import time
import traceback
from typing import Any
from urllib.parse import parse_qs, unquote

from .common import BridgeError
from .pet_agent import PetEngine
from .pet_state import SOCIAL_KINDS
from .tools import CallContext, ToolSpec


def build_pet_bridge_tools(pet_config: dict[str, Any] | None = None) -> dict[str, ToolSpec]:
    """生成暴露给 /call（HMAC 签名）、Hub 中继和 /harness/<peer>_pet_* 的宠物工具。

    只暴露“宠物社交/名片/受控委派”，不直接暴露任意 shell 给网络调用方。
    """
    cfg = dict(pet_config or {})
    if cfg.get("enabled") is False:
        return {}

    def _engine(ctx: CallContext | None) -> PetEngine:
        agent = getattr(ctx, "agent", None) if ctx is not None else None
        if agent is None:
            raise BridgeError("unavailable", "pet tools require Agent context", http_status=500)
        eng = agent.pet_engine
        if eng is None:
            raise BridgeError("unavailable", "pet feature is disabled on this board", http_status=503)
        return eng

    def _card(args: dict[str, Any], ctx: CallContext | None) -> Any:
        eng = _engine(ctx)
        return eng.state.public_card(eng.device_id)

    def _social(args: dict[str, Any], ctx: CallContext | None) -> Any:
        eng = _engine(ctx)
        if ctx is None or not str(ctx.caller or "").strip() or ctx.caller in ("local", "hub"):
            raise BridgeError("forbidden", "pet.social requires a board caller identity (direct HMAC or Hub forwarded caller)", http_status=403)
        return eng.handle_social(args, ctx)

    def _delegate(args: dict[str, Any], ctx: CallContext | None) -> Any:
        eng = _engine(ctx)
        return eng.handle_delegate(args, ctx)

    return {
        "pet.card": ToolSpec(
            name="pet.card",
            description="读取对端板子上松果宠物的公开名片（昵称、等级、进化形态、心情、擅长技能，不含隐私）。",
            parameters={"type": "object", "properties": {}, "required": [], "additionalProperties": False},
            handler=_card,
            max_concurrency=4,
        ),
        "pet.social": ToolSpec(
            name="pet.social",
            description="向对端板子的宠物发送友好互动：visit(串门)、play(一起玩耍)、gift(送松果币)、message(悄悄话)、praise(夸夸)。",
            parameters={
                "type": "object",
                "properties": {
                    "kind": {"type": "string", "enum": list(SOCIAL_KINDS)},
                    "text": {"type": "string", "maxLength": 200},
                    "nuts": {"type": "integer", "minimum": 0, "maximum": 30},
                    "event_id": {"type": "string", "maxLength": 64},
                    "sender_card": {
                        "type": "object",
                        "properties": {
                            "name": {"type": "string", "maxLength": 12},
                            "level": {"type": "integer", "minimum": 1, "maximum": 999},
                            "stage_name": {"type": "string", "maxLength": 12},
                        },
                        "required": [],
                        "additionalProperties": False,
                    },
                },
                "required": ["kind"],
                "additionalProperties": False,
            },
            handler=_social,
            max_concurrency=4,
        ),
        "pet.delegate": ToolSpec(
            name="pet.delegate",
            description="让对端板子上的宠物 Agent 用它本机的工具完成一个小任务（例如查看它的系统状态），并带回它的回复。",
            parameters={
                "type": "object",
                "properties": {
                    "task": {"type": "string", "minLength": 1, "maxLength": 400},
                },
                "required": ["task"],
                "additionalProperties": False,
            },
            handler=_delegate,
            max_concurrency=1,
        ),
    }


def is_loopback_ip(remote: str) -> bool:
    return str(remote or "") in ("127.0.0.1", "::1")


def is_pet_local_path(path: str) -> bool:
    return path in ("/pet/status", "/pet/events", "/pet/action", "/pet/tools", "/pet/tasks") or path.startswith("/harness/local/")


def handle_pet_get(agent: Any, path: str, raw_query: str) -> tuple[int, dict[str, Any]]:
    query = parse_qs(raw_query or "")
    pid_val = None
    try:
        if query.get("pid"):
            pid_val = int(query["pid"][0])
    except (ValueError, TypeError):
        pid_val = None

    try:
        eng = agent.pet_engine
        if path == "/pet/status":
            return 200, eng.status(ui_pid=pid_val, mark_ui=True)
        if path == "/pet/events":
            if pid_val is not None:
                eng.touch_ui(pid_val)
            after = 0
            try:
                after = int((query.get("after") or ["0"])[0])
            except (ValueError, TypeError):
                after = 0
            out = eng.events_after(after)
            out["ok"] = True
            out["pending"] = eng.pending_for_ui()
            return 200, out
        if path == "/pet/tools":
            return 200, eng.tools_snapshot()
        if path == "/pet/tasks":
            return 200, eng.tasks_snapshot()
        return 404, {"ok": False, "error": "not_found"}
    except BridgeError as exc:
        return 200, {"ok": False, "code": exc.code, "error": exc.message}
    except Exception as exc:  # noqa: BLE001
        return 200, {"ok": False, "code": "tool_error", "error": f"{type(exc).__name__}: {exc}"[:200]}


def handle_pet_action(agent: Any, data: Any) -> tuple[int, dict[str, Any]]:
    if not isinstance(data, dict):
        return 200, {"ok": False, "code": "invalid_request", "error": "请求必须是 JSON 对象", "reply": "请求格式不对哦。"}
    try:
        result = agent.pet_engine.handle_action(data)
        result.setdefault("ok", True)
        return 200, result
    except BridgeError as exc:
        msg = exc.message
        return 200, {"ok": False, "code": exc.code, "error": msg, "reply": f"这件事我没做成：{msg}", "pending": agent.pet_engine.pending_for_ui()}
    except Exception as exc:  # noqa: BLE001
        from pathlib import Path
        from .pet_policy import redact_text

        msg = redact_text(f"{type(exc).__name__}: {exc}")[:240]
        with contextlib.suppress(Exception):
            log_path = Path(__file__).resolve().parent.parent / "logs" / "pet_errors.log"
            log_path.parent.mkdir(parents=True, exist_ok=True)
            with log_path.open("a", encoding="utf-8") as fh:
                fh.write(f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] handle_pet_action failed: {msg}\n")
                fh.write(redact_text(traceback.format_exc())[-3000:] + "\n")
        return 200, {
            "ok": False, "code": "tool_error", "error": msg,
            "reply": f"这件事我没做成：{msg[:120]}",
            "pending": agent.pet_engine.pending_for_ui(),
        }


def handle_local_harness(agent: Any, path: str, data: Any) -> str:
    alias = unquote(path[len("/harness/local/") :]).strip("/")
    try:
        return str(agent.pet_engine.handle_local_harness(alias, data if isinstance(data, dict) else {}))
    except BridgeError as exc:
        return f"ERROR[{exc.code}]: {exc.message}"
    except Exception as exc:  # noqa: BLE001
        return f"ERROR[tool_error]: {type(exc).__name__}: {str(exc)[:140]}"
