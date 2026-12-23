"""AI 扫码配对页与板端 AI 设置后台的单测（不联网）。"""
from __future__ import annotations

import hashlib
import json
import os
import stat
import tempfile
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from dbridge import ai_setup
from dbridge.agent import AgentConfig
from dbridge.ai_setup import AiSetupManager, MAX_CODE_FAILS, PROVIDERS
from dbridge.qr_py import make_qr

SECRET_KEY = "sk-test-SECRET-key-1234567890abcdef"


class _FakeEngine:
    def __init__(self, ai_cfg: dict):
        self.ai_cfg = dict(ai_cfg)
        self.model = str(ai_cfg.get("model") or "")
        self.ai_enabled = True
        self._cached_key_value = ""
        self.events: list[tuple[str, dict]] = []

    def emit(self, etype: str, **data) -> None:
        self.events.append((etype, dict(data)))


def _request(method: str, url: str, body: dict | bytes | None = None, headers: dict | None = None) -> tuple[int, str]:
    if isinstance(body, dict):
        raw = json.dumps(body).encode("utf-8")
        headers = dict(headers or {})
        headers.setdefault("Content-Type", "application/json")
    else:
        raw = body
    req = urllib.request.Request(url, data=raw, method=method, headers=headers or {})
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(req, timeout=3) as resp:
            return int(resp.status), resp.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        return int(exc.code), exc.read().decode("utf-8", "replace")


class QrCodeTests(unittest.TestCase):
    def test_known_vector_matches_reference_library(self):
        # 该摘要由独立 qrcode 库逐掩码比对一致后固化
        url = "http://10.145.24.1:45678/ai-setup?code=123456"
        qr = make_qr(url)
        self.assertEqual(qr["version"], 4)
        self.assertEqual(qr["size"], 33)
        self.assertEqual(qr["mask"], 6)
        digest = hashlib.sha256("|".join(qr["rows"]).encode("utf-8")).hexdigest()
        self.assertEqual(digest, "a50e4bf310eb1eb13771376fcdbfac3460dc07e46d83de7d41326be283f014ca")

    def test_finder_pattern_and_capacity(self):
        qr = make_qr("x" * 213)
        rows = qr["rows"]
        self.assertEqual(len(rows), 57)
        self.assertEqual(qr["version"], 10)
        for r in range(7):
            for c in range(7):
                edge = r in (0, 6) or c in (0, 6)
                core = 2 <= r <= 4 and 2 <= c <= 4
                self.assertEqual(rows[r][c], "1" if edge or core else "0")
        with self.assertRaises(ValueError):
            make_qr("x" * 214)


class AiSetupManagerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.key_path = self.root / "ai.key"
        self.cfg_path = self.root / "agent.json"
        self.raw_cfg = {
            "device_id": "a",
            "token": "board-token-keep-me",
            "mode": "direct",
            "ai": {
                "enabled": True,
                "endpoint": "https://api.modelbest.cn/v1",
                "model": "MiniCPM5-1B",
                "api_key_file": str(self.key_path),
            },
            "pet": {"enabled": True},
        }
        self.cfg_path.write_text(json.dumps(self.raw_cfg), encoding="utf-8")
        cfg = AgentConfig(
            device_id="a",
            token="board-token-keep-me",
            ai=dict(self.raw_cfg["ai"]),
            pet={"enabled": False},
            config_path=str(self.cfg_path),
        )
        self.engine = _FakeEngine(cfg.ai)
        self.agent = SimpleNamespace(config=cfg, _pet_engine=self.engine)
        self.manager = AiSetupManager(self.agent, ttl_s=120, host="127.0.0.1")

    def tearDown(self):
        try:
            self.manager.close()
        except Exception:
            pass
        time.sleep(0.05)
        try:
            self.tmp.cleanup()
        except Exception:
            pass

    def _begin(self) -> dict:
        res = self.manager.begin()
        self.assertTrue(res["active"])
        self.assertRegex(res["code"], r"^\d{6}$")
        self.assertTrue(res["url"].startswith(f"http://127.0.0.1:{res['port']}/ai-setup?code="))
        self.assertEqual(len(res["qr_rows"]), res["qr_size"])
        return res

    def test_begin_serves_page_and_state(self):
        res = self._begin()
        base = f"http://127.0.0.1:{res['port']}"
        status, page = _request("GET", res["url"])
        self.assertEqual(status, 200)
        self.assertIn("连接你的 AI 助手", page)
        self.assertIn("板 a", page)
        self.assertIn("测试并保存", page)
        self.assertNotIn(res["code"], ai_setup._PAGE_HTML)
        status, text = _request("GET", f"{base}/api/state?code={res['code']}")
        self.assertEqual(status, 200)
        data = json.loads(text)
        self.assertTrue(data["ok"])
        self.assertEqual(data["board"], "a")
        self.assertFalse(data["ai"]["configured"])
        self.assertEqual([p["id"] for p in data["providers"]], [p["id"] for p in PROVIDERS])
        self.assertGreater(data["session"]["expires_in"], 0)
        # 页面错误码
        status, page = _request("GET", f"{base}/ai-setup?code=000000" if res["code"] != "000000" else f"{base}/ai-setup?code=111111")
        self.assertEqual(status, 403)
        self.assertIn("配对码", page)

    def test_http_test_and_save_flow(self):
        res = self._begin()
        base = f"http://127.0.0.1:{res['port']}"
        form = {
            "code": res["code"],
            "provider": "openai",
            "endpoint": "https://api.openai.com/v1/",
            "model": "gpt-4o-mini",
            "api_key": SECRET_KEY,
        }
        with mock.patch.object(ai_setup, "_probe_connection", return_value={"ok": True, "reply": "OK", "latency_ms": 42}) as probe:
            status, text = _request("POST", f"{base}/api/test", form)
            self.assertEqual(status, 200)
            data = json.loads(text)
            self.assertTrue(data["ok"])
            self.assertEqual(data["model"], "gpt-4o-mini")
            self.assertEqual(data["latency_ms"], 42)
            self.assertNotIn(SECRET_KEY, text)
            probe.assert_called_once_with("https://api.openai.com/v1", "gpt-4o-mini", SECRET_KEY)

            status, text = _request("POST", f"{base}/api/save", form)
            self.assertEqual(status, 200)
            data = json.loads(text)
            self.assertTrue(data["ok"])
            self.assertEqual(data["ai"]["model"], "gpt-4o-mini")
            self.assertEqual(data["ai"]["endpoint"], "https://api.openai.com/v1")
            self.assertTrue(data["ai"]["configured"])
            self.assertNotIn(SECRET_KEY, text)

        # 落盘校验：Key 0600 + 无换行；agent.json 保留原字段，仅更新 ai 白名单
        self.assertEqual(self.key_path.read_text(encoding="ascii"), SECRET_KEY)
        if os.name != "nt":
            self.assertEqual(stat.S_IMODE(self.key_path.stat().st_mode), 0o600)
        saved = json.loads(self.cfg_path.read_text(encoding="utf-8"))
        self.assertEqual(saved["token"], "board-token-keep-me")
        self.assertEqual(saved["mode"], "direct")
        self.assertEqual(saved["ai"]["endpoint"], "https://api.openai.com/v1")
        self.assertEqual(saved["ai"]["model"], "gpt-4o-mini")
        self.assertTrue(saved["ai"]["enabled"])
        self.assertEqual(saved["ai"]["api_key_file"], str(self.key_path))

        # 内存热更新：config.ai 原地更新（tools 闭包共享同一 dict） + PetEngine 副本
        self.assertEqual(self.agent.config.ai["endpoint"], "https://api.openai.com/v1")
        self.assertEqual(self.agent.config.ai["model"], "gpt-4o-mini")
        self.assertEqual(self.engine.ai_cfg["model"], "gpt-4o-mini")
        self.assertEqual(self.engine.model, "gpt-4o-mini")
        self.assertEqual(self.engine.ai_cfg["endpoint"], "https://api.openai.com/v1")
        self.assertEqual(self.engine._cached_key_value, SECRET_KEY)
        self.assertEqual(self.engine.events[-1][0], "ai_config_changed")
        self.assertTrue(self.engine.events[-1][1]["configured"])

        # 一次性：会话结束，状态接口拒绝；临时服务稍后自动关闭
        status, obj = self.manager.api_state(res["code"])
        self.assertEqual(status, 410)
        self.assertFalse(self.manager.status()["active"])
        snapshot = self.manager.state_snapshot()
        self.assertTrue(snapshot["configured"])
        self.assertNotIn(SECRET_KEY, json.dumps(snapshot))
        deadline = time.time() + 2.5
        closed = False
        while time.time() < deadline:
            try:
                _request("GET", f"{base}/api/state?code={res['code']}")
            except (urllib.error.URLError, ConnectionError, OSError):
                closed = True
                break
            time.sleep(0.15)
        self.assertTrue(closed, "配对成功后临时 HTTP 服务应自动关闭")

    def test_test_failure_keeps_session_and_old_config(self):
        res = self._begin()
        base = f"http://127.0.0.1:{res['port']}"
        form = {
            "code": res["code"],
            "provider": "custom",
            "endpoint": "https://example.invalid/v1",
            "model": "demo-model",
            "api_key": SECRET_KEY,
        }
        with mock.patch.object(ai_setup, "_probe_connection", return_value={"ok": False, "error": "API Key 无效或没有该模型的权限（HTTP 401/403）"}):
            status, text = _request("POST", f"{base}/api/test", form)
            self.assertEqual(status, 400)
            self.assertIn("API Key 无效", text)
            self.assertNotIn(SECRET_KEY, text)
            status, text = _request("POST", f"{base}/api/save", form)
            self.assertEqual(status, 400)
            self.assertIn("API Key 无效", text)
            self.assertNotIn(SECRET_KEY, text)
        self.assertFalse(self.key_path.exists())
        saved = json.loads(self.cfg_path.read_text(encoding="utf-8"))
        self.assertEqual(saved["ai"]["model"], "MiniCPM5-1B")
        self.assertTrue(self.manager.status()["active"])
        # 修正后仍可继续保存
        with mock.patch.object(ai_setup, "_probe_connection", return_value={"ok": True, "reply": "OK", "latency_ms": 5}):
            form["endpoint"] = "https://example.com/v1"
            status, text = _request("POST", f"{base}/api/save", form)
            self.assertEqual(status, 200, text)
        self.assertEqual(self.key_path.read_text(encoding="ascii"), SECRET_KEY)

    def test_payload_validation_and_probe_mapping(self):
        res = self._begin()
        base = f"http://127.0.0.1:{res['port']}"
        bad_forms = [
            {"endpoint": "ftp://x/v1", "model": "m", "api_key": SECRET_KEY},
            {"endpoint": "https://x/v1?q=1", "model": "m", "api_key": SECRET_KEY},
            {"endpoint": "https://x/v1", "model": "bad model", "api_key": SECRET_KEY},
            {"endpoint": "https://x/v1", "model": "m", "api_key": "has space"},
            {"endpoint": "https://x/v1", "model": "m", "api_key": ""},
        ]
        with mock.patch.object(ai_setup, "_probe_connection") as probe:
            for bad in bad_forms:
                payload = dict(bad, code=res["code"])
                status, text = _request("POST", f"{base}/api/test", payload)
                self.assertEqual(status, 400, (bad, text))
                self.assertNotIn(SECRET_KEY, text)
            probe.assert_not_called()
        # 真实错误映射（mock chat_completions 的异常）
        from dbridge.common import BridgeError
        with mock.patch.object(ai_setup, "chat_completions", side_effect=BridgeError("ai_auth", "HTTP 401 " + SECRET_KEY)):
            out = ai_setup._probe_connection("https://api.example.com/v1", "demo", SECRET_KEY)
        self.assertFalse(out["ok"])
        self.assertIn("API Key 无效", out["error"])
        self.assertNotIn(SECRET_KEY, out["error"])

    def test_wrong_code_attempt_limit(self):
        res = self._begin()
        wrong = "000000" if res["code"] != "000000" else "111111"
        last_status = 0
        for _ in range(MAX_CODE_FAILS):
            last_status, _ = self.manager.api_state(wrong)
        self.assertIn(last_status, (403, 410))
        self.assertFalse(self.manager.status()["active"])

    def test_expiry_cancel_and_regenerate(self):
        res = self._begin()
        port = res["port"]
        self.manager._session["expires"] = time.time() - 1
        self.assertFalse(self.manager.status()["active"])
        self.assertFalse(self.manager.cancel()["cancelled"])
        res2 = self._begin()
        self.assertNotEqual(res2["code"], res["code"])
        self.assertNotEqual(res2["port"], port)  # 旧服务已关闭，新会话重新起临时端口
        out = self.manager.cancel()
        self.assertTrue(out["cancelled"])
        self.assertFalse(out["active"])

    def test_bad_config_rolls_back_key(self):
        self.key_path.write_text("old-key-value", encoding="ascii")
        if os.name != "nt":
            os.chmod(self.key_path, 0o600)
        self.cfg_path.write_text("{not json", encoding="utf-8")
        res = self._begin()
        base = f"http://127.0.0.1:{res['port']}"
        form = {"code": res["code"], "endpoint": "https://api.example.com/v1", "model": "m1", "api_key": SECRET_KEY}
        with mock.patch.object(ai_setup, "_probe_connection", return_value={"ok": True, "reply": "OK", "latency_ms": 3}):
            status, text = _request("POST", f"{base}/api/save", form)
        self.assertEqual(status, 500)
        self.assertIn("agent.json", text)
        self.assertNotIn(SECRET_KEY, text)
        self.assertEqual(self.key_path.read_text(encoding="ascii"), "old-key-value")
        self.assertEqual(self.agent.config.ai["model"], "MiniCPM5-1B")
        self.assertTrue(self.manager.status()["active"])

    def test_clear_key_and_second_clear(self):
        self.key_path.write_text(SECRET_KEY, encoding="ascii")
        if os.name != "nt":
            os.chmod(self.key_path, 0o600)
        self.engine._cached_key_value = SECRET_KEY
        self.assertTrue(self.manager.state_snapshot()["configured"])
        out = self.manager.clear_key()
        self.assertTrue(out["cleared"])
        self.assertFalse(out["ai"]["configured"])
        self.assertFalse(self.key_path.exists())
        self.assertEqual(self.engine._cached_key_value, "")
        self.assertEqual(self.engine.events[-1][0], "ai_config_changed")
        self.assertFalse(self.engine.events[-1][1]["configured"])
        again = self.manager.clear_key()
        self.assertTrue(again["ok"])
        self.assertFalse(again["cleared"])

    def test_http_guards(self):
        res = self._begin()
        base = f"http://127.0.0.1:{res['port']}"
        # 跨站 Origin 拒绝
        status, _ = _request("POST", f"{base}/api/test", b"{}", headers={"Content-Type": "application/json", "Origin": "http://evil.example"})
        self.assertEqual(status, 403)
        # 非 JSON Content-Type 拒绝
        status, _ = _request("POST", f"{base}/api/test", b"{}", headers={"Content-Type": "text/plain"})
        self.assertEqual(status, 415)
        # 非法 JSON
        status, _ = _request("POST", f"{base}/api/test", b"{oops", headers={"Content-Type": "application/json"})
        self.assertEqual(status, 400)
        # favicon 204
        req = urllib.request.Request(f"{base}/favicon.ico", method="GET")
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open(req, timeout=3) as resp:
            self.assertEqual(resp.status, 204)
        # 不存在路由
        status, _ = _request("GET", f"{base}/nope")
        self.assertEqual(status, 404)


if __name__ == "__main__":
    unittest.main()