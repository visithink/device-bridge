"""实时 AI 通话：把板端麦克风/喇叭接到 MAP 的 realtime 模型。

上层（PineaPet 前台）只做三件事：喂 16 kHz 单声道 PCM16、取走 24 kHz PCM16、
必要时挂断。鉴权、会话状态机、Unit 补静音、事件解析都在这里完成。

协议要点（MAP realtime-o5）：
  · 连接后先等 ``session.queue_done``，再发 ``session.init``，等 ``session.created``
  · 输入 ``input.append``，每个 Unit 恰好 1 秒、16 kHz 单声道 float32 PCM 的 base64
  · 输出 ``response.output.delta``，kind 为 listen / text / audio（24 kHz float32）
  · ``response.spoken.end`` 且 reason 为 turn_eos 表示这轮说完了
"""
from __future__ import annotations

import asyncio
import base64
import contextlib
import json
import queue
import struct
import threading
import time
from array import array
from typing import Any, Callable
from urllib.parse import urlsplit, urlunsplit

from .common import BridgeError

SAMPLE_RATE_IN = 16000
SAMPLE_RATE_OUT = 24000
UNIT_SAMPLES = 16000
DEFAULT_REALTIME_MODEL = "minicpm-o5-realtime"


# --------------------------------------------------------------- 编解码工具
def pcm16_to_float_b64(pcm: bytes) -> str:
    """PCM16 小端 → 补齐到 1 秒的 float32 base64。"""
    usable = pcm[: UNIT_SAMPLES * 2]
    src = array("h")
    src.frombytes(usable[: len(usable) - (len(usable) % 2)])
    vals = array("f", (v / 32768.0 for v in src))
    if len(vals) < UNIT_SAMPLES:
        vals.extend([0.0] * (UNIT_SAMPLES - len(vals)))
    return base64.b64encode(vals.tobytes()).decode("ascii")


def float_b64_to_pcm16(data_b64: str) -> bytes:
    """float32 base64 → PCM16 小端（给 aplay S16_LE 播放）。"""
    if not data_b64:
        return b""
    try:
        raw = base64.b64decode(data_b64)
    except (ValueError, TypeError):
        return b""
    usable = raw[: len(raw) - (len(raw) % 4)]
    src = array("f")
    src.frombytes(usable)
    out = array("h")
    for value in src:
        try:
            scaled = int(value * 32767.0)
        except (OverflowError, ValueError):
            scaled = 0
        out.append(32767 if scaled > 32767 else (-32768 if scaled < -32768 else scaled))
    return out.tobytes()


def wav16k_from_pcm(pcm: bytes, rate: int = 48000, channels: int = 1) -> bytes:
    """任意采样率 PCM16 → 16 kHz 单声道 WAV（云端 tts_prompt_audio 只认 16 kHz WAV）。"""
    rate = int(rate or 48000)
    channels = max(1, int(channels or 1))
    usable = pcm[: len(pcm) - (len(pcm) % (2 * channels))]
    src = array("h")
    src.frombytes(usable)
    if channels > 1:
        src = array("h", src[::channels])
    if rate != SAMPLE_RATE_IN and src:
        step = rate / float(SAMPLE_RATE_IN)
        count = int(len(src) / step)
        dst = array("h", (src[min(len(src) - 1, int(i * step))] for i in range(count)))
        src = dst
    data = src.tobytes()
    header = b"RIFF" + struct.pack("<I", 36 + len(data)) + b"WAVEfmt "
    header += struct.pack("<IHHIIHH", 16, 1, 1, SAMPLE_RATE_IN, SAMPLE_RATE_IN * 2, 2, 16)
    header += b"data" + struct.pack("<I", len(data))
    return header + data


def realtime_url(endpoint: str, model: str, mode: str = "audio") -> str:
    """由 chat 端点推出 realtime WebSocket 地址。"""
    base = str(endpoint or "https://api.modelbest.cn/v1").strip().rstrip("/")
    parts = urlsplit(base)
    scheme = "wss" if parts.scheme in ("https", "wss", "") else "ws"
    path = parts.path or "/v1"
    if not path.endswith("/realtime"):
        path = path + "/realtime"
    query = f"model={model}&mode={mode}"
    return urlunsplit((scheme, parts.netloc, path, query, ""))


def silence_unit_b64() -> str:
    return base64.b64encode(array("f", [0.0] * UNIT_SAMPLES).tobytes()).decode("ascii")


