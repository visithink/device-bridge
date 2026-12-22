"""电脑双实例离线自测：无需开发板。

运行：python -B device_bridge/test_local.py -v
会在本机启动 1 个 Hub + 2 个模拟 Agent（a、b），覆盖：
双向同步调用、超时、并发锁、参数校验、ACL、鉴权与重放、环路/深度、离线对端、Harness 代理、日志。
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
import shutil
import socket
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from dbridge.agent import Agent, AgentConfig  # noqa: E402
from dbridge.client import BridgeClient  # noqa: E402
from dbridge.common import (  # noqa: E402
    BridgeError,
    http_request,
    json_bytes,
    make_auth_headers,
)
from dbridge.hub import Hub, HubConfig  # noqa: E402
from dbridge.tunnels import TunnelSpec, tunnel_command  # noqa: E402

TOKEN = "selftest-token-0123456789"


class DeviceBridgeLocalTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        os.environ["DBRIDGE_SIMULATE"] = "1"
        cls.tmp = Path(tempfile.mkdtemp(prefix="dbridge-test-"))
        hub_config = HubConfig(
            token=TOKEN,
            port=0,
            devices={"a": {"url": "http://127.0.0.1:1"}, "b": {"url": "http://127.0.0.1:1"}},
            allow={"pc": ["a", "b"], "a": ["b"], "b": ["a"]},
            max_depth=3,
            default_timeout_ms=2000,
            max_timeout_ms=10000,
            log_file=str(cls.tmp / "hub.jsonl"),
        )
        cls.hub = Hub(hub_config)
        cls.hub_port = cls.hub.start_background()
        cls.hub_url = f"http://127.0.0.1:{cls.hub_port}"

        def make_agent(device_id: str, peer: str) -> Agent:
            cfg = AgentConfig(
                device_id=device_id,
                token=TOKEN,
                port=0,
                hub_url=cls.hub_url,
                allowed_callers=["hub"],
                log_file=str(cls.tmp / f"agent-{device_id}.jsonl"),
                harness_tools=[
                    {
                        "name": f"{peer}_ping",
                        "peer": peer,
                        "tool": "ping",
                        "description": "ping peer",
                        "parameters": {"type": "object", "properties": {}, "additionalProperties": False},
                        "timeout_ms": 3000,
                    }
                ],
                test_tools=True,
                simulate=True,
            )
            return Agent(cfg)

        cls.agent_a = make_agent("a", "b")
        cls.agent_b = make_agent("b", "a")
        port_a = cls.agent_a.start_background()
        port_b = cls.agent_b.start_background()
        cls.agent_a_url = f"http://127.0.0.1:{port_a}"
        cls.agent_b_url = f"http://127.0.0.1:{port_b}"
        cls.hub.device_urls["a"] = cls.agent_a_url
        cls.hub.device_urls["b"] = cls.agent_b_url
        cls.client = BridgeClient(TOKEN, hub_url=cls.hub_url, device="pc")

    @classmethod
    def tearDownClass(cls) -> None:
        cls.agent_a.shutdown()
        cls.agent_b.shutdown()
        cls.hub.shutdown()
        shutil.rmtree(cls.tmp, ignore_errors=True)

    # -------------------------------------------------------------- basic
    def test_01_health_and_devices(self) -> None:
        health = self.client.health()
        self.assertTrue(health.get("ok"))
        self.assertEqual(health.get("service"), "devicebridge-hub")
        devices = self.client.devices()
        self.assertEqual({item["id"] for item in devices}, {"a", "b"})
        tools_a = {tool["name"] for tool in self.client.tools("a")}
        self.assertTrue({"ping", "sys.info", "led.set", "camera.capture"}.issubset(tools_a))

    def test_02_ping_bidir_and_cross_device_relay(self) -> None:
        res_a = self.client.ping("a", message="hello-a")
        self.assertTrue(res_a["pong"])
        self.assertEqual(res_a["device"], "a")
        self.assertEqual(res_a["echo"], "hello-a")
        res_b = self.client.ping("b")
        self.assertEqual(res_b["device"], "b")

        # 板 A 调板 B（经 Hub 转发）
        nested = self.client.call_ok("a", "relay", {"target": "b", "tool": "ping", "arguments": {"message": "from-a"}})
        self.assertTrue(nested["pong"])
        self.assertEqual(nested["device"], "b")
        self.assertEqual(nested["echo"], "from-a")
        # 板 B 调板 A（反向）
        nested_back = self.client.call_ok("b", "relay", {"target": "a", "tool": "ping", "arguments": {"message": "from-b"}})
        self.assertTrue(nested_back["pong"])
        self.assertEqual(nested_back["device"], "a")
        self.assertEqual(nested_back["echo"], "from-b")

    def test_03_builtin_tools(self) -> None:
        info = self.client.call_ok("a", "sys.info", {})
        self.assertEqual(info["device"], "a")
        self.assertTrue(info["simulated"])
        self.assertIsInstance(info["hostname"], str)

        on = self.client.call_ok("a", "led.set", {"on": True})
        self.assertTrue(on["on"])
        self.assertTrue(on["simulated"])
        off = self.client.call_ok("a", "led.set", {"on": False})
        self.assertFalse(off["on"])

        cap = self.client.call_ok("b", "camera.capture", {"width": 160})
        self.assertEqual(cap["mime"], "image/jpeg")
        self.assertTrue(cap["simulated"])
        raw = base64.b64decode(cap["image_base64"])
        self.assertTrue(raw.startswith(b"\xff\xd8"))
        self.assertTrue(raw.endswith(b"\xff\xd9"))
        self.assertEqual(hashlib.sha256(raw).hexdigest(), cap["sha256"])
        self.assertEqual(cap["bytes"], len(raw))
        self.assertTrue(Path(cap["path"]).exists())
        cap2 = self.client.call_ok("b", "camera.capture", {"width": 120, "inline": False})
        self.assertNotIn("image_base64", cap2)

    def test_04_timeout(self) -> None:
        started = time.monotonic()
        data = self.client.call("a", "sleep", {"ms": 800}, timeout_ms=200)
        elapsed = time.monotonic() - started
        self.assertFalse(data.get("ok"))
        self.assertEqual(data["error"]["code"], "timeout")
        self.assertLess(elapsed, 1.2)
        # 超时不影响后续请求
        self.assertTrue(self.client.call("a", "ping", {}, timeout_ms=2000)["ok"])

    def test_05_exclusive_tool_busy(self) -> None:
        result_box: dict[str, dict] = {}

        def first() -> None:
            result_box["first"] = self.client.call("a", "hold", {"ms": 700}, timeout_ms=3000)

        thread = threading.Thread(target=first)
        thread.start()
        time.sleep(0.2)
        second = self.client.call("a", "hold", {"ms": 50}, timeout_ms=1000)
        self.assertFalse(second.get("ok"))
        self.assertEqual(second["error"]["code"], "busy")
        thread.join(timeout=3)
        self.assertTrue(result_box["first"].get("ok"))
        self.assertEqual(result_box["first"]["result"]["slept_ms"], 700)
        # 释放后可以再次调用
        self.assertTrue(self.client.call("a", "hold", {"ms": 10}, timeout_ms=1000)["ok"])

    def test_06_invalid_args_and_unknown(self) -> None:
        bad = self.client.call("a", "ping", {"unexpected": 1})
        self.assertEqual(bad["error"]["code"], "invalid_args")
        missing = self.client.call("a", "led.set", {})
        self.assertEqual(missing["error"]["code"], "invalid_args")
        wrong_type = self.client.call("a", "led.set", {"on": "yes"})
        self.assertEqual(wrong_type["error"]["code"], "invalid_args")
        too_small = self.client.call("a", "sleep", {"ms": 0})
        self.assertEqual(too_small["error"]["code"], "invalid_args")
        unknown_tool = self.client.call("a", "does.not.exist", {})
        self.assertEqual(unknown_tool["error"]["code"], "unknown_tool")
        unknown_target = self.client.call("c", "ping", {})
        self.assertEqual(unknown_target["error"]["code"], "unknown_target")

    def test_07_acl_and_auth(self) -> None:
        as_a = BridgeClient(TOKEN, hub_url=self.hub_url, device="a")
        forbidden = as_a.call("a", "ping", {})
        self.assertFalse(forbidden.get("ok"))
        self.assertEqual(forbidden["error"]["code"], "forbidden")
        allowed = as_a.call("b", "ping", {})
        self.assertTrue(allowed.get("ok"))
        self.assertEqual(allowed["result"]["device"], "b")

        bad_token = BridgeClient("wrong-token", hub_url=self.hub_url, device="pc")
        denied = bad_token.call("a", "ping", {})
        self.assertFalse(denied.get("ok"))
        self.assertEqual(denied["error"]["code"], "unauthorized")

        stranger = BridgeClient(TOKEN, hub_url=self.hub_url, device="stranger")
        denied2 = stranger.call("a", "ping", {})
        self.assertFalse(denied2.get("ok"))
        self.assertEqual(denied2["error"]["code"], "unauthorized")

    def test_08_depth_limit_and_loop_detection(self) -> None:
        # 深度 3 允许：a:relay -> b:relay -> a:ping
        ok_chain = self.client.call_ok(
            "a",
            "relay",
            {"target": "b", "tool": "relay", "arguments": {"target": "a", "tool": "ping", "arguments": {}}},
            timeout_ms=3000,
        )
        self.assertTrue(ok_chain["pong"])
        self.assertEqual(ok_chain["device"], "a")
        # 深度 4 拒绝：a:relay -> b:relay -> a:relay2 -> b:ping
        too_deep = self.client.call(
            "a",
            "relay",
            {
                "target": "b",
                "tool": "relay",
                "arguments": {
                    "target": "a",
                    "tool": "relay2",
                    "arguments": {"target": "b", "tool": "ping", "arguments": {}},
                },
            },
            timeout_ms=4000,
        )
        self.assertFalse(too_deep.get("ok"))
        self.assertEqual(too_deep["error"]["code"], "depth_exceeded")
        # 环路：a:relay -> b:relay -> a:relay
        loop = self.client.call(
            "a",
            "relay",
            {
                "target": "b",
                "tool": "relay",
                "arguments": {
                    "target": "a",
                    "tool": "relay",
                    "arguments": {"target": "b", "tool": "relay", "arguments": {}},
                },
            },
            timeout_ms=4000,
        )
        self.assertFalse(loop.get("ok"))
        self.assertEqual(loop["error"]["code"], "loop_detected")

    def test_09_unavailable_target(self) -> None:
        probe = socket.socket()
        probe.bind(("127.0.0.1", 0))
        dead_port = probe.getsockname()[1]
        probe.close()
        cfg = HubConfig(
            token=TOKEN,
            port=0,
            devices={"c": {"url": f"http://127.0.0.1:{dead_port}"}},
            allow={"pc": ["c"]},
            log_file=None,
        )
        hub = Hub(cfg)
        port = hub.start_background()
        try:
            cli = BridgeClient(TOKEN, hub_url=f"http://127.0.0.1:{port}", device="pc")
            started = time.monotonic()
            # Windows 上连接被拒绝的本地端口要 ~2s 才返回，给足 4s 预算以拿到 unavailable
            data = cli.call("c", "ping", {}, timeout_ms=4000)
            self.assertFalse(data.get("ok"))
            self.assertEqual(data["error"]["code"], "unavailable")
            self.assertLess(time.monotonic() - started, 3.8)
        finally:
            hub.shutdown()

    def test_10_auth_replay_and_tamper(self) -> None:
        payload = {"target": "a", "tool": "ping", "arguments": {}, "timeout_ms": 2000, "trace_id": "replay-test"}
        body = json_bytes(payload)
        headers = {"Content-Type": "application/json", **make_auth_headers(TOKEN, "pc", "POST", "/call", body, nonce="fixed-nonce-001")}

        def post(hdrs: dict[str, str]) -> tuple[int, dict]:
            request = urllib.request.Request(self.hub_url + "/call", data=body, headers=hdrs, method="POST")
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
            try:
                with opener.open(request, timeout=3) as response:
                    return response.status, json.loads(response.read().decode("utf-8"))
            except urllib.error.HTTPError as exc:
                return exc.code, json.loads(exc.read().decode("utf-8"))

        status1, data1 = post(headers)
        self.assertEqual(status1, 200)
        self.assertTrue(data1.get("ok"))
        status2, data2 = post(headers)  # 同一 nonce 重放
        self.assertEqual(status2, 401)
        self.assertEqual(data2["error"]["code"], "unauthorized")

        tampered = dict(headers)
        tampered["X-DBridge-Sig"] = "0" * 64
        tampered["X-DBridge-Nonce"] = "fixed-nonce-002"
        status3, data3 = post(tampered)
        self.assertEqual(status3, 401)
        self.assertEqual(data3["error"]["code"], "unauthorized")

    def test_11_harness_proxy(self) -> None:
        status, data = http_request("POST", self.agent_a_url + "/harness/b_ping", {}, timeout=5)
        self.assertEqual(status, 200)
        self.assertIsInstance(data, dict)
        self.assertTrue(data.get("pong"))
        self.assertEqual(data.get("device"), "b")
        status2, data2 = http_request("POST", self.agent_a_url + "/harness/not_exist", {}, timeout=5)
        self.assertEqual(status2, 404)
        self.assertEqual(data2["error"]["code"], "unknown_tool")

    def test_12_trace_logs_and_stats(self) -> None:
        trace_id = "trace-selftest-0123456789"
        data = self.client.call("a", "ping", {"message": "trace"}, timeout_ms=2000, trace_id=trace_id)
        self.assertTrue(data.get("ok"))
        self.assertEqual(data["trace_id"], trace_id)
        recent = self.client._get("/calls?limit=20")
        self.assertTrue(any(item.get("trace_id") == trace_id for item in recent))
        hub_log = (self.tmp / "hub.jsonl").read_text(encoding="utf-8")
        self.assertIn(trace_id, hub_log)
        agent_log = (self.tmp / "agent-a.jsonl").read_text(encoding="utf-8")
        self.assertIn(trace_id, agent_log)
        stats = self.client._get("/stats")
        self.assertGreater(stats["calls"], 0)

    def test_13_tunnel_command_shape(self) -> None:
        spec = TunnelSpec(
            device_id="a",
            host="10.145.25.1",
            user="root",
            local_port=17801,
            agent_port=17800,
            hub_port=17900,
        )
        cmd = tunnel_command(spec)
        self.assertIn("BatchMode=yes", cmd)
        l_index = cmd.index("-L")
        self.assertEqual(cmd[l_index + 1], "127.0.0.1:17801:127.0.0.1:17800")
        r_index = cmd.index("-R")
        self.assertEqual(cmd[r_index + 1], "127.0.0.1:17900:127.0.0.1:17900")
        self.assertEqual(cmd[-1], "root@10.145.25.1")


if __name__ == "__main__":
    unittest.main(verbosity=2)