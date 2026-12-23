"""远端配置与服务器端设备注册表离线自测。

运行：python -B -m unittest test_remote -v
覆盖：地址/ID/名称校验、注册表唯一性与持久化、Hub 免鉴权注册接口、
设备侧自动注册/冒名冲突、配置热更新与落盘、CLI remote-config。
"""
from __future__ import annotations

import contextlib
import io
import json
import os
import shutil
import socket
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))

from dbridge import cli as cli_mod  # noqa: E402
from dbridge.agent import Agent, AgentConfig  # noqa: E402
from dbridge.common import BridgeError, http_request  # noqa: E402
from dbridge.hub import Hub, HubConfig  # noqa: E402
from dbridge.remote import (  # noqa: E402
    RemoteRegistry,
    normalize_remote_url,
    validate_device_id,
    validate_device_name,
)


def _free_port() -> int:
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    return port


def _wait_until(fn, timeout: float = 4.0, interval: float = 0.05) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if fn():
            return True
        time.sleep(interval)
    return bool(fn())


class RemoteValidationTest(unittest.TestCase):
    def test_01_normalize_remote_url(self) -> None:
        self.assertEqual(normalize_remote_url("bridge.example.com"), "http://bridge.example.com")
        self.assertEqual(normalize_remote_url("bridge.example.com:8080"), "http://bridge.example.com:8080")
        self.assertEqual(normalize_remote_url("192.168.1.20"), "http://192.168.1.20")
        self.assertEqual(normalize_remote_url("  HTTPS://Bridge.Example.COM:443/ "), "https://bridge.example.com:443")
        self.assertEqual(normalize_remote_url("http://[::1]:17900"), "http://[::1]:17900")
        for bad in ("", "   ", "ftp://x.com", "http://", "http://u:p@x.com", "http://x.com/api", "http://x.com?a=1", "x.com:99999", "a b.com"):
            with self.assertRaises(BridgeError, msg=f"should reject {bad!r}") as ctx:
                normalize_remote_url(bad)
            self.assertEqual(ctx.exception.code, "invalid_remote_url")

    def test_02_validate_device_id_and_name(self) -> None:
        self.assertEqual(validate_device_id(" a "), "a")
        self.assertEqual(validate_device_id("board_A-01.x"), "board_A-01.x")
        for bad in ("", " a b", "-a", "板A", "a" * 33, None, 3):
            with self.assertRaises(BridgeError, msg=f"should reject id {bad!r}"):
                validate_device_id(bad)
        self.assertEqual(validate_device_name("  果仔   A  "), "果仔 A")
        self.assertEqual(len(validate_device_name("松" * 32)), 32)
        for bad in ("", "   ", "x" * 33, "a\nb", "a\x00b", None, 12):
            with self.assertRaises(BridgeError, msg=f"should reject name {bad!r}"):
                validate_device_name(bad)


    def test_05_deploy_preserves_board_ai_config(self) -> None:
        board_cfg = {
            "device_name": "果仔-a",
            "remote_url": "http://hub.example.com:17900",
            "ai": {
                "enabled": True,
                "endpoint": "https://api.modelbest.cn/v1",
                "model": "MiniCPM5-15B-A2.5B",
                "timeout_ms": 22000,
                "api_key_file": "/root/devicebridge/ai.key",
                "api_key": "should-not-copy",
            },
        }
        fake = type("P", (), {"returncode": 0, "stdout": json.dumps(board_cfg).encode(), "stderr": b""})()
        with mock.patch.object(cli_mod, "_ssh_run", return_value=fake):
            got = cli_mod._read_board_remote_fields("10.0.0.5", "root")
        self.assertEqual(got.get("device_name"), "果仔-a")
        self.assertEqual(got.get("remote_url"), "http://hub.example.com:17900")
        ai = got.get("ai") or {}
        self.assertEqual(ai.get("model"), "MiniCPM5-15B-A2.5B")
        self.assertEqual(ai.get("endpoint"), "https://api.modelbest.cn/v1")
        self.assertEqual(ai.get("timeout_ms"), 22000)
        self.assertNotIn("api_key", ai)


class RemoteRegistryTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="dbridge-reg-"))
        self.path = self.tmp / "devices.json"

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_01_register_idempotent_persistence_and_conflicts(self) -> None:
        reg = RemoteRegistry(self.path)
        first = reg.register("a", "果仔A")
        self.assertTrue(first["created"])
        self.assertFalse(first["updated"])
        self.assertEqual(first["device"]["device_id"], "a")
        self.assertTrue(first["device"]["online"])
        self.assertTrue(self.path.exists())

        # 同 ID + 同名（大小写不同）视为心跳，刷新 last_seen 不新建
        time.sleep(0.01)
        beat = reg.register("A", "果仔a")
        self.assertFalse(beat["created"])
        self.assertTrue(beat["updated"])
        self.assertEqual(beat["device"]["device_id"], "a")
        self.assertEqual(beat["device"]["name"], "果仔A")
        self.assertGreaterEqual(beat["device"]["last_seen"], first["device"]["last_seen"])
        self.assertEqual(beat["device"]["registered_at"], first["device"]["registered_at"])

        # 同 ID 不同名称 -> 409 device_id_conflict
        with self.assertRaises(BridgeError) as ctx:
            reg.register("a", "另一个名字")
        self.assertEqual(ctx.exception.code, "device_id_conflict")
        self.assertEqual(ctx.exception.http_status, 409)

        # 不同 ID 但同名（大小写不敏感）-> 409 name_conflict
        with self.assertRaises(BridgeError) as ctx:
            reg.register("b", "果仔A")
        self.assertEqual(ctx.exception.code, "name_conflict")
        self.assertEqual(ctx.exception.http_status, 409)

        reg.register("b", "果仔B")
        self.assertEqual(reg.count, 2)
        self.assertEqual([d["device_id"] for d in reg.list_devices()], ["a", "b"])

        # 重载持久化
        reg2 = RemoteRegistry(self.path)
        self.assertEqual(reg2.count, 2)
        self.assertEqual(reg2.get("A")["name"], "果仔A")
        with self.assertRaises(BridgeError) as ctx:
            reg2.register("c", "果仔B")
        self.assertEqual(ctx.exception.code, "name_conflict")

        self.assertTrue(reg2.remove("b"))
        self.assertFalse(reg2.remove("b"))
        reg3 = RemoteRegistry(self.path)
        self.assertEqual([d["device_id"] for d in reg3.list_devices()], ["a"])

    def test_02_offline_flag_and_corrupt_file(self) -> None:
        reg = RemoteRegistry(self.path)
        reg.register("a", "果仔A", now=100.0)
        self.assertTrue(reg.list_devices(now=150.0)[0]["online"])
        self.assertFalse(reg.list_devices(now=500.0)[0]["online"])
        self.path.write_text("{broken", encoding="utf-8")
        with self.assertRaises(BridgeError) as ctx:
            RemoteRegistry(self.path)
        self.assertEqual(ctx.exception.code, "registry_error")


class RemoteHubAndAgentTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        os.environ["DBRIDGE_SIMULATE"] = "1"
        cls.tmp = Path(tempfile.mkdtemp(prefix="dbridge-remote-"))
        cls.hub_config = HubConfig(
            token="remote-token-0123456789",
            bind="127.0.0.1",
            port=0,
            devices={},
            allow={},
            use_tunnels=False,
            registry_file=str(cls.tmp / "devices.json"),
        )
        cls.hub = Hub(cls.hub_config)
        cls.hub_port = cls.hub.start_background()
        cls.hub_url = f"http://127.0.0.1:{cls.hub_port}"

    @classmethod
    def tearDownClass(cls) -> None:
        cls.hub.shutdown()
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def test_01_empty_hub_config_allowed(self) -> None:
        cfg = HubConfig.from_dict({"token": "t", "devices": {}, "use_tunnels": False})
        self.assertEqual(cfg.devices, {})
        with self.assertRaises(BridgeError):
            HubConfig.from_dict({"token": "", "devices": {}})

    def test_02_http_register_no_auth_and_conflicts(self) -> None:
        url = self.hub_url + "/remote/register"
        status, data = http_request("POST", url, {"device_id": "r1", "name": "远端一号"})
        self.assertEqual(status, 200)
        self.assertTrue(data["ok"])
        self.assertTrue(data["result"]["created"])
        self.assertEqual(data["result"]["device"]["device_id"], "r1")

        # 心跳幂等
        status, data = http_request("POST", url, {"device_id": "r1", "name": "远端一号"})
        self.assertEqual(status, 200)
        self.assertFalse(data["result"]["created"])
        self.assertTrue(data["result"]["updated"])

        # device_id 冲突
        status, data = http_request("POST", url, {"device_id": "r1", "name": "改名"})
        self.assertEqual(status, 409)
        self.assertFalse(data["ok"])
        self.assertEqual(data["error"]["code"], "device_id_conflict")

        # 名称冲突（含 device_name 别名字段）
        status, data = http_request("POST", url, {"device_id": "r2", "device_name": "远端一号"})
        self.assertEqual(status, 409)
        self.assertEqual(data["error"]["code"], "name_conflict")

        # 参数非法
        status, data = http_request("POST", url, {"device_id": "bad id", "name": "x"})
        self.assertEqual(status, 400)
        self.assertEqual(data["error"]["code"], "invalid_device_id")

        # 免鉴权列表与单查
        status, data = http_request("GET", self.hub_url + "/remote/devices")
        self.assertEqual(status, 200)
        self.assertTrue(data["ok"])
        ids = [d["device_id"] for d in data["result"]["devices"]]
        self.assertIn("r1", ids)
        self.assertEqual(data["result"]["count"], len(ids))
        status, data = http_request("GET", self.hub_url + "/remote/devices/R1")
        self.assertEqual(status, 200)
        self.assertEqual(data["result"]["name"], "远端一号")
        status, data = http_request("GET", self.hub_url + "/remote/devices/nope")
        self.assertEqual(status, 404)

        # 原有 /devices 仍要求鉴权
        status, data = http_request("GET", self.hub_url + "/devices")
        self.assertEqual(status, 401)

    def test_03_agent_auto_register_and_conflict(self) -> None:
        agent_cfg = AgentConfig(
            device_id="ra",
            token="t",
            bind="127.0.0.1",
            port=0,
            hub_url=self.hub_url,
            remote_url=self.hub_url,
            device_name="自动注册A",
            pet={"enabled": False},
            simulate=True,
        )
        agent = Agent(agent_cfg)
        try:
            agent.start_background()
            self.assertTrue(_wait_until(lambda: agent.remote.snapshot().get("registered")), agent.remote.snapshot())
            snap = agent.remote.snapshot()
            self.assertTrue(snap["configured"])
            self.assertTrue(snap["online"])
            self.assertEqual(snap["server_name"], "自动注册A")
            self.assertEqual(self.hub.registry.get("ra")["name"], "自动注册A")
            self.assertEqual(agent.health()["device_name"], "自动注册A")
            self.assertTrue(agent.health()["remote"]["registered"])

            # 另一块板抢注相同名称 -> 失败并记录 name_conflict
            other_cfg = AgentConfig(
                device_id="rb",
                token="t",
                bind="127.0.0.1",
                port=0,
                hub_url=self.hub_url,
                remote_url=self.hub_url,
                device_name="自动注册A",
                pet={"enabled": False},
                simulate=True,
            )
            other = Agent(other_cfg)
            try:
                other.start_background()
                self.assertTrue(_wait_until(lambda: other.remote.snapshot().get("last_error_code") == "name_conflict"), other.remote.snapshot())
                self.assertFalse(other.remote.snapshot()["registered"])
                self.assertIsNone(self.hub.registry.get("rb"))
            finally:
                other.shutdown()
        finally:
            agent.shutdown()

    def test_04_agent_apply_and_clear_persist_config(self) -> None:
        cfg_path = self.tmp / "agent_c.json"
        raw = {
            "device_id": "rc",
            "token": "secret-token-should-stay",
            "bind": "127.0.0.1",
            "port": 0,
            "hub_url": "http://127.0.0.1:17900",
            "pet": {"enabled": False},
        }
        cfg_path.write_text(json.dumps(raw, ensure_ascii=False), encoding="utf-8")
        parsed = AgentConfig.from_dict(raw)
        parsed.config_path = str(cfg_path)
        parsed.simulate = True
        agent = Agent(parsed)
        try:
            snap = agent.apply_remote_config(
                server="127.0.0.1:" + str(self.hub_port),
                device_id="rc",
                device_name="热更新C",
            )
            self.assertEqual(snap["server"], self.hub_url)
            self.assertEqual(agent.config.hub_url, self.hub_url)
            saved = json.loads(cfg_path.read_text(encoding="utf-8"))
            self.assertEqual(saved["remote_url"], self.hub_url)
            self.assertEqual(saved["hub_url"], self.hub_url)
            self.assertEqual(saved["device_name"], "热更新C")
            self.assertEqual(saved["token"], "secret-token-should-stay")
            # 未启动后台线程时 register_once 也能完成注册
            self.assertTrue(agent.remote.register_once())
            self.assertEqual(self.hub.registry.get("rc")["name"], "热更新C")

            cleared = agent.clear_remote_config()
            self.assertFalse(cleared["configured"])
            saved = json.loads(cfg_path.read_text(encoding="utf-8"))
            self.assertNotIn("remote_url", saved)
            self.assertEqual(saved["hub_url"], "http://127.0.0.1:17900")
            self.assertEqual(saved["token"], "secret-token-should-stay")
            self.assertEqual(saved["device_name"], "热更新C")

            # 校验失败不落盘
            with self.assertRaises(BridgeError):
                agent.apply_remote_config(server="ftp://bad", device_name="x")
            self.assertNotIn("remote_url", json.loads(cfg_path.read_text(encoding="utf-8")))
        finally:
            agent.shutdown()

    def test_05_cli_remote_config_file_mode_and_clear(self) -> None:
        cfg_path = self.tmp / "agent_cli.json"
        port = _free_port()
        raw = {
            "device_id": "cliA",
            "token": "cli-token-secret",
            "bind": "127.0.0.1",
            "port": port,
            "hub_url": "http://127.0.0.1:17900",
            "pet": {"enabled": False},
        }
        cfg_path.write_text(json.dumps(raw, ensure_ascii=False), encoding="utf-8")
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = cli_mod.main(
                [
                    "remote-config",
                    "--agent-config",
                    str(cfg_path),
                    "--server",
                    "127.0.0.1:" + str(self.hub_port),
                    "--name",
                    "CLI设备",
                    "--id",
                    "cliA",
                ]
            )
        self.assertEqual(rc, 0, buf.getvalue())
        out = json.loads(buf.getvalue())
        self.assertEqual(out["applied"], "file")
        self.assertNotIn("cli-token-secret", buf.getvalue())
        self.assertEqual(out["remote_url"], self.hub_url)
        self.assertEqual(self.hub.registry.get("cliA")["name"], "CLI设备")

        # 同名冲突时 CLI 失败且不改配置
        cfg2 = self.tmp / "agent_cli2.json"
        raw2 = dict(raw, device_id="cliB")
        cfg2.write_text(json.dumps(raw2, ensure_ascii=False), encoding="utf-8")
        buf2 = io.StringIO()
        with contextlib.redirect_stderr(buf2):
            rc = cli_mod.main(
                [
                    "remote-config",
                    "--agent-config",
                    str(cfg2),
                    "--server",
                    self.hub_url,
                    "--name",
                    "CLI设备",
                ]
            )
        self.assertEqual(rc, 1)
        self.assertIn("name_conflict", buf2.getvalue())
        self.assertNotIn("remote_url", json.loads(cfg2.read_text(encoding="utf-8")))

        # 不带参数显示摘要（不泄露 token）
        buf3 = io.StringIO()
        with contextlib.redirect_stdout(buf3):
            rc = cli_mod.main(["remote-config", "--agent-config", str(cfg_path)])
        self.assertEqual(rc, 0)
        summary = json.loads(buf3.getvalue())
        self.assertEqual(summary["device_id"], "cliA")
        self.assertNotIn("cli-token-secret", buf3.getvalue())

        # 清除远端配置
        buf4 = io.StringIO()
        with contextlib.redirect_stdout(buf4):
            rc = cli_mod.main(["remote-config", "--agent-config", str(cfg_path), "--clear"])
        self.assertEqual(rc, 0)
        saved = json.loads(cfg_path.read_text(encoding="utf-8"))
        self.assertNotIn("remote_url", saved)
        self.assertEqual(saved["hub_url"], "http://127.0.0.1:17900")

    def test_07_remote_setup_page_flow(self) -> None:
        import urllib.request

        cfg_path = self.tmp / "agent_setup.json"
        raw = {
            "device_id": "rs",
            "token": "setup-token",
            "bind": "127.0.0.1",
            "port": 0,
            "hub_url": "http://127.0.0.1:17900",
            "pet": {"enabled": False},
        }
        cfg_path.write_text(json.dumps(raw, ensure_ascii=False), encoding="utf-8")
        parsed = AgentConfig.from_dict(raw)
        parsed.config_path = str(cfg_path)
        parsed.simulate = True
        agent = Agent(parsed)
        # 占用一个设备名称用于冲突测试
        self.hub.registry.register("occupied", "已被占用名")
        try:
            # 旧二维码的取消请求不能误杀刚生成的新会话（仅按 expected_code 精确取消）
            old_s = agent.remote_setup.begin()
            new_s = agent.remote_setup.begin()
            stale = agent.remote_setup.cancel(expected_code=old_s["code"])
            self.assertFalse(stale["cancelled"])
            still = agent.remote_setup.status()
            self.assertTrue(still["active"])
            self.assertEqual(still["code"], new_s["code"])
            done = agent.remote_setup.cancel(expected_code=new_s["code"])
            self.assertTrue(done["cancelled"])
            self.assertFalse(agent.remote_setup.status()["active"])

            begin = agent.remote_setup.begin()
            self.assertTrue(begin["active"])
            self.assertIn("/remote-setup?code=", begin["url"])
            self.assertEqual(begin["qr_size"], 33)
            with urllib.request.urlopen(begin["url"], timeout=3) as resp:
                page = resp.read().decode("utf-8")
            self.assertIn("远端服务器地址", page)
            self.assertIn("设备 ID（服务器端唯一）", page)
            base = f"http://127.0.0.1:{begin['port']}"
            code = begin["code"]

            # 错误配置码被拒绝
            status, data = http_request("POST", base + "/api/test", {"code": "000000", "server": self.hub_url, "device_id": "rs", "device_name": "扫码设备"})
            self.assertEqual(status, 403)

            # 名称冲突预检返回 409
            status, data = http_request(
                "POST",
                base + "/api/test",
                {"code": code, "server": "127.0.0.1:" + str(self.hub_port), "device_id": "rs", "device_name": "已被占用名"},
            )
            self.assertEqual(status, 409)
            self.assertFalse(data["ok"])
            self.assertEqual(data["code"], "name_conflict")

            # 合法预检
            payload = {"code": code, "server": "127.0.0.1:" + str(self.hub_port), "device_id": "rs", "device_name": "扫码设备X"}
            status, data = http_request("POST", base + "/api/test", payload)
            self.assertEqual(status, 200, data)
            self.assertTrue(data["ok"])
            self.assertEqual(data["server"], self.hub_url)

            # 保存并注册
            status, data = http_request("POST", base + "/api/save", payload)
            self.assertEqual(status, 200, data)
            self.assertTrue(data["ok"])
            self.assertTrue(data["remote"]["registered"])
            self.assertEqual(self.hub.registry.get("rs")["name"], "扫码设备X")
            saved = json.loads(cfg_path.read_text(encoding="utf-8"))
            self.assertEqual(saved["remote_url"], self.hub_url)
            self.assertEqual(saved["device_name"], "扫码设备X")
            self.assertEqual(saved["token"], "setup-token")
            # 一次会话保存后失效
            status, data = http_request("POST", base + "/api/test", payload)
            self.assertEqual(status, 410)
        finally:
            agent.shutdown()

    def test_06_agent_hot_update_via_loopback_endpoint(self) -> None:
        cfg_path = self.tmp / "agent_hot.json"
        raw = {
            "device_id": "hotA",
            "token": "hot-token",
            "bind": "127.0.0.1",
            "port": 0,
            "hub_url": "http://127.0.0.1:17900",
            "pet": {"enabled": False},
        }
        cfg_path.write_text(json.dumps(raw, ensure_ascii=False), encoding="utf-8")
        parsed = AgentConfig.from_dict(raw)
        parsed.config_path = str(cfg_path)
        parsed.simulate = True
        agent = Agent(parsed)
        try:
            port = agent.start_background()
            status, data = http_request(
                "POST",
                f"http://127.0.0.1:{port}/remote/config",
                {"server": self.hub_url, "device_id": "hotA", "device_name": "热更新端点"},
            )
            self.assertEqual(status, 200)
            self.assertTrue(data["ok"])
            self.assertTrue(data["result"]["registered"])
            self.assertEqual(self.hub.registry.get("hotA")["name"], "热更新端点")
            status, data = http_request("POST", f"http://127.0.0.1:{port}/remote/config", {"clear": True})
            self.assertEqual(status, 200)
            self.assertFalse(data["result"]["configured"])
        finally:
            agent.shutdown()


if __name__ == "__main__":
    unittest.main(verbosity=2)