# --------------------------------------------------------------- 会话主体
class RealtimeCall:
    """一条实时通话会话（后台线程 + asyncio）。"""

    def __init__(
        self,
        ai_cfg: dict[str, Any],
        key: str,
        *,
        model: str = "",
        mode: str = "audio",
        system_prompt: str = "",
        voice_wav_b64: str = "",
        transport: Callable[..., Any] | None = None,
    ):
        self.ai_cfg = ai_cfg if isinstance(ai_cfg, dict) else {}
        self.key = str(key or "")
        self.model = str(model or self.ai_cfg.get("realtime_model") or DEFAULT_REALTIME_MODEL)
        self.mode = "video" if str(mode).lower() == "video" else "audio"
        self.system_prompt = str(system_prompt or "")
        self.voice_wav_b64 = str(voice_wav_b64 or "")
        self.transport = transport or _aiohttp_connect
        self.events: queue.Queue[dict[str, Any]] = queue.Queue(maxsize=400)
        self.state = "idle"
        self.error = ""
        self.started_at = 0.0
        self.sent_units = 0
        self.recv_audio_bytes = 0
        self.last_text = ""
        self._loop: asyncio.AbstractEventLoop | None = None
        self._ws: Any = None
        self._thread: threading.Thread | None = None
        self._running = False
        self._input: list[bytes] = []
        self._input_lock = threading.Lock()
        self._ready = threading.Event()

    # ------------------------------------------------------------ 对外接口
    def start(self, timeout_s: float = 12.0) -> dict[str, Any]:
        if self._thread is not None and self._thread.is_alive():
            return {"ok": True, "state": self.state, "reused": True}
        if not self.key:
            raise BridgeError("ai_config", "还没有配置云端 AI Key，先在「AI 设置」里扫码或填 Key。")
        self.state = "connecting"
        self.error = ""
        self._running = True
        self._ready.clear()
        self.started_at = time.time()
        self._thread = threading.Thread(target=self._thread_main, daemon=True, name="pet-realtime")
        self._thread.start()
        if not self._ready.wait(timeout_s):
            self.stop()
            raise BridgeError("ai_realtime", "实时通话连接超时，请检查网络后重试。")
        if self.error:
            raise BridgeError("ai_realtime", self.error)
        return {"ok": True, "state": self.state, "model": self.model, "mode": self.mode}

    def feed(self, pcm: bytes) -> dict[str, Any]:
        if not self._running:
            return {"ok": False, "error": "通话未开始"}
        if pcm:
            with self._input_lock:
                self._input.append(bytes(pcm))
                if len(self._input) > 8:
                    del self._input[:-8]
        return {"ok": True, "state": self.state}

    def take(self, max_events: int = 40) -> dict[str, Any]:
        out: list[dict[str, Any]] = []
        while len(out) < max_events:
            try:
                out.append(self.events.get_nowait())
            except queue.Empty:
                break
        return {
            "ok": True,
            "state": self.state,
            "error": self.error,
            "events": out,
            "text": self.last_text,
            "sent_units": self.sent_units,
            "audio_bytes": self.recv_audio_bytes,
        }

    def stop(self) -> dict[str, Any]:
        self._running = False
        thread = self._thread
        self._thread = None
        loop, ws = self._loop, self._ws
        if loop is not None and ws is not None:
            try:
                loop.call_soon_threadsafe(lambda: asyncio.ensure_future(_quiet_close(ws)))
            except RuntimeError:
                pass
        if thread is not None and thread.is_alive() and thread is not threading.current_thread():
            thread.join(timeout=3.0)
        if self.state not in ("error",):
            self.state = "closed"
        return {"ok": True, "state": self.state, "sent_units": self.sent_units, "audio_bytes": self.recv_audio_bytes}

    def status(self) -> dict[str, Any]:
        return {
            "state": self.state,
            "error": self.error,
            "model": self.model,
            "mode": self.mode,
            "sent_units": self.sent_units,
            "audio_bytes": self.recv_audio_bytes,
            "text": self.last_text,
            "alive": bool(self._thread is not None and self._thread.is_alive()),
        }

    # ------------------------------------------------------------ 内部实现
    def _emit(self, item: dict[str, Any]) -> None:
        try:
            self.events.put_nowait(item)
        except queue.Full:
            try:
                self.events.get_nowait()
                self.events.put_nowait(item)
            except queue.Empty:
                pass

    def _thread_main(self) -> None:
        try:
            asyncio.run(self._session())
        except Exception as exc:  # noqa: BLE001
            self.error = f"{type(exc).__name__}: {exc}"[:200]
            self.state = "error"
            self._emit({"type": "error", "error": self.error})
        finally:
            self._running = False
            if self.state not in ("error",):
                self.state = "closed"
            self._ready.set()

    def _next_unit(self) -> str:
        with self._input_lock:
            pcm = self._input.pop(0) if self._input else b""
        return pcm16_to_float_b64(pcm)

    async def _session(self) -> None:
        url = realtime_url(self.ai_cfg.get("endpoint"), self.model, self.mode)
        headers = {"Authorization": f"Bearer {self.key}"}
        connector = self.transport(url, headers)
        ws = await connector.__aenter__()
        loop = asyncio.get_running_loop()
        self._loop = loop
        self._ws = ws
        try:
            await self._handshake(ws)
            sender = asyncio.create_task(self._sender(ws))
            try:
                await self._receiver(ws)
            finally:
                sender.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await sender
        finally:
            with contextlib.suppress(Exception):
                await ws.close()
            with contextlib.suppress(Exception):
                await connector.__aexit__(None, None, None)
            self._loop = None
            self._ws = None

    async def _recv_json(self, ws, timeout_s: float = 15.0) -> dict[str, Any] | None:
        raw = await asyncio.wait_for(ws.receive(), timeout=timeout_s)
        if raw is None:
            return None
        if isinstance(raw, (bytes, bytearray)):
            return None
        text = raw if isinstance(raw, str) else str(raw)
        try:
            data = json.loads(text)
        except ValueError:
            return None
        return data if isinstance(data, dict) else None

    async def _handshake(self, ws) -> None:
        # 等排队完成
        for _ in range(40):
            event = await self._recv_json(ws)
            if event is None:
                continue
            if event.get("type") == "error":
                raise BridgeError("ai_realtime", _event_error(event))
            if event.get("type") == "session.queue_done":
                break
        init: dict[str, Any] = {
            "type": "session.init",
            "payload": {
                "fc_duplex": True,
                "protocol_version": "5",
                # generate_audio 为 True 时云端要求 tts_prompt_audio（音色参考），没有就直接纯文本
                "generate_audio": bool(self.voice_wav_b64),
                "config": {"decoding_policy": "constrained_decoding"},
            },
        }
        if self.voice_wav_b64:
            init["payload"]["tts_prompt_audio"] = {
                "source": "base64", "format": "wav", "data": self.voice_wav_b64,
            }
        if self.system_prompt:
            init["payload"]["system"] = {
                "segments": [{"kind": "text", "text": self.system_prompt[:2000]}],
                "tools": [],
            }
        await ws.send(json.dumps(init, ensure_ascii=False))
        for _ in range(60):
            event = await self._recv_json(ws)
            if event is None:
                continue
            if event.get("type") == "error":
                raise BridgeError("ai_realtime", _event_error(event))
            if event.get("type") == "session.created":
                self.state = "listening"
                self._emit({"type": "state", "value": "listening"})
                self._ready.set()
                return
        raise BridgeError("ai_realtime", "云端实时会话没有建立成功。")

    async def _sender(self, ws) -> None:
        next_at = time.monotonic()
        index = 0
        while self._running:
            delay = next_at - time.monotonic()
            if delay > 0:
                await asyncio.sleep(delay)
            unit = self._next_unit()
            payload = {
                "type": "input.append",
                "input": {
                    "input_id": f"unit_{index:06d}",
                    "sample_rate": SAMPLE_RATE_IN,
                    "audio_base64": unit,
                },
            }
            await ws.send(json.dumps(payload))
            index += 1
            self.sent_units += 1
            next_at += 1.0
            if next_at < time.monotonic() - 3.0:  # 落后太多就从现在重新对时
                next_at = time.monotonic() + 1.0

    async def _receiver(self, ws) -> None:
        while self._running:
            event = None
            try:
                event = await self._recv_json(ws, timeout_s=120.0)
            except asyncio.TimeoutError:
                event = None
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001
                if self._running:
                    self.error = f"{type(exc).__name__}: {exc}"[:200]
                    self.state = "error"
                    self._emit({"type": "error", "error": self.error})
                return
            if event is None:
                if not self._running:
                    return
                continue
            self._handle_event(event)

    def _handle_event(self, event: dict[str, Any]) -> None:
        etype = str(event.get("type") or "")
        if etype == "error":
            self.error = _event_error(event)
            self.state = "error"
            self._emit({"type": "error", "error": self.error})
            self._running = False
            return
        if etype == "response.spoken.delta":
            # FC 双工 v5 的正文与语音都在这里：steps（文字） + audio（24 kHz float32）
            steps = event.get("steps") or []
            piece = ""
            if isinstance(steps, list):
                for step in steps:
                    if isinstance(step, dict) and str(step.get("kind") or "") == "text":
                        piece += str(step.get("text") or "")
            if piece:
                self.last_text = (self.last_text + piece)[-400:]
                self._emit({"type": "text", "text": piece})
            raw_audio = event.get("audio")
            if raw_audio:
                pcm = float_b64_to_pcm16(str(raw_audio))
                if pcm:
                    self.recv_audio_bytes += len(pcm)
                    if self.state != "speaking":
                        self.state = "speaking"
                        self._emit({"type": "state", "value": "speaking"})
                    # 事件要经 HTTP JSON 回给前台，音频只能走 base64（bytes 不可序列化）
                    self._emit({"type": "audio", "pcm_b64": base64.b64encode(pcm).decode("ascii")})
            return
        if etype in ("response.unit.started", "response.unit.committed"):
            if self.state == "connecting":
                self.state = "listening"
                self._emit({"type": "state", "value": "listening"})
            return
        if etype == "response.output.delta":
            kind = str(event.get("kind") or "")
            if kind == "audio":
                pcm = float_b64_to_pcm16(str(event.get("audio") or event.get("audio_base64") or ""))
                if pcm:
                    self.recv_audio_bytes += len(pcm)
                    if self.state != "speaking":
                        self.state = "speaking"
                        self._emit({"type": "state", "value": "speaking"})
                    self._emit({"type": "audio", "pcm_b64": base64.b64encode(pcm).decode("ascii")})
            elif kind == "text":
                piece = str(event.get("text") or "")
                if piece:
                    self.last_text = (self.last_text + piece)[-400:]
                    self._emit({"type": "text", "text": piece})
            elif kind == "listen":
                if self.state != "listening":
                    self.state = "listening"
                    self._emit({"type": "state", "value": "listening"})
            return
        if etype == "response.spoken.end":
            # 任何结束原因都要回到 listening，否则半双工下麦克风会被一直掐住
            reason = str(event.get("reason") or "")
            full = str(event.get("full_text") or "").strip()
            if full:
                self.last_text = full[:400]
            if reason == "turn_eos":
                self._emit({"type": "turn_end", "text": full, "reason": reason})
            if self.state != "listening":
                self.state = "listening"
                self._emit({"type": "state", "value": "listening"})
            return
        if etype == "response.non_spoken.end":
            if self.state == "speaking" and str(event.get("reason") or "") in ("no_action", "eos"):
                self.state = "listening"
                self._emit({"type": "state", "value": "listening"})


