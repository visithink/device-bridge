"""同网直连模式自测：不需要电脑 Hub，两个模拟 Agent 通过 peers 直接互调。

运行：python -B device_bridge/test_direct.py -v
覆盖：direct 配置生成、双 Agent 直连、/ui/status 链路状态、Harness 代理、
鉴权/ACL、嵌套 relay 环路与深度限制、超时、离线对端。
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
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from dbridge import cli  # noqa: E402
from dbridge.agent import Agent, AgentConfig  # noqa: E402
from dbridge.common import BridgeError, http_request  # noqa: E402

TOKEN = "direct-selftest-token-0123456789"


def _harness_entries(peer: str) -> list[dict]:
    return [
        {
            "name": f"{peer}_ping",
            "peer": peer,
            "tool": "ping",
            "description": "ping peer",
            "parameters": {"type": "object", "properties": {}, "additionalProperties": False},
            "timeout_ms": 3000,
        },
        {
            "name": f"{peer}_relay",
            "peer": peer,
            "tool": "relay",
            "description": "relay via peer",
            "parameters": {"type": "object", "properties": {}, "additionalProperties": True},
            "timeout_ms": 3000,
        },
    ]


class DirectModeTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        os.environ["DBRIDGE_SIMULATE"] = "1"
        cls.tmp = Path(tempfile.mkdtemp(prefix="dbridge-direct-test-"))

        def make_config(device_id: str, peer: str, peer_url: str) -> AgentConfig:
            return AgentConfig(
                device_id=device_id,
                token=TOKEN,
                bind="127.0.0.1",
                port=0,
                mode="direct",
                peers={peer: peer_url},
                allowed_callers=[peer],
                max_depth=3,
                default_timeout_ms=2000,
                log_file=str(cls.tmp / f"agent-{device_id}.jsonl"),
                harness_tools=_harness_entries(peer),
                test_tools=True,
                simulate=True,
            )

        # 先用临时端口占位，拿到真实端口后填入 peers（Agent 端口在启动前可指定）。
        cls.agent_a = Agent(make_config("a", "b", "http://127.0.0.1:1"))
        cls.agent_b = Agent(make_config("b", "a", "http://127.0.0.1:1"))
        port_a = cls.agent_a.start_background()
        port_b = cls.agent_b.start_background()
        cls.agent_a_url = f"http://127.0.0.1:{port_a}"
        cls.agent_b_url = f"http://127.0.0.1:{port_b}"
        cls.agent_a.config.peers["b"] = cls.agent_b_url
        cls.agent_b.config.peers["a"] = cls.agent_a_url

    @classmethod
    def tearDownClass(cls) -> None:
        cls.agent_a.shutdown()
        cls.agent_b.shutdown()
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def test_01_direct_init_and_agent_config(self) -> None:
        config_path = self.tmp / "direct.json"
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
        self.assertEqual(raw.get("mode"), "direct")
        self.assertEqual(raw["devices"]["a"]["url"], "http://192.168.43.10:17800")
        self.assertEqual(raw["devices"]["b"]["url"], "http://192.168.43.11:17800")
        self.assertEqual(raw["devices"]["a"]["ssh"]["host"], "10.145.25.1")
        self.assertEqual(raw["allow"], {"a": ["b"], "b": ["a"]})

        cfg_a = cli.build_agent_config(raw, "a")
        cfg_b = cli.build_agent_config(raw, "b")
        self.assertEqual(cfg_a["mode"], "direct")
        self.assertEqual(cfg_a["bind"], "0.0.0.0")
        self.assertEqual(cfg_a["allowed_callers"], ["b"])
        self.assertEqual(cfg_a["peers"], {"b": "http://192.168.43.11:17800"})
        self.assertEqual(cfg_b["allowed_callers"], ["a"])
        self.assertEqual(cfg_b["peers"], {"a": "http://192.168.43.10:17800"})
        self.assertEqual(cfg_a["token"], cfg_b["token"])
        self.assertEqual(cfg_a["token"], raw["token"])
        names_a = {entry["name"] for entry in cfg_a["harness_tools"]}
        self.assertIn("b_ping", names_a)
        self.assertIn("b_camera_capture", names_a)
        parsed = AgentConfig.from_dict(cfg_a)
        self.assertEqual(parsed.mode, "direct")
        self.assertEqual(parsed.peers, {"b": "http://192.168.43.11:17800"})
        self.assertEqual(parsed.max_depth, 3)

    def test_02_health_and_ui_status_direct(self) -> None:
        health_a = self.agent_a.health()
        self.assertEqual(health_a["mode"], "direct")
        self.assertEqual(health_a["peers"], ["b"])
        self.assertEqual(health_a["device_id"], "a")
        status_a = self.agent_a.ui_status()
        self.assertEqual(status_a["mode"], "direct")
        self.assertTrue(status_a["link_online"])
        self.assertFalse(status_a["hub_online"])
        self.assertNotIn("hub_url", status_a)
        self.assertEqual(status_a["peers"], ["b"])
        self.assertIn("b_ping", status_a["harness_tools"])
        status_b = self.agent_b.ui_status()
        self.assertTrue(status_b["link_online"])
        self.assertEqual(status_b["peers"], ["a"])

    def test_03_bidirectional_ping_and_direct_tools(self) -> None:
        res_ab = self.agent_a.call_peer("b", "ping", {"message": "from-a"}, 2000)
        self.assertTrue(res_ab.get("ok"))
        self.assertEqual(res_ab["result"]["device"], "b")
        self.assertEqual(res_ab["result"]["echo"], "from-a")
        self.assertEqual(res_ab["caller"], "a")
        self.assertEqual(res_ab["callee"], "b")
        self.assertEqual(res_ab["chain"], ["b:ping"])

        res_ba = self.agent_b.call_peer("a", "ping", {"message": "from-b"}, 2000)
        self.assertTrue(res_ba.get("ok"))
        self.assertEqual(res_ba["result"]["device"], "a")
        self.assertEqual(res_ba["result"]["echo"], "from-b")

        info = self.agent_a.call_peer("b", "sys.info", {}, 2000)
        self.assertTrue(info["result"]["simulated"])
        self.assertEqual(info["result"]["device"], "b")
        led = self.agent_b.call_peer("a", "led.set", {"on": True}, 2000)
        self.assertTrue(led["result"]["on"])

        cap = self.agent_a.call_peer("b", "camera.capture", {"width": 160}, 4000)
        self.assertEqual(cap["result"]["mime"], "image/jpeg")
        raw = base64.b64decode(cap["result"]["image_base64"])
        self.assertTrue(raw.startswith(b"\xff\xd8"))
        self.assertTrue(raw.endswith(b"\xff\xd9"))
        self.assertEqual(hashlib.sha256(raw).hexdigest(), cap["result"]["sha256"])

        with self.assertRaises(BridgeError) as ctx:
            self.agent_a.call_peer("c", "ping", {}, 1000)
        self.assertEqual(ctx.exception.code, "unknown_target")

    def test_04_harness_local_proxy(self) -> None:
        status, data = http_request("POST", self.agent_a_url + "/harness/b_ping", {}, timeout=5)
        self.assertEqual(status, 200)
        self.assertIsInstance(data, dict)
        self.assertTrue(data.get("pong"))
        self.assertEqual(data.get("device"), "b")
        status2, data2 = http_request("POST", self.agent_a_url + "/harness/not_exist", {}, timeout=5)
        self.assertEqual(status2, 404)
        self.assertEqual(data2["error"]["code"], "unknown_tool")

    def test_05_nested_relay_loop_and_depth(self) -> None:
        # A -> B:relay -> A:ping
        nested = self.agent_a.call_peer(
            "b",
            "relay",
            {"target": "a", "tool": "ping", "arguments": {"message": "nested-b"}},
            3000,
        )
        self.assertTrue(nested["result"]["pong"])
        self.assertEqual(nested["result"]["device"], "a")
        self.assertEqual(nested["result"]["echo"], "nested-b")

        # B -> A:relay -> B:relay -> A:ping，链长 3 允许
        ok_chain = self.agent_b.call_peer(
            "a",
            "relay",
            {
                "target": "b",
                "tool": "relay",
                "arguments": {"target": "a", "tool": "ping", "arguments": {"message": "deep3"}},
            },
            3000,
        )
        self.assertEqual(ok_chain["result"]["device"], "a")
        self.assertEqual(ok_chain["result"]["echo"], "deep3")

        # 链长 4 拒绝
        with self.assertRaises(BridgeError) as deep:
            self.agent_b.call_peer(
                "a",
                "relay",
                {
                    "target": "b",
                    "tool": "relay2",
                    "arguments": {
                        "target": "a",
                        "tool": "relay2",
                        "arguments": {"target": "b", "tool": "ping", "arguments": {}},
                    },
                },
                4000,
            )
        self.assertEqual(deep.exception.code, "depth_exceeded")

        # 环路：a:relay -> b:relay -> a:relay
        with self.assertRaises(BridgeError) as loop:
            self.agent_b.call_peer(
                "a",
                "relay",
                {
                    "target": "b",
                    "tool": "relay",
                    "arguments": {"target": "a", "tool": "relay", "arguments": {}},
                },
                4000,
            )
        self.assertEqual(loop.exception.code, "loop_detected")

    def test_06_timeout(self) -> None:
        import time

        started = time.monotonic()
        with self.assertRaises(BridgeError) as ctx:
            self.agent_a.call_peer("b", "sleep", {"ms": 800}, 200)
        elapsed = time.monotonic() - started
        self.assertEqual(ctx.exception.code, "timeout")
        self.assertLess(elapsed, 1.2)
        # 超时不影响后续请求；等对端 sleep 结束
        time.sleep(0.8)
        again = self.agent_a.call_peer("b", "ping", {}, 2000)
        self.assertTrue(again["result"]["pong"])

    def test_07_acl_and_auth(self) -> None:
        payload = {"tool": "ping", "arguments": {}, "timeout_ms": 2000, "chain": ["a:ping"]}
        # 合法签名，但调用方 c 不在 allowed_callers
        status, data = http_request("POST", self.agent_a_url + "/call", payload, token=TOKEN, device="c", timeout=3)
        self.assertEqual(status, 403)
        self.assertEqual(data["error"]["code"], "forbidden")
        # 错误 token
        status2, data2 = http_request("POST", self.agent_a_url + "/call", payload, token="wrong-token", device="b", timeout=3)
        self.assertEqual(status2, 401)
        self.assertEqual(data2["error"]["code"], "unauthorized")
        # 直连请求的 caller 字段不能冒充签名设备
        payload_spoof = dict(payload, caller="spoofed")
        status3, data3 = http_request("POST", self.agent_b_url + "/call", payload_spoof, token=TOKEN, device="a", timeout=3)
        self.assertEqual(status3, 200)
        self.assertEqual(data3["caller"], "a")

    def test_08_offline_peer_ui_and_call(self) -> None:
        probe = socket.socket()
        probe.bind(("127.0.0.1", 0))
        dead_port = probe.getsockname()[1]
        probe.close()
        dead_url = f"http://127.0.0.1:{dead_port}"
        cfg = AgentConfig(
            device_id="z",
            token=TOKEN,
            port=0,
            mode="direct",
            peers={"b": dead_url},
            allowed_callers=["b"],
            log_file=None,
            harness_tools=_harness_entries("b"),
            simulate=True,
        )
        agent = Agent(cfg)
        port = agent.start_background()
        try:
            status = agent.ui_status()
            self.assertEqual(status["mode"], "direct")
            self.assertFalse(status["link_online"])
            self.assertFalse(status["hub_online"])
            with self.assertRaises(BridgeError) as ctx:
                agent.call_peer("b", "ping", {}, 4000)
            self.assertIn(ctx.exception.code, ("unavailable", "timeout"))
        finally:
            agent.shutdown()


if __name__ == "__main__":
    unittest.main(verbosity=2)