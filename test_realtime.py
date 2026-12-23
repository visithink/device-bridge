"""实时 AI 通话模块离线自测（不联网）。

运行：python -B -m unittest test_realtime -v
覆盖：URL 推导、PCM16/float32 编解码、会话状态机、事件解析、挂断收尾。
"""
from __future__ import annotations

import asyncio
import base64
import json
import struct
import sys
import time
import unittest
from array import array
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from dbridge.common import BridgeError  # noqa: E402
from dbridge.pet_realtime import (  # noqa: E402
    DEFAULT_REALTIME_MODEL,
    SAMPLE_RATE_IN,
    UNIT_SAMPLES,
    RealtimeCall,
    _aiohttp_connect,
    float_b64_to_pcm16,
    pcm16_to_float_b64,
    realtime_url,
    wav16k_from_pcm,
)


def _float_b64(samples: list[float]) -> str:
    return base64.b64encode(array("f", samples).tobytes()).decode("ascii")


class FakeWS:
    def __init__(self) -> None:
        self.sent: list[dict] = []
        self.closed = False
        self.incoming: asyncio.Queue = asyncio.Queue()

    async def send(self, text: str) -> None:
        self.sent.append(json.loads(text))

    async def receive(self):
        if self.closed and self.incoming.empty():
            return None
        return await self.incoming.get()

    async def close(self) -> None:
        self.closed = True
        await self.incoming.put(None)


class FakeTransport:
    """按脚本回放的假上游：queue_done → session.created → 一轮回复。"""

    def __init__(self, script: list[dict], extra_audio: int = 2) -> None:
        self.script = list(script)
        self.extra_audio = extra_audio
        self.ws = FakeWS()

    def __call__(self, url: str, headers: dict):
        self.url, self.headers = url, headers
        transport = self

        class _Conn:
            async def __aenter__(self):
                for item in transport.script:
                    await transport.ws.incoming.put(json.dumps(item))
                for _ in range(transport.extra_audio):
                    await transport.ws.incoming.put(json.dumps({
                        "type": "response.output.delta", "kind": "audio",
                        "audio": _float_b64([0.5] * 240),
                    }))
                await transport.ws.incoming.put(json.dumps({
                    "type": "response.output.delta", "kind": "text", "text": "你好呀",
                }))
                await transport.ws.incoming.put(json.dumps({
                    "type": "response.output.delta", "kind": "listen",
                }))
                await transport.ws.incoming.put(json.dumps({
                    "type": "response.spoken.end", "reason": "turn_eos", "full_text": "你好呀，我在呢",
                }))
                return transport.ws

            async def __aexit__(self, *exc):
                await transport.ws.close()
                return True

        return _Conn()


class RealtimeCodecTest(unittest.TestCase):
    def test_01_realtime_url(self) -> None:
        self.assertEqual(
            realtime_url("https://api.modelbest.cn/v1", "minicpm-o5-realtime"),
            "wss://api.modelbest.cn/v1/realtime?model=minicpm-o5-realtime&mode=audio",
        )
        self.assertTrue(realtime_url("http://10.0.0.2:8080/v1", "m").startswith("ws://10.0.0.2:8080/v1/realtime?"))
        self.assertIn("mode=video", realtime_url("https://api.modelbest.cn/v1", "m", "video"))

    def test_02_pcm_roundtrip_pads_to_one_unit(self) -> None:
        raw = b"\x00\x10" * 8000  # 0.5 秒
        b64 = pcm16_to_float_b64(raw)
        decoded = base64.b64decode(b64)
        self.assertEqual(len(decoded), UNIT_SAMPLES * 4, "必须补齐到 1 秒 16 kHz float32")
        pcm = float_b64_to_pcm16(b64)
        self.assertEqual(len(pcm), UNIT_SAMPLES * 2)
        tail = array("h")
        tail.frombytes(pcm[-8:])
        self.assertEqual(list(tail), [0, 0, 0, 0], "尾部补的是静音，不应出现爆音")

    def test_03_float_to_pcm16_clamps(self) -> None:
        pcm = float_b64_to_pcm16(_float_b64([2.0, -2.0, 0.0]))
        vals = array("h")
        vals.frombytes(pcm)
        self.assertEqual(list(vals), [32767, -32768, 0])
        self.assertEqual(float_b64_to_pcm16(""), b"")
        self.assertEqual(float_b64_to_pcm16("not-base64"), b"")