class _suppress:
    pass


async def _quiet_close(ws: Any) -> None:
    with contextlib.suppress(Exception):
        await ws.close()


def _event_error(event: dict[str, Any]) -> str:
    err = event.get("error")
    if isinstance(err, dict):
        code = str(err.get("code") or "error")
        msg = str(err.get("message") or "").strip()
        return f"{code}: {msg}"[:200] if msg else code
    return str(err or "云端实时会话出错")[:200]


def _aiohttp_connect(url: str, headers: dict[str, str]):
    """默认传输层：aiohttp（板端已装）。返回异步上下文管理器，不能写成 async def。"""
    try:
        import aiohttp  # noqa: PLC0415
    except ImportError:  # pragma: no cover - 板端有 aiohttp，桌面端缺失时才走到
        raise BridgeError("ai_realtime", "缺少 aiohttp，无法建立实时通话连接。") from None

    class _Conn:
        def __init__(self) -> None:
            self._session: Any = None
            self._ws: Any = None

        async def __aenter__(self):
            self._session = aiohttp.ClientSession()
            self._ws = await self._session.ws_connect(
                url, headers=headers, heartbeat=20, max_msg_size=0,
            )
            return _AiohttpWS(self._ws)

        async def __aexit__(self, *exc: Any) -> bool:
            with contextlib.suppress(Exception):
                await self._ws.close()
            with contextlib.suppress(Exception):
                await self._session.close()
            return True

    return _Conn()


class _AiohttpWS:
    def __init__(self, ws: Any):
        self._ws = ws

    async def send(self, text: str) -> None:
        await self._ws.send_str(text)

    async def receive(self) -> str | bytes | None:
        msg = await self._ws.receive()
        if msg.type.name == "TEXT":
            return msg.data
        if msg.type.name == "BINARY":
            return msg.data
        if msg.type.name in ("CLOSE", "CLOSED", "ERROR", "CLOSING"):
            return None
        return None

    async def close(self) -> None:
        await self._ws.close()
