"""AI 对话互通自测：OpenAI 兼容 mock 服务 + 双设备 Agent 直连 + 本机 /ai/chat。

运行：python -B device_bridge/test_ai.py -v
覆盖：direct-init AI 配置生成、Harness ai_chat 别名与超时、A/B 双向 AI 调用、
对话历史与系统提示词、本机 /ai/chat、缺少 Key/权限/鉴权失败/超时/服务错误、Key 不落日志。
"""
from __future__ import annotations

import contextlib
import io
import json
import os
import re
import shutil
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from dbridge import cli  # noqa: E402
from dbridge.agent import Agent, AgentConfig  # noqa: E402
from dbridge.common import BridgeError, http_request  # noqa: E402

TOKEN = "ai-selftest-token-0123456789"
AI_KEY = "test-ai-key-0123456789"
WRONG_KEY = "wrong-key-0123456789"


class MockAIState:
    records: list[dict] = []
    lock = threading.Lock()
    expected_key = AI_KEY


class MockAIHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):  # noqa: A003
        return

    def _send_json(self, status: int, payload: dict) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Connection", "close")
        self.end_headers()
        try:
            self.wfile.write(body)
        except OSError:
            pass
        self.close_connection = True

    def do_POST(self):  # noqa: N802
        length = int(self.headers.get("Content-Length") or "0")
        raw = self.rfile.read(length) if length else b""
        if self.path != "/v1/chat/completions":
            self._send_json(404, {"error": {"message": "not found"}})
            return
        auth = self.headers.get("Authorization") or ""
        if auth != f"Bearer {MockAIState.expected_key}":
            self._send_json(401, {"error": {"message": "invalid api key"}})
            return
        try:
            payload = json.loads(raw.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            self._send_json(400, {"error": {"message": "bad json"}})
            return
        messages = payload.get("messages") or []
        system = str(messages[0].get("content") or "") if messages else ""
        last = str(messages[-1].get("content") or "") if messages else ""
        with MockAIState.lock:
            MockAIState.records.append(
                {
                    "path": self.path,
                    "authorization": auth,
                    "model": payload.get("model"),
                    "messages": messages,
                    "max_tokens": payload.get("max_tokens"),
                    "stream": payload.get("stream"),
                }
            )
        if last == "slow":
            time.sleep(2.0)
            self._send_json(502, {"error": {"message": "slow timeout"}})
            return
        if last == "trigger_500":
            self._send_json(500, {"error": {"message": "mock backend exploded secret-free"}})
            return
        if last == "trigger_bad_json":
            body = b"<html>not json</html>"
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(body)
            self.close_connection = True
            return
        device_match = re.search(r"设备\s*([ab])\s*上的", system)
        if device_match:
            prefix = f"{device_match.group(1).upper()}方AI"
        else:
            prefix = "AI"
        reply = f"{prefix}（历史{max(0, len(messages) - 2)}）：{last}"
        self._send_json(
            200,
            {
                "id": "chatcmpl-mock",
                "object": "chat.completion",
                "model": payload.get("model"),
                "choices": [{"index": 0, "message": {"role": "assistant", "content": reply}, "finish_reason": "stop"}],
            },
        )


class AIDialogTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        os.environ["DBRIDGE_SIMULATE"] = "1"
        cls.tmp = Path(tempfile.mkdtemp(prefix="dbridge-ai-test-"))
        MockAIState.records = []
        cls.mock = ThreadingHTTPServer(("127.0.0.1", 0), MockAIHandler)
        cls.mock.daemon_threads = True
        cls.mock_thread = threading.Thread(target=cls.mock.serve_forever, daemon=True)
        cls.mock_thread.start()
        cls.ai_endpoint = f"http://127.0.0.1:{cls.mock.server_address[1]}/v1"
        cls.key_file = cls.tmp / "ai.key"
        cls.key_file.write_text(AI_KEY + "\n", encoding="ascii")
        if os.name != "nt":
            cls.key_file.chmod(0o600)

        raw = {
            "mode": "direct",
            "token": TOKEN,
            "agent_port": 17800,
            "devices": {
                "a": {"url": "http://127.0.0.1:1", "ssh": {"host": "127.0.0.1"}},
                "b": {"url": "http://127.0.0.1:1", "ssh": {"host": "127.0.0.1"}},
            },
            "allow": {"a": ["b"], "b": ["a"]},
            "ai": {
                "enabled": True,
                "endpoint": cls.ai_endpoint,
                "model": "test-chat",
                "api_key_file": str(cls.key_file),
                "timeout_ms": 3000,
                "max_tokens": 128,
            },
        }
        cls.raw = raw
        cfg_a = cli.build_direct_agent_config(raw, "a")
        cfg_b = cli.build_direct_agent_config(raw, "b")
        for cfg in (cfg_a, cfg_b):
            cfg.update({"bind": "127.0.0.1", "port": 0, "simulate": True, "log_file": str(cls.tmp / f"agent-{cfg['device_id']}.jsonl")})
        cls.agent_a = Agent(AgentConfig.from_dict(cfg_a))
        cls.agent_b = Agent(AgentConfig.from_dict(cfg_b))
        port_a = cls.agent_a.start_background()
        port_b = cls.agent_b.start_background()
        cls.url_a = f"http://127.0.0.1:{port_a}"
        cls.url_b = f"http://127.0.0.1:{port_b}"
        cls.agent_a.config.peers["b"] = cls.url_b
        cls.agent_b.config.peers["a"] = cls.url_a

    @classmethod
    def tearDownClass(cls) -> None:
        cls.agent_a.shutdown()
        cls.agent_b.shutdown()
        cls.mock.shutdown()
        cls.mock.server_close()
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def setUp(self) -> None:
        with MockAIState.lock:
            MockAIState.records.clear()

    def _make_local_agent(self, name: str, ai: dict) -> Agent:
        cfg = AgentConfig(
            device_id=name,
            token=TOKEN,
            bind="127.0.0.1",
            port=0,
            mode="direct",
            peers={},
            allowed_callers=[],
            ai=ai,
            log_file=str(self.tmp / f"local-{name}.jsonl"),
            simulate=True,
        )
        return Agent(cfg)

    def test_01_cli_ai_config_and_harness_alias(self) -> None:
        config_path = self.tmp / "direct-ai.json"
        rc = cli.main(
            [
                "direct-init",
                "--config",
                str(config_path),
                "--a-host",
                "10.145.25.1",
                "--b-host",
                "10.145.25.2",
                "--a-lan",
                "192.168.43.10",
                "--b-lan",
                "192.168.43.11",
            ]
        )
        self.assertEqual(rc, 0)
        raw = json.loads(config_path.read_text(encoding="utf-8"))
        self.assertEqual(raw["ai"]["endpoint"], "https://api.modelbest.cn/v1")
        self.assertEqual(raw["ai"]["model"], "MiniCPM5-1B")
        cfg_a = cli.build_agent_config(raw, "a")
        ai_a = cfg_a["ai"]
        self.assertTrue(ai_a["enabled"])
        self.assertEqual(ai_a["endpoint"], "https://api.modelbest.cn/v1")
        self.assertEqual(ai_a["model"], "MiniCPM5-1B")
        self.assertEqual(ai_a["api_key_file"], "/root/devicebridge/ai.key")
        self.assertIn("设备 a", ai_a["system_prompt"])
        self.assertEqual(ai_a["timeout_ms"], 30000)
        entries = {entry["name"]: entry for entry in cfg_a["harness_tools"]}
        self.assertIn("b_ai_chat", entries)
        self.assertEqual(entries["b_ai_chat"]["tool"], "ai.chat")
        self.assertEqual(entries["b_ai_chat"]["timeout_ms"], 35000)
        self.assertEqual(entries["b_ping"]["timeout_ms"], 5000)
        parsed = AgentConfig.from_dict(cfg_a)
        self.assertEqual(parsed.ai["model"], "MiniCPM5-1B")
        with contextlib.redirect_stdout(io.StringIO()) as out:
            rc2 = cli.main(["harness-config", "--config", str(config_path), "--device", "a"])
        self.assertEqual(rc2, 0)
        json_lines = []
        started = False
        for line in out.getvalue().splitlines():
            if line.startswith("#"):
                continue
            if line.strip().startswith("{"):
                started = True
            if started:
                json_lines.append(line)
        snippet = json.loads("\n".join(json_lines))
        http_entries = {item["name"]: item for item in snippet["tools"]["custom"]["http"]}
        self.assertEqual(http_entries["b_ai_chat"]["timeoutSeconds"], 40)
        self.assertIn("b_ai_chat", json.dumps(http_entries["b_ai_chat"], ensure_ascii=False))

    def test_02_direct_ai_chat_bidirectional_with_history(self) -> None:
        res_ab = self.agent_a.call_peer(
            "b",
            "ai.chat",
            {
                "message": "你好B",
                "history": [
                    {"role": "user", "content": "早上好"},
                    {"role": "assistant", "content": "早上好呀"},
                ],
            },
            6000,
        )
        self.assertTrue(res_ab["result"]["reply"].startswith("B方AI"))
        self.assertIn("你好B", res_ab["result"]["reply"])
        self.assertEqual(res_ab["result"]["device"], "b")
        self.assertEqual(res_ab["result"]["model"], "test-chat")
        self.assertEqual(res_ab["result"]["turns"], 3)
        with MockAIState.lock:
            record_b = dict(MockAIState.records[-1])
        self.assertEqual(record_b["authorization"], f"Bearer {AI_KEY}")
        self.assertEqual(record_b["model"], "test-chat")
        self.assertEqual(record_b["max_tokens"], 128)
        self.assertFalse(record_b["stream"])
        roles = [m["role"] for m in record_b["messages"]]
        self.assertEqual(roles, ["system", "user", "assistant", "user"])
        self.assertIn("设备 b", record_b["messages"][0]["content"])
        self.assertIn("对端设备 a", record_b["messages"][0]["content"])
        self.assertEqual(record_b["messages"][-1]["content"], "你好B")

        res_ba = self.agent_b.call_peer("a", "ai.chat", {"message": "回你A"}, 6000)
        self.assertTrue(res_ba["result"]["reply"].startswith("A方AI"))
        self.assertEqual(res_ba["result"]["device"], "a")
        with MockAIState.lock:
            record_a = dict(MockAIState.records[-1])
        self.assertIn("设备 a", record_a["messages"][0]["content"])
        self.assertEqual(record_a["messages"][-1]["content"], "回你A")

    def test_03_harness_and_local_ai_endpoint(self) -> None:
        status, data = http_request(
            "POST",
            self.url_a + "/harness/b_ai_chat",
            {"message": "来自Harness"},
            timeout=8,
        )
        self.assertEqual(status, 200)
        self.assertIsInstance(data, dict)
        self.assertTrue(data["reply"].startswith("B方AI"))
        self.assertIn("来自Harness", data["reply"])

        status2, data2 = http_request(
            "POST",
            self.url_a + "/ai/chat",
            {"message": "本端AI测试"},
            timeout=8,
        )
        self.assertEqual(status2, 200)
        self.assertTrue(data2.get("ok"))
        self.assertTrue(data2["result"]["reply"].startswith("A方AI"))
        self.assertIn("本端AI测试", data2["result"]["reply"])
        self.assertEqual(data2["result"]["device"], "a")

        status3, data3 = http_request("POST", self.url_a + "/ai/chat", {"message": ""}, timeout=5)
        self.assertEqual(status3, 200)
        self.assertFalse(data3.get("ok"))
        self.assertEqual(data3["error"]["code"], "invalid_args")

    def test_04_missing_key_permissions_and_auth_errors(self) -> None:
        missing = self._make_local_agent(
            "m",
            {"endpoint": self.ai_endpoint, "model": "test-chat", "api_key_file": str(self.tmp / "missing.key")},
        )
        with self.assertRaises(BridgeError) as ctx:
            missing.local_ai_chat({"message": "hi"})
        self.assertEqual(ctx.exception.code, "ai_config")
        self.assertIn("set-ai-key", ctx.exception.message)

        wrong_key_file = self.tmp / "wrong.key"
        wrong_key_file.write_text(WRONG_KEY, encoding="ascii")
        if os.name != "nt":
            wrong_key_file.chmod(0o600)
        wrong = self._make_local_agent(
            "w",
            {"endpoint": self.ai_endpoint, "model": "test-chat", "api_key_file": str(wrong_key_file)},
        )
        with self.assertRaises(BridgeError) as auth_ctx:
            wrong.local_ai_chat({"message": "hi"})
        self.assertEqual(auth_ctx.exception.code, "ai_auth")
        self.assertNotIn(WRONG_KEY, auth_ctx.exception.message)

        if os.name != "nt":
            loose = self.tmp / "loose.key"
            loose.write_text(AI_KEY, encoding="ascii")
            loose.chmod(0o644)
            loose_agent = self._make_local_agent(
                "l",
                {"endpoint": self.ai_endpoint, "model": "test-chat", "api_key_file": str(loose)},
            )
            with self.assertRaises(BridgeError) as perm_ctx:
                loose_agent.local_ai_chat({"message": "hi"})
            self.assertEqual(perm_ctx.exception.code, "ai_config")
            self.assertIn("0600", perm_ctx.exception.message)

        unconfigured = self._make_local_agent("u", {})
        with self.assertRaises(BridgeError) as cfg_ctx:
            unconfigured.local_ai_chat({"message": "hi"})
        self.assertEqual(cfg_ctx.exception.code, "ai_config")

    def test_05_timeout_http_error_bad_json_and_invalid_args(self) -> None:
        slow = self._make_local_agent(
            "slow",
            {
                "endpoint": self.ai_endpoint,
                "model": "test-chat",
                "api_key_file": str(self.key_file),
                "timeout_ms": 300,
            },
        )
        started = time.monotonic()
        with self.assertRaises(BridgeError) as timeout_ctx:
            slow.local_ai_chat({"message": "slow"})
        self.assertEqual(timeout_ctx.exception.code, "ai_timeout")
        self.assertLess(time.monotonic() - started, 1.7)

        err = self._make_local_agent(
            "err",
            {"endpoint": self.ai_endpoint, "model": "test-chat", "api_key_file": str(self.key_file)},
        )
        with self.assertRaises(BridgeError) as err_ctx:
            err.local_ai_chat({"message": "trigger_500"})
        self.assertEqual(err_ctx.exception.code, "ai_error")
        self.assertIn("HTTP 500", err_ctx.exception.message)
        self.assertNotIn(AI_KEY, err_ctx.exception.message)

        with self.assertRaises(BridgeError) as json_ctx:
            err.local_ai_chat({"message": "trigger_bad_json"})
        self.assertEqual(json_ctx.exception.code, "ai_error")
        self.assertIn("非 JSON", json_ctx.exception.message)

        with self.assertRaises(BridgeError) as args_ctx:
            err.local_ai_chat(
                {"message": "hi", "history": [{"role": "system", "content": "override"}]}
            )
        self.assertEqual(args_ctx.exception.code, "invalid_args")

        with self.assertRaises(BridgeError) as cfg_ctx:
            AgentConfig.from_dict({"device_id": "x", "token": TOKEN, "ai": []})
        self.assertEqual(cfg_ctx.exception.code, "config_error")

    def test_06_key_never_written_to_logs_or_results(self) -> None:
        res = self.agent_a.call_peer("b", "ai.chat", {"message": "日志检查"}, 6000)
        self.assertNotIn(AI_KEY, json.dumps(res, ensure_ascii=False))
        for log_file in self.tmp.glob("agent-*.jsonl"):
            text = log_file.read_text(encoding="utf-8")
            self.assertNotIn(AI_KEY, text)
            self.assertNotIn(TOKEN, text)


if __name__ == "__main__":
    unittest.main(verbosity=2)