class RealtimeSessionTest(unittest.TestCase):
    def _make(self, transport: FakeTransport, key: str = "sk-test") -> RealtimeCall:
        return RealtimeCall(
            {"endpoint": "https://api.modelbest.cn/v1", "realtime_model": DEFAULT_REALTIME_MODEL},
            key,
            system_prompt="你是宠物",
            transport=transport,
        )

    def test_04_full_session_with_script(self) -> None:
        transport = FakeTransport([{"type": "session.queue_done"}, {"type": "session.created"}])
        call = self._make(transport)
        try:
            info = call.start(timeout_s=6)
            self.assertTrue(info["ok"])
            self.assertEqual(info["model"], DEFAULT_REALTIME_MODEL)
            self.assertEqual(call.state, "listening")
            self.assertEqual(transport.headers["Authorization"], "Bearer sk-test")
            self.assertIn("model=minicpm-o5-realtime", transport.url)

            # 握手顺序：session.init 带双工参数
            init = transport.ws.sent[0]
            self.assertEqual(init["type"], "session.init")
            self.assertTrue(init["payload"]["fc_duplex"])
            self.assertEqual(init["payload"]["protocol_version"], "5")
            self.assertEqual(init["payload"]["system"]["segments"][0]["text"], "你是宠物")

            # 喂一段麦克风音频，发送线程应把它送去上游
            call.feed(b"\x00\x01" * 16000)
            events: list[dict] = []
            deadline = time.monotonic() + 6.0
            while time.monotonic() < deadline:
                events.extend(call.take()["events"])
                if any(e.get("type") == "turn_end" for e in events):
                    break
                time.sleep(0.1)
            kinds = [e.get("type") for e in events]
            self.assertIn("audio", kinds)
            self.assertIn("text", kinds)
            self.assertIn("turn_end", kinds)
            audio_evt = [e for e in events if e.get("type") == "audio"][0]
            self.assertEqual(len(base64.b64decode(audio_evt["pcm_b64"])) % 2, 0)
            self.assertGreater(call.status()["audio_bytes"], 0)
            self.assertEqual(call.status()["text"], "你好呀，我在呢")

            time.sleep(0.6)  # 给发送线程一点时间把 Unit 送上去
            units = [m for m in transport.ws.sent if m["type"] == "input.append"]
            self.assertGreaterEqual(len(units), 1)
            self.assertEqual(units[0]["input"]["sample_rate"], SAMPLE_RATE_IN)
            decoded = base64.b64decode(units[0]["input"]["audio_base64"])
            self.assertEqual(len(decoded), UNIT_SAMPLES * 4, "每个 Unit 必须是 1 秒 float32")
        finally:
            call.stop()
        self.assertFalse(call.status()["alive"])
        self.assertEqual(transport.ws.sent[-1]["type"], "input.append")

    def test_05_upstream_error_is_reported(self) -> None:
        transport = FakeTransport([{
            "type": "error", "error": {"code": "queue_timeout", "message": "排队超时"},
        }])
        call = self._make(transport)
        with self.assertRaises(BridgeError) as ctx:
            call.start(timeout_s=6)
        self.assertIn("queue_timeout", str(ctx.exception.message))
        call.stop()

    def test_06_missing_key_is_rejected_before_connecting(self) -> None:
        transport = FakeTransport([])
        call = self._make(transport, key="")
        with self.assertRaises(BridgeError) as ctx:
            call.start(timeout_s=1)
        self.assertEqual(ctx.exception.code, "ai_config")
        self.assertEqual(transport.ws.sent, [])

    def test_07_feed_and_take_are_safe_when_idle(self) -> None:
        call = RealtimeCall({"endpoint": "https://api.modelbest.cn/v1"}, "sk-x")
        self.assertFalse(call.feed(b"\x00\x00")["ok"])
        batch = call.take()
        self.assertEqual(batch["events"], [])
        self.assertEqual(batch["state"], "idle")
        self.assertFalse(call.status()["alive"])


    def test_08_default_transport_returns_async_cm(self) -> None:
        # 回归：传输层曾误写成 async def，真机报 "'coroutine' object has no attribute '__aenter__'"
        import inspect

        self.assertFalse(inspect.iscoroutinefunction(_aiohttp_connect))
        try:
            conn = _aiohttp_connect("wss://example.com/v1/realtime", {})
        except BridgeError:
            self.skipTest("桌面端没有 aiohttp，跳过")
        self.assertTrue(hasattr(conn, "__aenter__") and hasattr(conn, "__aexit__"))

    def test_09_wav16k_from_pcm_resamples_to_voice_ref(self) -> None:
        src = array("h", (i % 100 for i in range(48000)))  # 48 kHz 1 秒
        wav = wav16k_from_pcm(src.tobytes(), 48000, 1)
        self.assertEqual(wav[:4], b"RIFF")
        self.assertEqual(wav[8:16], b"WAVEfmt ")
        self.assertEqual(struct.unpack("<I", wav[16:20])[0], 16, "fmt 块长度 16")
        self.assertEqual(struct.unpack("<H", wav[20:22])[0], 1, "PCM 编码")
        (channels,) = struct.unpack("<H", wav[22:24])
        self.assertEqual(channels, 1)
        (rate,) = struct.unpack("<I", wav[24:28])
        self.assertEqual(rate, 16000, "云端音色参考只认 16 kHz")
        (bits,) = struct.unpack("<H", wav[34:36])
        self.assertEqual(bits, 16)
        self.assertEqual(wav[36:40], b"data")
        samples = array("h")
        samples.frombytes(wav[44:])
        self.assertAlmostEqual(len(samples), 16000, delta=2)
        # 双声道输入要拆成单声道
        stereo = array("h", [7, 9] * 48000)
        wav2 = wav16k_from_pcm(stereo.tobytes(), 48000, 2)
        only = array("h")
        only.frombytes(wav2[44:])
        self.assertTrue(all(v == 7 for v in only[:100]))

    def test_10_fc_spoken_delta_carries_audio_and_text(self) -> None:
        """FC 双工 v5：正文与语音在 response.spoken.delta（不是 output.delta）。"""
        transport = FakeTransport([
            {"type": "session.queue_done"},
            {"type": "session.created"},
            {"type": "response.unit.started", "unit_index": 0},
            {"type": "response.spoken.delta",
             "steps": [{"kind": "text", "text": "我在听呢"}],
             "audio": _float_b64([0.25] * 480), "sample_rate": 24000},
            {"type": "response.spoken.end", "reason": "turn_eos", "full_text": "我在听呢，你说吧"},
        ])
        call = self._make(transport)
        try:
            call.start(timeout_s=6)
            events: list[dict] = []
            deadline = time.monotonic() + 6.0
            while time.monotonic() < deadline:
                events.extend(call.take()["events"])
                if any(e.get("type") == "turn_end" for e in events):
                    break
                time.sleep(0.1)
        finally:
            call.stop()
        kinds = [e.get("type") for e in events]
        self.assertIn("audio", kinds)
        self.assertIn("text", kinds)
        self.assertIn("turn_end", kinds)
        audio_evt = [e for e in events if e.get("type") == "audio"][0]
        self.assertFalse(isinstance(audio_evt.get("pcm_b64"), bytes), "事件要经 HTTP JSON，音频只能 base64")
        self.assertEqual(len(base64.b64decode(audio_evt["pcm_b64"])), 480 * 2,
                         "24 kHz float32 → PCM16 字节数等于采样*2")
        self.assertGreater(call.status()["audio_bytes"], 0)
        texts = "".join(str(e.get("text") or "") for e in events if e.get("type") == "text")
        self.assertIn("我在听呢", texts, "spoken.delta 的 steps 文字要作为 text 事件下发")


if __name__ == "__main__":
    unittest.main()
