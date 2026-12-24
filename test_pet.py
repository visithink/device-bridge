"""松果灵宠（PineaPet）后台内核与 device_bridge 集成测试（全部本地模拟，不触板、不访问云端）。

运行：python -B device_bridge/test_pet.py -v
"""
from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

from dbridge import pet_agent, pet_board, pet_policy, pet_state  # noqa: E402
from dbridge.agent import Agent, AgentConfig  # noqa: E402
from dbridge.common import BridgeError, validate_args  # noqa: E402
from dbridge.pet_agent import PetEngine  # noqa: E402
from dbridge.pet_bridge import build_pet_bridge_tools  # noqa: E402
from dbridge.pet_llm import extract_tool_calls, schema_map_for_origin, schemas_for_origin  # noqa: E402
from dbridge.tools import CallContext  # noqa: E402


class FakeAgent:
    """轻量假 Agent：让 PetEngine 单元测试不用启动 HTTP 端口，也不碰网络。"""

    def __init__(self, tmp: Path, device_id: str = "a", peers=None):
        self.config = SimpleNamespace(device_id=device_id, token="pet-unit-test-token-abcdef123456")
        self._peers = list(peers or ["b"])
        self.called = []
        self._peer_handler = None

    def ui_status(self):
        return {
            "ok": True,
            "device_id": self.config.device_id,
            "mode": "direct",
            "link_online": True,
            "peers": list(self._peers),
            "simulated": True,
        }

    def call_peer(self, peer, tool, args, timeout_ms=5000, chain=None):
        self.called.append((peer, tool, args, timeout_ms, chain))
        if self._peer_handler:
            return {"ok": True, "result": self._peer_handler(peer, tool, args)}
        return {"ok": True, "result": {"ok": True, "reply": "对端收到啦", "pet": {"name": "栗栗"}}}


class PetEngineCase(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="pineapet-unit-"))
        os.environ["DBRIDGE_SIMULATE"] = "1"
        self.fake_agent = FakeAgent(self.tmp, "a", ["b"])
        self.pcfg = {
            "state_file": str(self.tmp / "state_a.json"),
            "name": "果仔",
            "permission_mode": "full",
            "confirm_destructive": True,
            "remote_shell": "readonly",
            "remote_fs_write": False,
            "ai_enabled": False,
        }
        self.eng = PetEngine(self.fake_agent, self.pcfg, {"endpoint": "https://api.invalid/v1"})

    def tearDown(self):
        self.eng.close()
        shutil.rmtree(self.tmp, ignore_errors=True)


# ---------------------------------------------------------------------------
# 成长与持久化
# ---------------------------------------------------------------------------
class GrowthStateTests(PetEngineCase):
    def test_01_stages_and_levels(self):
        st = self.eng.state
        self.assertEqual(st.data["level"], 1)
        self.assertEqual(st.data["stage_name"] if "stage_name" in st.data else pet_state.stage_for_level(1)["name"], "松果崽")
        self.assertEqual(pet_state.stage_for_level(1)["form"], 1)
        self.assertEqual(pet_state.stage_for_level(5)["name"], "松果精灵")
        self.assertEqual(pet_state.stage_for_level(10)["form"], 3)
        self.assertEqual(pet_state.stage_for_level(20)["name"], "万象松灵")
        self.assertEqual(pet_state.stage_for_level(99)["form"], 4)

    def test_02_feed_play_pat_train_grow_and_levelup(self):
        st = self.eng.state
        lv0 = st.data["level"]
        for _ in range(8):
            st.care("feed", food="cake")
            st.care("play")
            st.care("pat")
            st.care("train")
            st.data["care_xp_win"]["ts"] = time.time() - 3601  # 模拟跨小时窗口以测试升级链路本身
        self.assertGreater(st.data["level"], lv0)
        self.assertGreater(st.data["xp"], 0 if st.data["level"] == lv0 else 0)
        snap = st.ui_snapshot("a")
        self.assertIn("form", snap)
        self.assertGreaterEqual(snap["mood"], 8)
        # 升级里程碑经 PetEngine.emit 后 type 必须是 growth，内部类型保存在 kind
        st._add_xp_locked(400, "test")
        self.eng._drain_milestones()
        ev = self.eng.events_after(0)["events"]
        growth = [e for e in ev if e["type"] == "growth"]
        self.assertTrue(growth, "应产生 type=growth 的事件")
        self.assertTrue(all(e["type"] == "growth" for e in growth))
        self.assertTrue(any("kind" in e and e["kind"] in ("level_up", "xp") for e in growth))

    def test_03_stats_floor_never_dies_and_12h_cap(self):
        st = self.eng.state
        t0 = time.time()
        st.data["satiety"] = 20
        st.data["mood"] = 15
        st.data["last_ts"] = t0 - 30 * 86400  # 30 天没开机也不应扣成负数或暴毙
        st.tick(now=t0)
        self.assertEqual(st.data["satiety"], 8)
        self.assertEqual(st.data["mood"], 8)
        self.assertGreaterEqual(st.data["energy"], 8)
        self.assertGreaterEqual(st.data["affection"], 8)

    def test_04_sleep_recovers_and_auto_wake(self):
        st = self.eng.state
        st.care("sleep")
        self.assertTrue(st.data["resting"])
        st.data["energy"] = 94
        st.tick(now=st.data["last_ts"] + 3600 * 4)  # 4 小时恢复 72 -> 满 98 自动醒
        self.assertFalse(st.data["resting"])
        self.assertEqual(st.data["energy"], 100)

    def test_05_care_hourly_xp_cap(self):
        st = self.eng.state
        xp0 = st.data["total_xp"]
        for _ in range(30):
            st.care("train")
        # 每小时照顾经验上限 80（心情倍率之后仍受照顾窗口约束；允许少量溢出单步，但不能无限刷）
        self.assertLess(st.data["total_xp"] - xp0, 160, f"照顾刷经验未限幅: {st.data['total_xp'] - xp0}")

    def test_06_persistence_and_memory(self):
        st = self.eng.state
        st.set_name("松宝")
        st.remember("主人喜欢蓝莓味", tag="喜好")
        st.care("train")
        st2 = pet_state.PetState(st.path, name="默认名")
        self.assertEqual(st2.data["name"], "松宝")
        self.assertTrue(any("蓝莓" in m["text"] for m in st2.data["memory"]))
        self.assertEqual(st2.data["skills"]["shell"]["lv"] if "shell" in st2.data["skills"] else 1, st.data["skills"]["shell"]["lv"])

    def test_07_status_tick_does_not_write_flash_each_poll(self):
        p = self.eng.state.path
        self.eng.status()
        mtime1 = p.stat().st_mtime_ns if p.exists() else 0
        for _ in range(10):
            self.eng.status()
        mtime2 = p.stat().st_mtime_ns if p.exists() else 0
        self.assertEqual(mtime1, mtime2, "高频 /pet/status 轮询不应重复写盘")


# ---------------------------------------------------------------------------
# 社交协议与安全边界
# ---------------------------------------------------------------------------
class SocialAndPolicyTests(PetEngineCase):
    def ctx(self, caller="b"):
        return CallContext(
            device_id="b", trace_id="trace-1", request_id="req-1", caller=caller,
            chain=[], budget_ms=10000, hub_url="", token="",
            agent=SimpleNamespace(pet_engine=self.eng),
        )

    def test_10_social_gift_visit_and_card_privacy(self):
        tools = build_pet_bridge_tools({"enabled": True})
        social = tools["pet.social"]
        card_tool = tools["pet.card"]
        nuts0 = self.eng.state.data["nuts"]
        res = social.handler(
            {"kind": "gift", "nuts": 8, "text": "给你松果", "event_id": "evt-g1", "sender_card": {"name": "栗栗", "level": 3, "stage_name": "松果崽"}},
            self.ctx("b"),
        )
        self.assertTrue(res.get("ok"))
        self.assertEqual(self.eng.state.data["nuts"], nuts0 + 8)
        self.assertEqual(self.eng.state.data["unread"] if "unread" in self.eng.state.data else self.eng.state.ui_snapshot("a")["unread"], 1)
        # 幂等：相同 event_id 再发一次不重复加松果币
        res2 = social.handler(
            {"kind": "gift", "nuts": 8, "text": "给你松果", "event_id": "evt-g1", "sender_card": {"name": "栗栗"}},
            self.ctx("b"),
        )
        self.assertTrue(res2.get("duplicate") or res2.get("dedup") or self.eng.state.data["nuts"] == nuts0 + 8)
        self.assertEqual(self.eng.state.data["nuts"], nuts0 + 8)

        card = card_tool.handler({}, self.ctx("b"))
        card_str = json.dumps(card, ensure_ascii=False)
        for secret_key in ("memory", "history", "token", "api_key", "seen_events"):
            self.assertNotIn(secret_key, card_str)

    def test_11_social_rejects_forged_identity_and_spoof_fields(self):
        social = build_pet_bridge_tools()["pet.social"]
        # 本机无签名 caller / hub 调用社交接口直接拒绝（防本机未授权伪造对端）
        for caller in ("local", "hub", ""):
            with self.assertRaises(BridgeError):
                social.handler({"kind": "visit"}, self.ctx(caller))
        # from 字段注入被 schema additionalProperties=False 拒绝
        with self.assertRaises(BridgeError):
            validate_args(social.parameters, {"kind": "visit", "from": "admin"})

    def test_12_social_rate_limit_and_daily_gift_cap(self):
        ok_cnt = 0
        for i in range(25):
            r = self.eng.state.apply_social(sender_board="b", sender_card={"name": "栗栗"}, kind="visit", text="hi", nuts=0, event_id=f"bulk-{i}")
            if r.get("ok"):
                ok_cnt += 1
        self.assertLessEqual(ok_cnt, 16, "社交突发请求应触发每分钟限流")
        # 每日收礼上限 150（成就奖励的松果币不计入收礼上限，单独剔除）
        self.eng.state._social_hits.clear()
        nuts0 = self.eng.state.data["nuts"]
        owned0 = set(self.eng.state.data["achievements"])
        for i in range(12):
            r = self.eng.state.apply_social(sender_board="c", sender_card={"name": "墩墩"}, kind="gift", text="礼", nuts=30, event_id=f"gift-cap-{i}")
            self.assertTrue(r.get("ok"))
        reward = sum(
            int(a.get("reward") or 0) for a in pet_state.ACHIEVEMENTS
            if a["id"] in set(self.eng.state.data["achievements"]) - owned0
        )
        self.assertLessEqual(self.eng.state.data["nuts"] - nuts0 - reward, 150)

    def test_13_shell_policy_owner_vs_remote(self):
        v, _, _ = pet_policy.classify_shell("ls -la /root", origin="owner", permission_mode="full")
        self.assertEqual(v, "ok")
        v, _, _ = pet_policy.classify_shell("reboot", origin="owner", permission_mode="full", confirm_destructive=True)
        self.assertEqual(v, "confirm")
        for bad in ("ubiformat /dev/mtd0 x", "rm -rf /root/.o5-harness"):
            v, _, _ = pet_policy.classify_shell(bad, origin="owner", permission_mode="full")
            self.assertEqual(v, "deny", f"硬禁规则必须拒绝: {bad}")

        # 远程即使 permission_mode='full' 也受 remote_shell='readonly' 约束
        v, _, _ = pet_policy.classify_shell("ls /tmp", origin="peer:b", permission_mode="full", remote_shell="readonly")
        self.assertEqual(v, "ok")
        for bad_remote in (
            "ls; rm -rf /tmp/x",
            "cat /etc/passwd | head",
            "echo $(id)",
            "cat /root/devicebridge/agent.json > /tmp/leak",
            "python3 -c 'import os'",
            "reboot",
            "cat /etc/passwd && ls",
        ):
            v, _, _ = pet_policy.classify_shell(bad_remote, origin="peer:b", permission_mode="full", remote_shell="readonly")
            self.assertEqual(v, "deny", f"远程只读策略必须拦截: {bad_remote} -> {v}")

    def test_14_secret_files_and_token_redaction(self):
        self.assertEqual(pet_policy.classify_read_path("/root/devicebridge/ai.key")[0], "secret_block")
        self.assertEqual(pet_policy.classify_read_path("/etc/shadow")[0], "secret_block")
        self.assertEqual(pet_policy.classify_read_path("/root/devicebridge/agent.json")[0], "redact_json")
        secret = self.fake_agent.config.token
        clean = pet_policy.redact_text(f"config token={secret} sk-abcdef1234567890ABCDEF", [secret])
        self.assertNotIn(secret, clean)
        self.assertNotIn("sk-abcdef1234567890", clean)

        # fs_op 读 ai.key 不返回原文；读 agent.json 遮蔽 token
        secret_file = self.tmp / "my.key"
        secret_file.write_text("super-secret-value-999", encoding="utf-8")
        r1 = self.eng._execute_local_tool_safe("board_fs", {"op": "read", "path": str(secret_file)}, "owner")
        self.assertNotIn("super-secret-value-999", json.dumps(r1, ensure_ascii=False))
        cfg_file = self.tmp / "agent.json"
        cfg_file.write_text(json.dumps({"token": "tok_live_1234567890abcdef", "port": 17800}), encoding="utf-8")
        r2 = self.eng._execute_local_tool_safe("board_fs", {"op": "read", "path": str(cfg_file)}, "owner")
        self.assertNotIn("tok_live_1234567890abcdef", json.dumps(r2, ensure_ascii=False))

    def test_15_remote_memory_and_tools_isolated(self):
        self.eng.state.remember("主人的银行卡密码提示是蓝莓", tag="私密")
        remote_names = schema_map_for_origin("peer:b").keys()
        for tool in ("pet_memory", "board_vision", "board_tts", "pet_delegate_peer"):
            self.assertNotIn(tool, remote_names)
        prompt_remote = pet_agent.build_system_prompt(self.eng, "peer:b")
        self.assertNotIn("银行卡密码提示", prompt_remote)
        prompt_owner = pet_agent.build_system_prompt(self.eng, "owner")
        self.assertIn("蓝莓", prompt_owner)

        res = self.eng._execute_local_tool_safe("pet_memory", {"action": "list"}, "peer:b")
        self.assertFalse(res.get("ok"))
        self.assertNotIn("蓝莓", json.dumps(res, ensure_ascii=False))
        # 远程写文件与杀进程被拒绝
        res_w = self.eng._execute_local_tool_safe("board_fs", {"op": "write", "path": str(self.tmp / "hack.txt"), "content": "x"}, "peer:b")
        self.assertFalse(res_w.get("ok"))
        self.assertFalse((self.tmp / "hack.txt").exists())
        res_k = self.eng._execute_local_tool_safe("board_process", {"op": "kill", "pid": 1234}, "peer:b")
        self.assertFalse(res_k.get("ok"))

    def test_16_fs_delete_nonempty_clear_error(self):
        d = self.tmp / "nonempty"
        d.mkdir()
        (d / "f.txt").write_text("1", encoding="utf-8")
        # 非临时目录删除首先进入屏幕确认（防误删）；经 approved=True 后才到文件系统层
        res_pend = self.eng._execute_local_tool_safe("board_fs", {"op": "delete", "path": str(d), "recursive": True}, "owner")
        self.assertEqual(res_pend.get("status"), "needs_confirmation")
        # 批准递归删除后应执行成功并删除目录
        ok_app = self.eng.approve(res_pend["confirm_id"])
        self.assertTrue(ok_app.get("ok"))
        self.assertFalse(d.exists(), f"确认后递归删除未生效: {ok_app}")

        # 非递归删非空目录：文件系统层必须给出友好中文错误且不崩、不删
        d2 = self.tmp / "nonempty2"
        d2.mkdir()
        (d2 / "f.txt").write_text("1", encoding="utf-8")
        with self.assertRaises(BridgeError) as cm:
            pet_board.fs_op("delete", str(d2), recursive=False, approved=True)
        self.assertIn("空目录", str(cm.exception))
        self.assertTrue(d2.exists())

    def test_17_reserved_gpio_pin_requires_confirmation(self):
        res = self.eng._execute_local_tool_safe("board_gpio", {"op": "write", "pin": "A21", "value": 1}, "owner")
        self.assertEqual(res.get("status"), "needs_confirmation")
        self.assertFalse(res.get("executed", False))


# ---------------------------------------------------------------------------
# HITL 与 LLM Function Calling 循环
# ---------------------------------------------------------------------------
class BrainAndHitlTests(PetEngineCase):
    def setUp(self):
        super().setUp()
        # 打开大脑开关；具体是否拿到 Key 由各用例显式 mock read_api_key 决定，永不触网
        self.eng.ai_enabled = True

    def test_20_hitl_confirm_approve_reject_cycle(self):
        r1 = self.eng._execute_local_tool_safe("board_shell", {"command": "reboot"}, "owner")
        self.assertEqual(r1.get("status"), "needs_confirmation")
        cid = r1["confirm_id"]
        pend = self.eng.pending_for_ui()
        self.assertTrue(any(p["confirm_id"] == cid for p in pend))
        # 弹窗给前端的信息不包含工具参数原文或 internal 凭据
        self.assertNotIn("args", pend[0])
        self.assertNotIn("internal", pend[0])

        # 模型工具列表里永远没有 approve 工具
        self.assertNotIn("approve", schema_map_for_origin("owner"))
        self.assertNotIn("approve", schema_map_for_origin("peer:b"))

        # 拒绝不执行
        rr = self.eng.reject(cid)
        self.assertTrue(rr["ok"])
        self.assertEqual(len(self.eng.pending_for_ui()), 0)
        with self.assertRaises(BridgeError):
            self.eng.approve(cid)  # 不能重复确认同一个 confirm_id

        # 结束进程类确认：目标 PID 不存在时 approve 也不抛异常，而是友好报告未办成
        r2 = self.eng._execute_local_tool_safe("board_process", {"op": "kill", "pid": 999999, "signal": "SIGTERM"}, "owner")
        cid2 = r2["confirm_id"]
        ok_app = self.eng.approve(cid2)
        self.assertTrue(ok_app.get("ok"))
        self.assertEqual(len(self.eng.pending_for_ui()), 0)

        # 保留 GPIO 引脚确认后真实执行（模拟模式）
        rg = self.eng._execute_local_tool_safe("board_gpio", {"op": "write", "pin": "A21", "value": 1}, "owner")
        self.assertEqual(rg.get("status"), "needs_confirmation")
        ag = self.eng.approve(rg["confirm_id"])
        self.assertTrue(ag.get("result", {}).get("ok", True) or ag.get("ok"))

    def test_21_owner_root_command_without_confirm_and_remote_reflex_isolation(self):
        # 主人本机普通命令直接执行（full 权限）
        r = self.eng._execute_local_tool_safe("board_shell", {"command": "echo owner_root_ok"}, "owner")
        self.assertTrue(r.get("ok"), r)
        self.assertIn("owner_root_ok", r.get("stdout", ""))

        # 回归测试：远程委派在无 Key 走 _reflex_owner 兜底时绝不继承 owner 权限！
        with mock.patch.object(pet_agent, "read_api_key", return_value=""):
            out = self.eng.handle_delegate({"task": "执行 echo peer_reflex_ok"}, SimpleNamespace(caller="b", remaining_ms=lambda: 20000, chain=[]))
            self.assertIn("peer_reflex_ok", out.get("reply", ""))
            self.assertTrue(out.get("ok"))

            # 远程委派执行非只读命令（写文件到 /tmp）：只读 shell 策略拒绝
            target = Path(tempfile.gettempdir()) / "pet_should_never_exist_xyz.txt"
            if target.exists():
                target.unlink()
            out2 = self.eng.handle_delegate({"task": f"执行 touch {target.as_posix()}"}, SimpleNamespace(caller="b", remaining_ms=lambda: 20000, chain=[]))
            self.assertNotIn("owner_root_ok", out2.get("reply", ""))
            self.assertFalse(target.exists(), "对端远程委派绝不能借用 owner 身份执行写命令！")
            self.assertEqual(len(self.eng.pending_for_ui()), 0, "对端非只读请求应直接被策略拒绝，而不是排进主人确认队列")

    def test_22_llm_native_tool_calls_loop(self):
        seq = [
            {
                "choices": [{
                    "message": {
                        "content": "我先帮你跑一下命令看看～",
                        "tool_calls": [{"id": "call_1", "type": "function", "function": {"name": "board_shell", "arguments": json.dumps({"command": "echo fc_loop_ok"})}}],
                    }
                }]
            },
            {"choices": [{"message": {"content": "搞定啦！命令输出是 fc_loop_ok。"}}]},
        ]
        seen_kwargs = []

        def fake_req(ai_cfg, key, messages, tools, **kw):
            seen_kwargs.append((messages, tools, kw))
            return seq[len(seen_kwargs) - 1]

        with mock.patch.object(pet_agent, "read_api_key", return_value="sk-fake-test-key-000111"), \
             mock.patch.object(pet_agent, "request_completion", side_effect=fake_req):
            res = self.eng.chat_owner("帮我执行 echo fc_loop_ok")
        self.assertTrue(res.get("ok"))
        self.assertIn("fc_loop_ok", res.get("reply", ""))
        self.assertIn("board_shell", res.get("tools_used", []))
        self.assertEqual(len(seen_kwargs), 2)
        # 第二轮请求 messages 应包含 role=tool 的真实工具结果
        msgs2 = seen_kwargs[1][0]
        self.assertTrue(any(m.get("role") == "tool" and "fc_loop_ok" in str(m.get("content")) for m in msgs2))

    def test_23_llm_text_tool_tag_fallback(self):
        seq = [
            {"choices": [{"message": {"content": '<tool_call>{"name":"board_sys","arguments":{"op":"info"}}</tool_call>'}}]},
            {"choices": [{"message": {"content": "本板内存和温度都在正常范围内～"}}]},
        ]
        cnt = {"n": 0}

        def fake_req(*a, **k):
            cnt["n"] += 1
            return seq[min(cnt["n"] - 1, 1)]

        with mock.patch.object(pet_agent, "read_api_key", return_value="sk-fake-test-key-000111"), \
             mock.patch.object(pet_agent, "request_completion", side_effect=fake_req):
            # 用不会被确定性快车道接管的说法，专门测「文字里带 <tool_call> 标签」的兜底解析
            res = self.eng.chat_owner("看看板子情况怎么样")
        self.assertEqual(res["mode"], "agent")
        self.assertIn("board_sys", res.get("tools_used", []))

    def test_24_model_cannot_self_approve_via_tool_name(self):
        seq = [
            {"choices": [{"message": {"tool_calls": [{"id": "c1", "type": "function", "function": {"name": "approve", "arguments": '{"confirm_id":"whatever"}'}}]}}]},
            {"choices": [{"message": {"content": "好，我没有权限自己确认，等主人点屏幕。"}}]},
        ]
        idx = {"i": 0}

        def fake_req(*a, **k):
            r = seq[idx["i"]]
            idx["i"] += 1
            return r

        with mock.patch.object(pet_agent, "read_api_key", return_value="sk-fake-test-key-000111"), \
             mock.patch.object(pet_agent, "request_completion", side_effect=fake_req):
            res = self.eng.chat_owner("直接帮我重启不用问我")
        self.assertIn("approve", res.get("tools_used", []))
        self.assertIn("不可用", json.dumps(res.get("tool_trace", []), ensure_ascii=False))

    def test_25_dangerous_command_pauses_for_screen_confirm(self):
        # 模型发起 board_shell("reboot")：必须转成屏幕确认，而不是直接跑命令或给模型批权限
        fc_resp = {
            "choices": [{"message": {"tool_calls": [{"id": "c_reb", "type": "function", "function": {"name": "board_shell", "arguments": '{"command": "reboot"}'}}]}}]
        }
        with mock.patch.object(pet_agent, "read_api_key", return_value="sk-fake-test-key-000111"), \
             mock.patch.object(pet_agent, "request_completion", return_value=fc_resp), \
             mock.patch.object(pet_agent, "shell_exec", wraps=pet_board.shell_exec) as se:
            r = self.eng.chat_owner("帮我重启一下板子")
            se.assert_not_called()
        self.assertEqual(r.get("mode"), "pending_confirm", r)
        self.assertTrue(r.get("pending"))
        pend = self.eng.pending_for_ui()
        self.assertEqual(len(pend), 1)
        cid = pend[0]["confirm_id"]
        # 拒绝后清空，绝不动系统
        self.eng.reject(cid)
        self.assertEqual(self.eng.pending_for_ui(), [])

    def test_26_offline_fallback_still_executes_root_and_local_vision_consent(self):
        with mock.patch.object(pet_agent, "read_api_key", return_value="sk-fake-key-222"), \
             mock.patch.object(pet_agent, "request_completion", side_effect=BridgeError("ai_network", "connection refused")):
            r = self.eng.chat_owner("执行 echo fallback_shell_ok")
            self.assertEqual(r.get("mode"), "local_fallback")
            self.assertIn("fallback_shell_ok", r.get("reply", ""))

        # HTTP 400 是云端可达但请求被服务端拒绝：文案不能误报“没连上”
        with mock.patch.object(pet_agent, "read_api_key", return_value="sk-fake-key-222"), \
             mock.patch.object(pet_agent, "request_completion", side_effect=BridgeError(
                 "ai_error", "AI 服务返回 HTTP 400：这条内容暂时无法继续处理，换个话题试试吧。", details={"http_status": 400})):
            r400 = self.eng.chat_owner("你好你好你好")
            self.assertEqual(r400.get("mode"), "local_fallback")
            self.assertIn("云端 AI 已连接", r400.get("reply", ""))
            self.assertNotIn("没连上", r400.get("reply", ""))

        # 本地兜底回复不能喂回云端模型，避免它模仿“云端没连上”的旧话术
        captured = {}

        def fake_completion(cfg, key, messages, tools, **kwargs):
            captured["messages"] = list(messages)
            return {"choices": [{"message": {"role": "assistant", "content": "云端回复正常啦"}}]}

        with mock.patch.object(pet_agent, "read_api_key", return_value="sk-fake-key-222"), \
             mock.patch.object(pet_agent, "request_completion", side_effect=fake_completion):
            r_ok = self.eng.chat_owner("再打个招呼")
        self.assertEqual(r_ok.get("mode"), "agent")
        self.assertEqual(r_ok.get("reply"), "云端回复正常啦")
        prompt_text = json.dumps(captured.get("messages") or [], ensure_ascii=False)
        self.assertNotIn("没连上", prompt_text)
        self.assertNotIn("云端 AI 已连接，但这次请求被服务端暂时拒绝", prompt_text)
        self.assertNotIn("fallback_shell_ok", prompt_text)

        # 云端识图只准备确认卡片，不擅自上传；且 pending 绑定具体预览原图路径
        with mock.patch.object(pet_agent, "vision_describe") as vd:
            v = self.eng.handle_action({"op": "vision_start", "question": "桌上有什么"})
            self.assertTrue(v.get("ok"))
            p = self.eng.pending_for_ui()[0]
            self.assertEqual(p.get("risk"), "privacy")
            self.assertTrue(p.get("photo_path"), "云端确认应绑定具体本地预览照片路径")
            vd.assert_not_called()  # 未点确认前绝不调用云端视觉模型
            # 点取消：绝不调用云端
            self.eng.reject(p["confirm_id"])
            vd.assert_not_called()


# ---------------------------------------------------------------------------
# 真实 Agent（HTTP + HMAC 签名 /call）双板互调与 localhost 接口
# ---------------------------------------------------------------------------
def http_json(method: str, url: str, payload=None, timeout=10.0):
    data = None
    headers = {}
    if payload is not None:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8")
            try:
                return resp.status, json.loads(raw)
            except json.JSONDecodeError:
                return resp.status, raw
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", "replace")
        try:
            return exc.code, json.loads(raw)
        except json.JSONDecodeError:
            return exc.code, raw


class TwoBoardIntegrationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        os.environ["DBRIDGE_SIMULATE"] = "1"
        cls.tmp = Path(tempfile.mkdtemp(prefix="pineapet-2board-"))
        shared_token = "two-board-pet-test-token-778899"

        def make_cfg(did, peer, tmp_name, name):
            return AgentConfig(
                device_id=did,
                token=shared_token,
                bind="127.0.0.1",
                port=0,
                mode="direct",
                peers={peer: "http://127.0.0.1:1"},
                allowed_callers=[peer],
                max_depth=3,
                default_timeout_ms=8000,
                log_file=str(cls.tmp / f"{tmp_name}.jsonl"),
                harness_tools=[],
                test_tools=False,
                simulate=True,
                pet={
                    "enabled": True,
                    "name": name,
                    "state_file": str(cls.tmp / f"state_{did}.json"),
                    "permission_mode": "full",
                    "confirm_destructive": True,
                    "remote_shell": "readonly",
                    "remote_fs_write": False,
                    "ai_enabled": False,
                },
                ai={"enabled": False},
            )

        cls.a = Agent(make_cfg("a", "b", "agent_a", "果果"))
        cls.b = Agent(make_cfg("b", "a", "agent_b", "栗栗"))
        pa = cls.a.start_background()
        pb = cls.b.start_background()
        cls.url_a = f"http://127.0.0.1:{pa}"
        cls.url_b = f"http://127.0.0.1:{pb}"
        cls.a.config.peers["b"] = cls.url_b
        cls.b.config.peers["a"] = cls.url_a
        # 预热宠物引擎
        cls.a.pet_engine
        cls.b.pet_engine

    @classmethod
    def tearDownClass(cls):
        cls.a.shutdown()
        cls.b.shutdown()
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def test_30_localhost_pet_status_action_events_harness(self):
        code, st = http_json("GET", self.url_a + "/pet/status?pid=" + str(os.getpid()))
        self.assertEqual(code, 200)
        self.assertTrue(st.get("ok"))
        self.assertEqual(st["pet"]["name"], "果果")
        self.assertEqual(st["bridge"]["mode"], "direct")

        code, care = http_json("POST", self.url_a + "/pet/action", {"op": "feed", "food": "cake", "ui_pid": os.getpid()})
        self.assertEqual(code, 200)
        self.assertTrue(care.get("ok"))
        self.assertIn("reply", care)

        # 无 Key 时 localhost chat 走本地反射 root 命令
        with mock.patch.object(pet_agent, "read_api_key", return_value=""):
            code, chat = http_json("POST", self.url_a + "/pet/action", {"op": "chat", "text": "执行 echo localhost_root_ok", "ui_pid": os.getpid()}, timeout=20)
            self.assertEqual(code, 200)
            self.assertIn("localhost_root_ok", chat.get("reply", ""))

        code, ev = http_json("GET", self.url_a + "/pet/events?after=0")
        self.assertEqual(code, 200)
        self.assertTrue(any(e.get("type") in ("care", "reply") for e in ev.get("events", [])))
        self.assertIn("pending", ev)

        # 本地 O5 Harness 安全工具（返回纯文本）
        code, htxt = http_json("POST", self.url_a + "/harness/local/pet_status", {"arguments": {}})
        self.assertEqual(code, 200)
        self.assertIsInstance(htxt, str)
        self.assertIn("果果", htxt)

        code, hcare = http_json("POST", self.url_a + "/harness/local/pet_care", {"arguments": {"action": "pat"}})
        self.assertEqual(code, 200)
        self.assertIsInstance(hcare, str)
        self.assertFalse(hcare.startswith("ERROR["))

        # 本地 harness 不开放 shell 工具
        code, hbad = http_json("POST", self.url_a + "/harness/local/board_shell", {"arguments": {"command": "id"}})
        self.assertEqual(code, 200)
        self.assertTrue(str(hbad).startswith("ERROR["))

    def test_31_cross_board_pet_card_and_social_signed_acl(self):
        # A -> B 通过 HMAC 签名 /call 读名片
        env = self.a.call_peer("b", "pet.card", {}, timeout_ms=5000)
        card_b = env.get("result", env)
        self.assertEqual(card_b.get("name"), "栗栗")

        # A 送礼给 B：B 的 caller 必须被识别为 A（HMAC 验签身份），且 inbox/好友记录生效
        eng_b = self.b.pet_engine
        nuts_b0 = eng_b.state.data["nuts"]
        res = self.a.pet_engine.social_out("b", "gift", "请你吃松果", nuts=5)
        self.assertTrue(res.get("ok"), res)
        self.assertEqual(eng_b.state.data["nuts"], nuts_b0 + 5)
        ev_b = eng_b.events_after(0)["events"]
        recv = [e for e in ev_b if e.get("type") == "social_recv"]
        self.assertTrue(recv)
        self.assertEqual(recv[-1].get("from_board"), "a")
        self.assertEqual(recv[-1].get("from_pet"), "果果")
        self.assertTrue(any(f.get("board_id") == "a" for f in eng_b.state.data["friends"].values()))

    def test_32_cross_board_delegate_respects_remote_policy(self):
        # A 委派 B 执行只读命令：B 在无 Key 下经 _reflex_owner(origin='peer:a') 执行只读命令并返回
        with mock.patch.object(pet_agent, "read_api_key", return_value=""):
            res = self.a.pet_engine.delegate_peer("b", "执行 echo cross_board_delegate_ok")
            self.assertTrue(res.get("ok"), res)
            self.assertIn("cross_board_delegate_ok", res.get("reply", ""))

            # A 试图让 B 修改 B 的文件：B 必须按对端只读策略拒绝，不落盘
            marker_b = self.tmp / "peer_should_not_write_b.txt"
            res2 = self.a.pet_engine.delegate_peer("b", f"执行 touch {marker_b.as_posix()}")
            self.assertFalse(marker_b.exists(), "跨板委派不能写入对端文件！")
            self.assertTrue(res2.get("reply"))

    def test_33_unauthenticated_call_rejected(self):
        # 无 HMAC 直接 POST /call 调 pet.social -> 401/403
        code, _ = http_json("POST", self.url_b + "/call", {"caller": "a", "tool": "pet.social", "args": {"kind": "gift", "nuts": 30}})
        self.assertIn(code, (401, 403))

    def test_34_pet_harness_config_and_cli_config_generation(self):
        from dbridge import cli

        raw = {
            "mode": "direct",
            "token": "x" * 32,
            "agent_port": 17800,
            "allow": {"a": ["b"], "b": ["a"]},
            "devices": {
                "a": {"lan_host": "10.145.25.1", "ssh": {"host": "10.145.25.1", "user": "root"}},
                "b": {"lan_host": "10.145.25.100", "ssh": {"host": "10.145.25.100", "user": "root"}},
            },
            "pet": {"name": "果仔", "profiles": {"b": {"name": "栗栗"}}},
        }
        ca = cli.build_direct_agent_config(raw, "a")
        self.assertEqual(ca["pet"]["name"], "果仔")
        self.assertIn("b", ca["allowed_callers"])
        self.assertIn("b", ca["peers"])
        tool_names_a = {t["name"] for t in ca["harness_tools"]}
        self.assertIn("b_pet_social", tool_names_a)
        self.assertIn("b_pet_delegate", tool_names_a)
        self.assertIn("b_pet_card", tool_names_a)

    def test_35_cli_pet_harness_config_script_mode(self):
        # 按 README 方式直接以脚本运行 cli.py（__package__ 为空）也必须正常工作
        import subprocess
        cfg_file = self.tmp / "cli_pet_cfg.json"
        cfg_file.write_text(json.dumps({
            "mode": "direct", "token": "x" * 32, "agent_port": 17800,
            "allow": {"a": ["b"]},
            "devices": {"a": {"lan_host": "10.0.0.1"}, "b": {"lan_host": "10.0.0.2"}},
        }), encoding="utf-8")
        proc = subprocess.run(
            [sys.executable, "-B", str(ROOT / "dbridge" / "cli.py"), "pet-harness-config", "--config", str(cfg_file), "--device", "a"],
            capture_output=True, timeout=20,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr.decode("utf-8", "replace"))
        text = proc.stdout.decode("utf-8")
        js = json.loads(text[text.index("{"):])
        urls = {e["name"]: e["url"] for e in js["tools"]["custom"]["http"]}
        self.assertEqual(set(urls), {"pet_status", "pet_care", "pet_social"})
        for name, u in urls.items():
            self.assertEqual(u, f"http://127.0.0.1:17800/harness/local/{name}")


class LocalReflexSwitchTests(PetEngineCase):
    def test_40_events_carry_boot_id_unique_per_engine(self):
        b1 = self.eng.events_after(0)["boot_id"]
        self.assertTrue(b1)
        self.assertEqual(self.eng.events_after(0)["boot_id"], b1)
        eng2 = PetEngine(self.fake_agent, self.pcfg, {"endpoint": "https://api.invalid/v1"})
        try:
            self.assertNotEqual(eng2.events_after(0)["boot_id"], b1)
        finally:
            eng2.close()

    def test_39_reflex_switch_app_and_back_home_events(self):
        apps = {"ok": True, "apps": [
            {"id": "device_bridge", "name": "DeviceBridge", "name_zh": "设备桥"},
            {"id": "pineapet", "name": "PineaPet", "name_zh": "松果灵宠"},
        ]}
        with mock.patch.object(pet_agent, "list_apps", return_value=apps), \
             mock.patch.object(self.eng, "emit") as m_emit:
            res1 = self.eng.handle_action({"op": "chat", "text": "打开设备桥", "ui_pid": 4321})
            self.assertTrue(res1.get("ok"), res1)
            sw_events = [c for c in m_emit.call_args_list if c[0] and c[0][0] == "switch_app"]
            self.assertTrue(sw_events, "打开设备桥必须发射 switch_app 事件")
            self.assertEqual(sw_events[-1][1].get("app_id"), "device_bridge")

            m_emit.reset_mock()
            res2 = self.eng.handle_action({"op": "chat", "text": "回到首页", "ui_pid": 4321})
            self.assertTrue(res2.get("ok"), res2)
            self.assertTrue(any(c[0] and c[0][0] == "back_to_home" for c in m_emit.call_args_list))

            # 「开灯/补光灯」等灯具指令不得被切应用正则吞掉
            m_emit.reset_mock()
            self.eng.handle_action({"op": "chat", "text": "打开补光灯", "ui_pid": 4321})
            self.assertFalse(any(c[0] and c[0][0] == "switch_app" for c in m_emit.call_args_list))


class PetCameraIsolationTests(unittest.TestCase):
    """验证摄像头采集隔离与异常日志落盘（不碰真机，不调用真实摄像头）。"""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="pet_cam_test_"))

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_41_capture_retries_transient_vi_error_in_fresh_child_only(self):
        from dbridge.common import BridgeError as BE

        self.assertIn("/proc/sys/vm/compact_memory", pet_board._CAM_CHILD_SRC)
        self.assertIn("/proc/sys/vm/drop_caches", pet_board._CAM_CHILD_SRC)
        ok_info = {"width": 320, "height": 240, "bytes": 1234, "sha256": "ab" * 32}
        with mock.patch.object(pet_board, "is_simulated", return_value=False), \
             mock.patch.object(pet_board, "_root_dir", return_value=self.tmp), \
             mock.patch.object(pet_board.time, "sleep"), \
             mock.patch.object(pet_board, "_capture_photo_subprocess",
                               side_effect=[BE("camera_error", "摄像头拍照失败：RuntimeError: : Runtime error: vi init failed"), ok_info]) as m_cap:
            res = pet_board.capture_photo(width=320, quality=75, warmup_s=1.0)
            self.assertEqual(res["bytes"], 1234)
            self.assertEqual(m_cap.call_count, 2)
        self.assertFalse(pet_board._cam_lock.locked())

        # 非瞬态错误（例如参数/权限错误）不重试，一次直接抛出
        with mock.patch.object(pet_board, "is_simulated", return_value=False), \
             mock.patch.object(pet_board, "_root_dir", return_value=self.tmp), \
             mock.patch.object(pet_board, "_capture_photo_subprocess",
                               side_effect=BE("camera_error", "摄像头权限不足")) as m_cap2:
            with self.assertRaises(BE):
                pet_board.capture_photo(width=320, quality=75, warmup_s=1.0)
            self.assertEqual(m_cap2.call_count, 1)
        self.assertFalse(pet_board._cam_lock.locked())

    def test_36_capture_timeout_kills_child_restores_isp_and_releases_lock(self):
        from dbridge.common import BridgeError as BE

        class FakeProc:
            def __init__(self):
                self.pid = 987654
                self.killed = False
                self.waits = 0

            def wait(self, timeout=None):
                self.waits += 1
                if self.waits == 1:
                    raise pet_board.subprocess.TimeoutExpired(cmd="cam", timeout=timeout or 9)
                return -9

            def kill(self):
                self.killed = True

        fake_proc = FakeProc()
        with mock.patch.object(pet_board, "is_simulated", return_value=False), \
             mock.patch.object(pet_board, "_root_dir", return_value=self.tmp), \
             mock.patch.object(pet_board.subprocess, "run") as m_run, \
             mock.patch.object(pet_board.subprocess, "Popen", return_value=fake_proc):
            with self.assertRaises(BE) as cm:
                pet_board.capture_photo(width=320, quality=75, warmup_s=1.0)
        self.assertEqual(cm.exception.code, "camera_timeout")
        self.assertTrue(fake_proc.killed, "超时必须杀死采集子进程")
        m_run.assert_not_called()  # 子进程与超时清理均不得改动 ai_isp 系统配置
        self.assertFalse(pet_board._cam_lock.locked(), "异常后必须释放摄像头互斥锁")
        self.assertFalse(list((self.tmp / "captures").glob("photo-*.jpg")))

    def test_37_concurrent_capture_rejected_nonblocking(self):
        with mock.patch.object(pet_board, "is_simulated", return_value=False), \
             mock.patch.object(pet_board, "_root_dir", return_value=self.tmp):
            self.assertTrue(pet_board._cam_lock.acquire(timeout=2))
            try:
                with self.assertRaises(BridgeError) as cm:
                    pet_board.capture_photo(width=320, quality=75)
                self.assertEqual(cm.exception.code, "busy")
            finally:
                pet_board._cam_lock.release()
            self.assertFalse(pet_board._cam_lock.locked())

    def test_38_pet_action_unexpected_exception_writes_error_log_and_redacts(self):
        from dbridge import pet_bridge

        secret = "sk-supersecret99887766"
        fake_agent = SimpleNamespace(
            pet_engine=SimpleNamespace(
                handle_action=mock.Mock(side_effect=RuntimeError(f"camera crashed token={secret}")),
                pending_for_ui=lambda: [],
            )
        )
        captured_log = {}
        real_open = Path.open

        # 将 pet_errors.log 重定向到临时目录，不污染仓库目录
        log_target = self.tmp / "pet_errors.log"

        def intercept_open(self, mode="r", *args, **kw):
            if self.name == "pet_errors.log":
                return real_open(log_target, mode, *args, **kw)
            return real_open(self, mode, *args, **kw)

        with mock.patch.object(Path, "open", intercept_open):
            status, resp = pet_bridge.handle_pet_action(fake_agent, {"op": "capture"})
        self.assertEqual(status, 200)
        self.assertFalse(resp["ok"])
        self.assertIn("这件事我没做成", resp["reply"])
        self.assertIn("RuntimeError", resp["reply"])
        self.assertNotIn(secret, resp["reply"])
        self.assertNotIn(secret, resp["error"])
        logged = log_target.read_text(encoding="utf-8")
        self.assertIn("Traceback", logged)
        self.assertIn("RuntimeError", logged)
        self.assertNotIn(secret, logged, "错误日志也不能泄漏密钥")


# ---------------------------------------------------------------------------
# 2.0 新能力：定时任务 / 自定义工具 / 对话历史 / 实时画面提问
# ---------------------------------------------------------------------------
class NewAgentOpsTests(PetEngineCase):
    def _jpg(self, path: Path, payload: bytes = b"") -> Path:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"\xff\xd8\xff\xe0" + (payload or b"fake-jpeg-body") + b"\xff\xd9")
        return path

    def test_40_schedule_daily_interval_once_lifecycle(self):
        st = self.eng.state
        now = time.mktime((2026, 12, 23, 7, 0, 0, 0, 0, -1))
        r = st.add_schedule("该喝水啦", "daily", "08:00", now=now)
        self.assertTrue(r["ok"], r)
        s_daily = r["schedule"]
        self.assertEqual(s_daily["time"], "08:00")
        self.assertEqual(s_daily["next_ts"], time.mktime((2026, 12, 23, 8, 0, 0, 0, 0, -1)))
        self.assertEqual(st.due_schedules(now + 3599), [])
        fired = st.due_schedules(now + 3601)
        self.assertEqual(len(fired), 1)
        self.assertEqual(fired[0]["title"], "该喝水啦")
        pub = [s for s in st.public_schedules() if s["id"] == s_daily["id"]][0]
        self.assertEqual(pub["run_count"], 1)
        self.assertTrue(pub["enabled"])
        self.assertEqual(pub["next_ts"], time.mktime((2026, 12, 24, 8, 0, 0, 0, 0, -1)))

        r2 = st.add_schedule("起来活动", "interval", every_min=30, now=now)
        self.assertTrue(r2["ok"])
        self.assertEqual(r2["schedule"]["every_min"], 30)
        self.assertEqual(r2["schedule"]["next_ts"], now + 1800)
        fired2 = st.due_schedules(now + 1801)
        self.assertEqual([f["title"] for f in fired2], ["起来活动"])
        nxt2 = [s for s in st.public_schedules() if s["id"] == r2["schedule"]["id"]][0]
        self.assertEqual(nxt2["next_ts"], now + 1801 + 1800)

        r3 = st.add_schedule("收衣服", "once", after_min=10, now=now)
        self.assertTrue(r3["ok"])
        self.assertEqual(st.due_schedules(now + 599), [])
        fired3 = st.due_schedules(now + 601)
        self.assertEqual([f["title"] for f in fired3], ["收衣服"])
        pub3 = [s for s in st.public_schedules() if s["id"] == r3["schedule"]["id"]][0]
        self.assertFalse(pub3["enabled"])
        later = st.due_schedules(now + 10000)
        self.assertEqual([f["title"] for f in later], ["起来活动"], "interval 应按周期再次触发")
        self.assertNotIn("收衣服", [f["title"] for f in later], "once 触发一次后不得再触发")

        # 开关与删除、非法入参
        off = st.toggle_schedule(r2["schedule"]["id"], False)
        self.assertTrue(off["ok"])
        self.assertFalse(off["schedule"]["enabled"])
        on = st.toggle_schedule(r2["schedule"]["id"])
        self.assertTrue(on["schedule"]["enabled"])
        self.assertTrue(st.remove_schedule(r2["schedule"]["id"])["ok"])
        self.assertFalse(st.add_schedule("x", "daily", "25:99")["ok"])
        self.assertFalse(st.add_schedule("", "daily", "08:00")["ok"])
        self.assertFalse(st.add_schedule("x", "weird")["ok"])
        # 持久化：重新加载仍保留
        st2 = pet_state.PetState(self.tmp / "state_a.json")
        titles = [s["title"] for s in st2.public_schedules()]
        self.assertIn("该喝水啦", titles)

    def test_41_custom_tool_crud_and_actions(self):
        st = self.eng.state
        r = st.add_custom_tool("查温度", "读取 CPU 温度", "echo TEMP42")
        self.assertTrue(r["ok"], r)
        self.assertFalse(st.add_custom_tool("查温度", "重复", "echo dup")["ok"])
        self.assertFalse(st.add_custom_tool("空命令", "", "")["ok"])

        lst = self.eng.handle_action({"op": "tool_list"})
        self.assertTrue(lst["ok"])
        self.assertEqual([t["name"] for t in lst["tools"]], ["查温度"])
        self.assertGreaterEqual(len(lst["builtin"]), 10)

        run_res = self.eng.handle_action({"op": "tool_run", "name": "查温度"})
        self.assertTrue(run_res["ok"], run_res)
        self.assertIn("TEMP42", run_res["stdout"])
        self.assertIn("查温度", run_res["reply"])
        self.assertEqual(st.public_custom_tools()[0]["run_count"], 1)

        # {args} 占位符 + 追加参数
        self.assertTrue(st.add_custom_tool("回声", "返回参数", "echo {args}")["ok"])
        rr = self.eng.handle_action({"op": "tool_run", "name": "回声", "args": "hello_9"})
        self.assertTrue(rr["ok"])
        self.assertIn("hello_9", rr["stdout"])

        # 删除
        rm = self.eng.handle_action({"op": "tool_remove", "name": "回声"})
        self.assertTrue(rm["ok"])
        self.assertEqual([t["name"] for t in st.public_custom_tools()], ["查温度"])

        # 危险命令走屏幕确认，不直接执行
        self.assertTrue(st.add_custom_tool("重启", "重启板子", "reboot")["ok"])
        danger = self.eng.handle_action({"op": "tool_run", "name": "重启"})
        self.assertEqual(danger.get("status"), "needs_confirmation")
        pend = self.eng.pending_for_ui()
        self.assertEqual(len(pend), 1)
        self.assertIn("reboot", pend[0]["summary"])
        self.eng.reject(pend[0]["confirm_id"])

        # 远程 origin 不能管理
        denied = self.eng._execute_local_tool("pet_tool", {"action": "list"}, origin="peer-b")
        self.assertFalse(denied["ok"])

    def test_42_reflex_schedule_and_tools_parsing(self):
        r = self.eng.chat_owner("每天 8 点提醒我喝水")
        self.assertEqual(r.get("mode"), "local_reflex", r)
        sch = self.eng.state.public_schedules()
        self.assertEqual(len(sch), 1)
        self.assertEqual((sch[0]["kind"], sch[0]["time"], sch[0]["title"]), ("daily", "08:00", "喝水"))
        self.assertIn("每天 08:00", r["reply"])

        self.eng.chat_owner("每 30 分钟提醒我起来活动")
        self.eng.chat_owner("10 分钟后提醒我收衣服")
        sch = self.eng.state.public_schedules()
        kinds = {s["title"]: s["kind"] for s in sch}
        self.assertEqual(kinds.get("起来活动"), "interval")
        self.assertEqual(kinds.get("收衣服"), "once")

        r_list = self.eng.chat_owner("我有哪些提醒")
        self.assertIn("喝水", r_list["reply"])
        self.assertIn("收衣服", r_list["reply"])

        r_rm = self.eng.chat_owner("取消提醒 收衣服")
        self.assertTrue(r_rm["ok"])
        self.assertNotIn("收衣服", [s["title"] for s in self.eng.state.public_schedules()])

        # 自定义工具：添加 → 查看 → 运行 → 删除
        r_add = self.eng.chat_owner("添加工具 查温度 = echo TEMP42")
        self.assertTrue(r_add.get("ok"), r_add)
        self.assertIn("查温度", [t["name"] for t in self.eng.state.public_custom_tools()])
        r_tools = self.eng.chat_owner("我有哪些工具")
        self.assertIn("查温度", r_tools["reply"])
        r_run = self.eng.chat_owner("运行工具 查温度")
        self.assertIn("TEMP42", r_run["reply"])
        r_del = self.eng.chat_owner("删除工具 查温度")
        self.assertEqual(self.eng.state.public_custom_tools(), [])
        # 原有 shell 反射不能被破坏
        r_sh = self.eng.chat_owner("执行 echo still_shell_ok")
        self.assertIn("still_shell_ok", r_sh["reply"])

    def test_43_llm_function_calling_schedule_and_tool(self):
        self.eng.ai_enabled = True
        fc1 = {"choices": [{"message": {"tool_calls": [{"id": "c1", "type": "function", "function": {"name": "pet_schedule", "arguments": json.dumps({"action": "add", "kind": "daily", "time": "09:30", "text": "晨会"}, ensure_ascii=False)}}]}}]}
        fin = {"choices": [{"message": {"content": "定好啦！每天 09:30 提醒你晨会。"}}]}
        schemas = {s["function"]["name"] for s in schemas_for_origin("owner")}
        self.assertTrue({"pet_schedule", "pet_tool"}.issubset(schemas))
        remote_schemas = {s["function"]["name"] for s in schemas_for_origin("peer-b")}
        self.assertFalse({"pet_schedule", "pet_tool"} & remote_schemas)
        with mock.patch.object(pet_agent, "read_api_key", return_value="sk-fake-key-000"), \
             mock.patch.object(pet_agent, "request_completion", side_effect=[fc1, fin]):
            # 不用「每天 N 点」句式，避开本地反射，专门验证 LLM function calling 链路
            r = self.eng.chat_owner("以后每个工作日早上九点半叫我开晨会")
        self.assertEqual(r.get("mode"), "agent", r)
        self.assertIn("pet_schedule", r.get("tools_used", []))
        self.assertEqual([(s["time"], s["title"]) for s in self.eng.state.public_schedules()], [("09:30", "晨会")])

    def test_44_vision_frame_validates_path_binds_photo_and_confirms(self):
        base = self.tmp / "petroot"
        good = self._jpg(base / "captures" / "live_1.jpg")
        outside = self._jpg(self.tmp / "outside.jpg")
        bad = base / "captures" / "bad.jpg"
        bad.parent.mkdir(parents=True, exist_ok=True)
        bad.write_bytes(b"not-a-jpeg")
        with mock.patch.object(pet_agent, "_root_dir", return_value=base):
            r_out = self.eng.handle_action({"op": "vision_frame", "photo_path": str(outside), "question": "?"})
            self.assertFalse(r_out["ok"])
            self.assertEqual(r_out.get("code"), "invalid_path")
            r_bad = self.eng.handle_action({"op": "vision_frame", "photo_path": str(bad), "question": "?"})
            self.assertFalse(r_bad["ok"])
            self.assertEqual(r_bad.get("code"), "invalid_image")
            r_ok = self.eng.handle_action({"op": "vision_frame", "photo_path": str(good), "question": "画面里有什么"})
            self.assertTrue(r_ok["ok"], r_ok)
            pend = self.eng.pending_for_ui()
            self.assertEqual(len(pend), 1)
            self.assertEqual(pend[0]["risk"], "privacy")
            self.assertEqual(pend[0]["photo_path"], str(good.resolve()))
            # 确认前绝不上传
            with mock.patch.object(pet_agent, "vision_describe", return_value={"description": "一只松果", "model": "v"}) as vd:
                vd.assert_not_called()
                approved = self.eng.approve(pend[0]["confirm_id"])
            self.assertTrue(approved["ok"], approved)
            vd.assert_called_once()
            self.assertEqual(vd.call_args[0][0], good.read_bytes())
            self.assertIn("一只松果", approved["reply"])

    def test_45_tick_emits_reminder_and_history_api(self):
        st = self.eng.state
        r = st.add_schedule("喝水", "interval", every_min=5)
        self.assertTrue(r["ok"])
        with st.lock:
            st.data["schedules"][0]["next_ts"] = time.time() - 1
        self.eng._check_schedules()
        evs = self.eng.events_after(0)["events"]
        rem = [e for e in evs if e["type"] == "reminder"]
        self.assertEqual(len(rem), 1)
        self.assertEqual(rem[0]["title"], "喝水")
        self.assertIn("定时提醒", rem[0]["reply"])
        self.assertEqual(st.public_schedules()[0]["run_count"], 1)
        hist = self.eng.handle_action({"op": "history", "limit": 10})
        self.assertTrue(hist["ok"])
        self.assertTrue(any("定时提醒" in m["content"] for m in hist["messages"]))
        self.eng.chat_owner("记住 我喜欢松果")
        hist2 = self.eng.handle_action({"op": "history", "limit": 10})
        self.assertTrue(any(m["role"] == "user" and "松果" in m["content"] for m in hist2["messages"]))


class AgentReliabilityTests(PetEngineCase):
    """回归：语音 Agent 的定时任务 / 打开应用 必须真的落地（不能靠小模型自觉调工具）。"""

    def setUp(self):
        super().setUp()
        self.eng.ai_enabled = True  # 云端 AI 在线（Key 用 mock 注入）

    APPS = [
        {"id": "app_store", "name": "App Store", "name_zh": "应用商店"},
        {"id": "settings", "name": "Settings", "name_zh": "设置"},
        {"id": "camera", "name": "Camera", "name_zh": "相机"},
        {"id": "pineapet", "name": "PineaPet", "name_zh": "松果灵宠"},
        {"id": "local_chat", "name": "Local Chat", "name_zh": "本地聊天"},
    ]

    def test_46_owner_fast_path_schedule_and_apps_even_when_llm_misses_tools(self):
        # 模型在线，但这次只回文字不调工具（板 A 实测 MiniCPM5 的失败模式）：确定性快车道必须兜住
        llm_calls = {"n": 0}

        def fake_req(*a, **k):
            llm_calls["n"] += 1
            return {"choices": [{"message": {"role": "assistant", "content": "上班辛苦啦，加油～"}}]}

        with mock.patch.object(pet_agent, "read_api_key", return_value="sk-fake-key-000111"), \
             mock.patch.object(pet_agent, "request_completion", side_effect=fake_req), \
             mock.patch.object(pet_agent, "list_apps", return_value={"ok": True, "apps": [dict(a) for a in self.APPS]}), \
             mock.patch.object(self.eng, "emit") as m_emit:
            r = self.eng.chat_owner("设置定时任务,每天早上7点闹钟")
            self.assertEqual(r.get("mode"), "reflex", r)
            self.assertEqual(llm_calls["n"], 0, "定时任务快车道不应请求云端 LLM")
            sch = self.eng.state.public_schedules()
            self.assertEqual(len(sch), 1)
            self.assertEqual((sch[0]["kind"], sch[0]["time"], sch[0]["title"]), ("daily", "07:00", "闹钟响啦"))
            self.assertIn("07:00", r["reply"])

            # 打开应用：真的发出 switch_app 事件（前台才能切到 app_store）
            r2 = self.eng.handle_action({"op": "chat", "text": "打开应用商店", "ui_pid": 4321})
            self.assertEqual(r2.get("mode"), "reflex", r2)
            sw = [c for c in m_emit.call_args_list if c[0] and c[0][0] == "switch_app"]
            self.assertTrue(sw, "打开应用商店必须发出 switch_app")
            self.assertEqual(sw[-1][1].get("app_id"), "app_store")
            self.assertIn("应用商店", r2["reply"])

            m_emit.reset_mock()
            r3 = self.eng.handle_action({"op": "chat", "text": "打开设置", "ui_pid": 4321})
            sw3 = [c for c in m_emit.call_args_list if c[0] and c[0][0] == "switch_app"]
            self.assertTrue(sw3)
            self.assertEqual(sw3[-1][1].get("app_id"), "settings")

            # 「打开其他app」：先列出常用应用让主人挑，不假装已经切换
            m_emit.reset_mock()
            r4 = self.eng.handle_action({"op": "chat", "text": "打开其他app", "ui_pid": 4321})
            self.assertEqual(r4.get("mode"), "reflex", r4)
            self.assertFalse([c for c in m_emit.call_args_list if c[0] and c[0][0] == "switch_app"])
            self.assertIn("应用商店", r4["reply"])
            self.assertIn("板上装了 5 个应用", r4["reply"])
            self.assertEqual(llm_calls["n"], 0, "打开应用快车道不应请求云端 LLM")

            # 只是陈述「每天 8 点上班」不能被当成定时指令（交给 LLM 正常闲聊）
            r5 = self.eng.chat_owner("我每天8点上班")
            self.assertEqual(r5.get("mode"), "agent", r5)
            self.assertEqual(llm_calls["n"], 1)
            self.assertEqual(len(self.eng.state.public_schedules()), 1)

    def test_47_claim_guard_nudges_once_when_model_only_pretends(self):
        first = {"choices": [{"message": {"role": "assistant", "content": "好的，已经帮你设置好每个工作日九点半的闹钟啦～"}}]}
        fc = {"choices": [{"message": {"tool_calls": [{"id": "c1", "type": "function", "function": {"name": "pet_schedule", "arguments": json.dumps({"action": "add", "kind": "daily", "time": "09:30", "text": "开晨会"}, ensure_ascii=False)}}]}}]}
        fin = {"choices": [{"message": {"role": "assistant", "content": "定好啦！每天 09:30 提醒你开晨会～"}}]}
        seq = [first, fc, fin]
        seen = []

        def fake_req(ai_cfg, key, messages, tools, **kw):
            seen.append(json.dumps(messages, ensure_ascii=False))
            return seq[len(seen) - 1]

        with mock.patch.object(pet_agent, "read_api_key", return_value="sk-fake-key-000111"), \
             mock.patch.object(pet_agent, "request_completion", side_effect=fake_req):
            r = self.eng.chat_owner("以后每个工作日早上九点半叫我开晨会")
        self.assertEqual(r.get("mode"), "agent", r)
        self.assertIn("pet_schedule", r.get("tools_used", []))
        self.assertEqual([(s["time"], s["title"]) for s in self.eng.state.public_schedules()], [("09:30", "开晨会")])
        self.assertEqual(len(seen), 3, "第一次纯文字承诺应触发一次系统校验纠偏，随后模型补上工具调用")
        self.assertIn("系统校验", seen[1])

        # 模型一直只肯回文字：最多纠偏两次（P2 起），之后如实采用其文字，不无限重试
        seq2 = [
            {"choices": [{"message": {"content": "好的，我马上帮你打开应用商店！"}}]},
            {"choices": [{"message": {"content": "抱歉，这件事我现在没能动手完成。"}}]},
        ]
        idx = {"i": 0}

        def fake_req2(*a, **k):
            idx["i"] += 1
            return seq2[min(idx["i"] - 1, 1)]

        with mock.patch.object(pet_agent, "read_api_key", return_value="sk-fake-key-000111"), \
             mock.patch.object(pet_agent, "request_completion", side_effect=fake_req2):
            r2 = self.eng.chat_owner("把应用商店打开")
        self.assertEqual(idx["i"], 3, "首答 + 2 次系统纠偏（第二次标「最后一次」）")
        self.assertEqual(r2["reply"], "抱歉，这件事我现在没能动手完成。")
        self.assertNotIn("board_apps", r2.get("tools_used", []))

        # 普通闲聊（没有做事动词）不做纠偏，只请求一次
        with mock.patch.object(pet_agent, "read_api_key", return_value="sk-fake-key-000111"), \
             mock.patch.object(pet_agent, "request_completion", side_effect=[{"choices": [{"message": {"content": "你好呀，今天也要开心～"}}]}]):
            r3 = self.eng.chat_owner("你好呀")
        self.assertEqual(r3["reply"], "你好呀，今天也要开心～")

    def test_48_board_apps_list_result_is_compact_and_switch_follows(self):
        apps = [{"id": f"app_{i:02d}", "name": f"App {i:02d}", "name_zh": f"应用{i:02d}"} for i in range(58)]
        apps[0] = {"id": "app_store", "name": "App Store", "name_zh": "应用商店"}
        apps[10] = {"id": "settings", "name": "Settings", "name_zh": "设置"}
        steps = [
            {"choices": [{"message": {"tool_calls": [{"id": "c1", "type": "function", "function": {"name": "board_apps", "arguments": '{"op":"list"}'}}]}}]},
            {"choices": [{"message": {"tool_calls": [{"id": "c2", "type": "function", "function": {"name": "board_apps", "arguments": '{"op":"switch","app_id":"app_store"}'}}]}}]},
            {"choices": [{"message": {"content": "好嘞，正在切到应用商店～"}}]},
        ]
        captured = []

        def fake_req(ai_cfg, key, messages, tools, **kw):
            captured.append(json.loads(json.dumps(messages, ensure_ascii=False)))
            return steps[len(captured) - 1]

        with mock.patch.object(pet_agent, "read_api_key", return_value="sk-fake-key-000111"), \
             mock.patch.object(pet_agent, "request_completion", side_effect=fake_req), \
             mock.patch.object(pet_agent, "list_apps", return_value={"ok": True, "apps": apps, "count": len(apps)}), \
             mock.patch.object(self.eng, "emit") as m_emit:
            r = self.eng.handle_action({"op": "chat", "text": "帮我把那个买东西的应用打开", "ui_pid": 4321})
        self.assertTrue(r.get("ok"), r)
        self.assertIn("board_apps", r.get("tools_used", []))
        self.assertNotIn("reflex", str(r.get("mode")))  # 模糊说法交给 LLM 多步工具循环
        # 第二轮请求里 board_apps list 的工具结果是完整、未截断、可解析的紧凑 JSON（58 个应用全在）
        tool_msgs = [m for m in captured[1] if m.get("role") == "tool"]
        self.assertTrue(tool_msgs)
        payload = json.loads(tool_msgs[0]["content"])
        self.assertEqual(len(payload["apps"]), 58)
        self.assertIn("settings", [a["id"] for a in payload["apps"]])
        self.assertLessEqual(len(tool_msgs[0]["content"]), 3200)
        # 第三步模型真的调了 switch → 前台收到 switch_app 事件
        sw = [c for c in m_emit.call_args_list if c[0] and c[0][0] == "switch_app"]
        self.assertTrue(sw, "board_apps switch 必须触发 switch_app 事件")
        self.assertEqual(sw[-1][1].get("app_id"), "app_store")
        self.assertNotIn("系统校验", json.dumps(captured[-1], ensure_ascii=False))


class GrowthDigestAndLifeTests(PetEngineCase):
    """v3.4：宠物作为 Agent 的主动性（自省/动作）与成长沉淀（日记/成就/周报/自检）。"""

    # ---------------------------------------------------------- 日记 / 成就
    def test_50_day_rollover_writes_diary_and_resets(self):
        st = self.eng.state
        st.data["day"] = {"key": "2026-01-01", "counts": {"care": 3, "xp": 45, "tasks": 1}, "level0": 1}
        st.tick(now=time.time())
        diary = st.data["diary"]
        self.assertEqual(len(diary), 1)
        self.assertEqual(diary[0]["day"], "2026-01-01")
        self.assertIn("主人", diary[0]["text"])
        self.assertEqual(st.data["day"]["counts"], {}, "跨天后当天计数必须清零")
        self.assertNotEqual(st.data["day"]["key"], "2026-01-01")

    def test_51_day_rollover_skips_empty_day(self):
        st = self.eng.state
        st.data["day"] = {"key": "2026-01-02", "counts": {}, "level0": 1}
        st.tick(now=time.time())
        self.assertEqual(st.data["diary"], [], "什么都没发生的一天不该生成空日记")

    def test_52_care_counts_flow_into_today(self):
        st = self.eng.state
        st.care("feed", food="nut")
        counts = st.data["day"]["counts"]
        self.assertEqual(int(counts.get("care") or 0), 1)
        self.assertEqual(int(counts.get("feed") or 0), 1)
        self.assertGreater(int(counts.get("xp") or 0), 0)

    def test_53_achievements_unlock_reward_and_event(self):
        st = self.eng.state
        nuts0 = int(st.data["nuts"])
        with st.lock:
            st.data["stats"]["care"] = 60
            st._milestones.clear()
            new = st.check_achievements_locked()
        ids = [n["id"] for n in new]
        self.assertIn("care_50", ids)
        self.assertEqual(int(st.data["nuts"]) - nuts0, 10, "成就奖励松果币应到账")
        self.eng._drain_milestones()
        evs = [e for e in self.eng.events_after(0)["events"] if e["type"] == "growth" and e.get("kind") == "badge"]
        self.assertTrue(any("贴心饲养员" in str(e.get("text")) for e in evs))
        # 幂等：重复检查不再重复发奖
        with st.lock:
            again = st.check_achievements_locked()
        self.assertFalse([a for a in again if a["id"] == "care_50"])

    def test_54_achievements_view_progress(self):
        st = self.eng.state
        with st.lock:
            st.data["stats"]["care"] = 25
        items = {a["id"]: a for a in st.achievements_view()}
        self.assertEqual(items["care_50"]["cur"], 25)
        self.assertEqual(items["care_50"]["target"], 50)
        self.assertFalse(items["care_50"]["got"])
        snap = st.ui_snapshot("a")
        self.assertEqual(snap["achievement_total"], len(pet_state.ACHIEVEMENTS))

    def test_55_growth_report_sums_week(self):
        st = self.eng.state
        today = st.day_key()
        yday = st.day_key(time.time() - 86400)
        with st.lock:
            st.data["diary"] = [
                {"day": yday, "ts": time.time() - 86400, "text": "昨天", "stats": {"xp": 30, "care": 2, "tasks": 1, "social": 1, "chats": 4}},
            ]
            st.data["day"] = {"key": today, "counts": {"xp": 10, "care": 1, "chats": 2}, "level0": 1}
        rep = st.growth_report()
        self.assertEqual(rep["xp"], 40)
        self.assertEqual(rep["care"], 3)
        self.assertEqual(rep["tasks"], 1)
        self.assertEqual(rep["chats"], 6)
        self.assertEqual(len(rep["series"]), 7)
        self.assertEqual(rep["series"][-1]["day"], today)
        payload = self.eng.growth_report_payload()
        self.assertTrue(payload["ok"])
        self.assertIn("最近 7 天", payload["reply"])

    def test_56_export_writes_redacted_json(self):
        st = self.eng.state
        st.care("pat")
        st.remember("主人喜欢蓝莓味", tag="喜好")
        res = self.eng.export_payload()
        self.assertTrue(res["ok"], res)
        raw = Path(res["path"]).read_text(encoding="utf-8")
        self.assertNotIn("pet-unit-test-token", raw)
        self.assertIn("achievements", raw)
        self.assertIn("diary", raw)
        Path(res["path"]).unlink(missing_ok=True)

    def test_57_diary_write_uses_agent_wording(self):
        st = self.eng.state
        st.care("feed", food="nut")
        fake = {"choices": [{"message": {"content": "今天主人喂我吃了松子，我把壳都收好了。"}}]}
        with mock.patch.object(self.eng, "_load_key", return_value=("k-test", "")), \
             mock.patch.object(pet_agent, "request_completion", return_value=fake):
            res = self.eng._self_diary(force=True)
        self.assertTrue(res["ok"], res)
        self.assertEqual(res["entry"]["author"], "self")
        self.assertIn("松子", res["entry"]["text"])
        self.assertTrue(any(e["type"] == "diary_written" for e in self.eng.events_after(0)["events"]))

    def test_58_diary_write_falls_back_when_llm_fails(self):
        self.eng.state.care("play")
        with mock.patch.object(self.eng, "_load_key", return_value=("k-test", "")), \
             mock.patch.object(pet_agent, "request_completion", side_effect=pet_agent.BridgeError("ai_error", "boom")):
            res = self.eng._self_diary(force=True)
        self.assertTrue(res["ok"], res)
        self.assertIn("今天", res["entry"]["text"])
        self.assertNotEqual(res["entry"].get("author"), "self")

    def test_58b_manual_diary_works_on_quiet_day(self):
        """手动「写日记」不因今天没计数而拒绝：写一篇安静的一天，并且同一天重复写会覆盖而不是堆叠。"""
        st = self.eng.state
        st.data["day"] = {"key": st.day_key(time.time()), "counts": {}, "level0": int(st.data.get("level") or 1)}
        with mock.patch.object(self.eng, "_load_key", return_value=("", "")):
            res = self.eng._self_diary(force=True)
        self.assertTrue(res["ok"], res)
        self.assertTrue(res["entry"]["text"], "安静的一天也要有日记文本")
        self.assertEqual(len(st.data["diary"]), 1)
        with mock.patch.object(self.eng, "_load_key", return_value=("", "")):
            res2 = self.eng._self_diary(force=True)
        self.assertTrue(res2["ok"], res2)
        self.assertEqual(len(st.data["diary"]), 1, "同一天重复写日记应覆盖而不是堆叠")
        # 自动跨天结算仍然不写空日记
        st.data["day"] = {"key": "2026-01-03", "counts": {}, "level0": 1}
        st.tick(now=time.time())
        self.assertEqual(len([e for e in st.data["diary"] if e["day"] == "2026-01-03"]), 0)

    # ---------------------------------------------------------- 主动生活
    def test_59_local_life_act_priorities(self):
        st = self.eng.state
        now = time.time()
        st.data["satiety"] = 20
        self.assertEqual(self.eng._local_life_act(now)[0], "beg")
        st.data["satiety"] = 80
        st.data["energy"] = 10
        st.data["resting"] = False
        self.assertEqual(self.eng._local_life_act(now)[0], "sleepy")
        st.data["energy"] = 80
        st.data["mood"] = 30
        self.assertEqual(self.eng._local_life_act(now)[0], "miss")
        st.data["mood"] = 85
        st.data["life"]["last_interact_ts"] = now - 3600
        act, text, reason = self.eng._local_life_act(now)
        self.assertEqual(reason, "miss_you")
        self.assertTrue(text)
        st.data["life"]["last_interact_ts"] = now - 10
        act2, text2, reason2 = self.eng._local_life_act(now)
        self.assertIn(reason2, ("idle", "quiet"))

    def test_60_quiet_hours_silence_bubbles(self):
        st = self.eng.state
        st.data["satiety"] = 80
        st.data["energy"] = 80
        st.data["mood"] = 85
        st.data["resting"] = False
        st.data["life"]["last_interact_ts"] = time.time()
        night = time.mktime((2026, 6, 1, 3, 30, 0, 0, 0, -1))
        self.assertTrue(self.eng._is_quiet_hour(night))
        act, text, reason = self.eng._local_life_act(night)
        self.assertEqual(text, "", "静音时段不说话")
        self.assertEqual(reason, "quiet")

    def test_61_life_once_emits_event_and_releases_lock(self):
        st = self.eng.state
        st.data["satiety"] = 80
        st.data["energy"] = 80
        st.data["mood"] = 85
        st.data["life"]["last_interact_ts"] = time.time()
        now = time.time()
        self.assertTrue(self.eng._life_lock.acquire(blocking=False))
        self.eng._life_lock.release()
        self.eng._life_once(now)
        self.assertTrue(self.eng._life_lock.acquire(blocking=False), "life 执行完必须释放互斥锁")
        self.eng._life_lock.release()
        evs = [e for e in self.eng.events_after(0)["events"] if e["type"] == "life"]
        self.assertTrue(evs)
        self.assertIn(evs[-1]["act"], pet_agent.LIFE_ACT_FACE)
        self.assertIn("face", evs[-1])
        self.assertEqual(st.data["life"]["last_kind"], evs[-1]["act"])

    def test_62_life_llm_quota_and_gap(self):
        now = time.time()
        self.assertTrue(self.eng._life_llm_day_ok(now))
        self.eng._life_llm_ts = now - 10
        self.eng._life_llm_day = {"day": time.strftime("%Y-%m-%d", time.localtime(now)), "n": 1}
        self.assertFalse(self.eng._life_llm_day_ok(now), "15 分钟内不得重复调用云端")
        self.eng._life_llm_ts = 0
        self.eng._life_llm_day = {"day": time.strftime("%Y-%m-%d", time.localtime(now)), "n": pet_agent.LIFE_LLM_DAY_CAP}
        self.assertFalse(self.eng._life_llm_day_ok(now), "每日配额用尽后必须停下")

    def test_63_life_no_key_stays_local(self):
        st = self.eng.state
        st.data["satiety"] = 80
        st.data["energy"] = 80
        st.data["mood"] = 85
        st.data["life"]["last_interact_ts"] = time.time()
        with mock.patch.object(pet_agent, "request_completion") as m_req:
            self.eng._life_once(time.time())
        m_req.assert_not_called()
        ev = [e for e in self.eng.events_after(0)["events"] if e["type"] == "life"][-1]
        self.assertNotEqual(ev.get("reason"), "agent")

    def test_64_maybe_life_respects_ui_and_gap(self):
        st = self.eng.state
        st.data["life"]["last_ts"] = time.time()
        with mock.patch.object(self.eng, "_life_once") as m_once:
            self.eng._maybe_life()  # 距上次行为太近
        m_once.assert_not_called()
        st.data["life"]["last_ts"] = 0
        with mock.patch.object(self.eng, "_ui_active", return_value=False), \
             mock.patch.object(self.eng, "_life_once") as m_once2:
            self.eng._maybe_life()  # 没人在看时不动作
        m_once2.assert_not_called()

    # ---------------------------------------------------------- 云端自检
    def test_65_ai_probe_without_key(self):
        res = self.eng.ai_probe_payload()
        self.assertFalse(res["configured"])
        self.assertEqual([c["state"] for c in res["checks"]], ["skipped", "skipped", "skipped"])
        self.assertIn("AI 设置", res["reply"])

    def test_66_ai_probe_ok_path(self):
        fake = {"choices": [{"message": {"content": "在的"}}]}
        with mock.patch.object(self.eng, "_load_key", return_value=("k-test", "")), \
             mock.patch.object(pet_agent, "request_completion", return_value=fake), \
             mock.patch.object(pet_agent, "tts_synthesize", return_value={"seconds": 1.2, "text": "你好"}):
            res = self.eng.ai_probe_payload()
        states = {c["id"]: c["state"] for c in res["checks"]}
        self.assertEqual(states["chat"], "ok")
        self.assertEqual(states["tts"], "ok")
        self.assertEqual(states["vision"], "manual")
        self.assertTrue(res["ok"])
        self.assertIn("自检通过", res["reply"])

    def test_67_ai_probe_reports_failure(self):
        with mock.patch.object(self.eng, "_load_key", return_value=("k-test", "")), \
             mock.patch.object(pet_agent, "request_completion", side_effect=pet_agent.BridgeError("ai_error", "401")), \
             mock.patch.object(pet_agent, "tts_synthesize", side_effect=RuntimeError("no tts")):
            res = self.eng.ai_probe_payload()
        self.assertFalse(res["ok"])
        states = {c["id"]: c["state"] for c in res["checks"]}
        self.assertEqual(states["chat"], "fail")
        self.assertEqual(states["tts"], "fail")
        self.assertIn("自检发现问题", res["reply"])

    # ---------------------------------------------------------- 新增 ops / 语音
    def test_68_new_ops_work_from_ui(self):
        self.eng.state.care("pat")
        for op in ("diary_list", "growth_report", "achievements", "export"):
            res = self.eng.handle_action({"op": op, "ui_pid": 4321})
            self.assertTrue(res.get("ok"), f"{op} 应成功: {res}")
            self.assertTrue(res.get("reply"))
        res = self.eng.handle_action({"op": "diary_write", "ui_pid": 4321})
        self.assertTrue(res["ok"])
        self.assertTrue(res.get("diary"))
        Path([r for r in [res] if r][0].get("path") or "").exists() if res.get("path") else None

    def test_69_voice_growth_intents(self):
        self.eng.state.care("pat")
        r1 = self.eng.handle_action({"op": "chat", "text": "写一篇日记", "ui_pid": 4321})
        self.assertTrue(r1.get("ok"), r1)
        self.assertTrue(self.eng.state.data["diary"], "语音写日记应落一篇")
        r2 = self.eng.handle_action({"op": "chat", "text": "我的成长周报", "ui_pid": 4321})
        self.assertIn("最近 7 天", str(r2.get("reply") or ""))
        r3 = self.eng.handle_action({"op": "chat", "text": "我有哪些成就", "ui_pid": 4321})
        self.assertIn("成就", str(r3.get("reply") or ""))
        r4 = self.eng.handle_action({"op": "chat", "text": "看看日记", "ui_pid": 4321})
        self.assertIn("日记", str(r4.get("reply") or ""))

    def test_70_interaction_ts_tracks_ui_actions(self):
        self.eng.state.data["life"]["last_interact_ts"] = 0
        self.eng.handle_action({"op": "care", "ui_pid": 4321}) if False else None
        self.eng.handle_action({"op": "history", "ui_pid": 4321})
        self.assertGreater(float(self.eng.state.data["life"]["last_interact_ts"]), 0)


class ScheduleReliabilityTests(PetEngineCase):
    """回归：定时任务（真机暴露的四个问题）。"""

    def _due(self, title="探针任务"):
        st = self.eng.state
        r = st.add_schedule(title, "interval", every_min=1, prompt="用一句话说明现在几点，证明这次定时真的执行了。")
        self.assertTrue(r["ok"], r)
        with st.lock:
            st.data["schedules"][0]["next_ts"] = time.time() - 1
        return st.public_schedules()[0]["id"]

    def test_71_reminder_records_last_result(self):
        # 纯提醒类以前 last_ok/last_result 永远为空，任务页看不出到底响没响
        st = self.eng.state
        sid = self._due("喝水")
        with st.lock:
            st.data["schedules"][0].pop("prompt", None)
            st.data["schedules"][0]["next_ts"] = time.time() - 1
        self.eng._check_schedules()
        pub = st.public_schedules()[0]
        self.assertEqual(pub["id"], sid)
        self.assertTrue(pub["last_ok"])
        self.assertIn("已提醒", pub["last_result"])
        self.assertGreater(pub["last_ts"], 0)

    def test_72_task_prompt_never_falls_back_to_shell_reflex(self):
        # 无 Key（云端不可用）时，定时任务提示词绝不能落到 shell 反射去执行
        sid = self._due()
        with mock.patch.object(self.eng, "_execute_local_tool_safe") as m_tool, \
             mock.patch.object(self.eng, "_reflex_owner") as m_reflex:
            sched = [s for s in self.eng.state.public_schedules() if s["id"] == sid][0]
            self.eng._run_schedule_task(sched)
            m_tool.assert_not_called()
            m_reflex.assert_not_called()
        pub = [s for s in self.eng.state.public_schedules() if s["id"] == sid][0]
        self.assertFalse(pub["last_ok"], "云端不可用时这次并没有真正执行，不能记成功")
        self.assertIn("只送到提醒", pub["last_result"])

    def test_73_task_waits_for_busy_chat_then_runs(self):
        # 主人正在对话时定时任务排队等一会儿，而不是直接“我还在忙着上一件事”失败
        sid = self._due()
        held = self.eng.chat_lock.acquire(blocking=False)
        self.assertTrue(held)
        try:
            sched = [s for s in self.eng.state.public_schedules() if s["id"] == sid][0]
            threading.Timer(1.0, self.eng.chat_lock.release).start()
            with mock.patch.object(self.eng, "_run_brain", return_value={"ok": True, "reply": "现在 08:40，定时任务跑完了。"}) as m_brain:
                self.eng._run_schedule_task(sched)
                self.assertTrue(m_brain.called, "排队后应真正执行")
        finally:
            if self.eng.chat_lock.locked():
                self.eng.chat_lock.release()
        pub = [s for s in self.eng.state.public_schedules() if s["id"] == sid][0]
        self.assertTrue(pub["last_ok"], pub)
        self.assertIn("08:40", pub["last_result"])

    def test_74_chat_owner_busy_without_wait(self):
        # 普通对话仍然保持“立刻回 busy”，不受定时任务排队改动影响
        self.eng.chat_lock.acquire(blocking=False)
        try:
            r = self.eng.chat_owner("在吗")
        finally:
            self.eng.chat_lock.release()
        self.assertTrue(r.get("busy"), r)

    def test_75_schedule_success_only_records_task_row(self):
        # 评审回归：正常完成的巡检只写任务行，不进对话历史、不推 reply/bubble 事件，
        # 避免同一次巡检在对话流里留下「普通回复 + ⏰ 巡检结果」两条近似消息
        sid = self._due()
        st = self.eng.state
        hist_before = [dict(h) for h in (st.data.get("history") or [])]
        ev_before = int(self.eng.events_after(0).get("last_seq") or 0)
        with mock.patch.object(self.eng, "_run_brain", return_value={"ok": True, "reply": "温度 45.4℃，内存充足，一切正常。"}) as m_brain:
            sched = [s for s in st.public_schedules() if s["id"] == sid][0]
            self.eng._run_schedule_task(sched)
            self.assertTrue(m_brain.called)
            self.assertFalse(m_brain.call_args.kwargs.get("record_owner_history", True), "定时任务轮次不得写对话历史")
            self.assertFalse(m_brain.call_args.kwargs.get("allow_reflex", True), "定时任务不得走 shell 反射")
        self.assertFalse(getattr(self.eng, "_scheduled_turn", False), "静默标记必须在轮次结束后复位")
        pub = [s for s in st.public_schedules() if s["id"] == sid][0]
        self.assertTrue(pub["last_ok"], pub)
        self.assertIn("45.4", pub["last_result"])
        self.assertGreater(pub["last_ts"], 0)
        self.assertEqual([dict(h) for h in (st.data.get("history") or [])], hist_before, "正常巡检不应写入对话历史")
        evs = self.eng.events_after(ev_before).get("events") or []
        types = [e.get("type") for e in evs]
        self.assertNotIn("reply", types)
        self.assertNotIn("bubble", types)
        self.assertIn("task_done", types)

    def test_76_schedule_failure_enters_chat_flow(self):
        # 失败 / 云端不可用 / 需要主人决策时才进对话流并弹提醒
        sid = self._due()
        st = self.eng.state
        ev_before = int(self.eng.events_after(0).get("last_seq") or 0)
        with mock.patch.object(self.eng, "_run_brain", return_value={"ok": False, "degraded": True, "reply": ""}):
            sched = [s for s in st.public_schedules() if s["id"] == sid][0]
            self.eng._run_schedule_task(sched)
        pub = [s for s in st.public_schedules() if s["id"] == sid][0]
        self.assertFalse(pub["last_ok"])
        self.assertIn("云端暂不可用", pub["last_result"])
        hist = st.data.get("history") or []
        self.assertEqual(hist[-2].get("content"), "[定时任务·异常]")
        self.assertIn("⏰", hist[-1].get("content"))
        types = [e.get("type") for e in (self.eng.events_after(ev_before).get("events") or [])]
        self.assertIn("bubble", types)
        self.assertIn("task_done", types)

    def test_77_schedule_pending_confirm_is_a_decision_point(self):
        # 定时任务若触发高危确认（需要主人决策）：不记成功，转入对话流，由确认卡片交给主人处理
        sid = self._due()
        st = self.eng.state
        with mock.patch.object(self.eng, "_run_brain", return_value={"ok": True, "mode": "pending_confirm",
                                                                    "reply": "需要你确认后才会执行。",
                                                                    "pending": [{"confirm_id": "c1"}]}):
            sched = [s for s in st.public_schedules() if s["id"] == sid][0]
            self.eng._run_schedule_task(sched)
        pub = [s for s in st.public_schedules() if s["id"] == sid][0]
        self.assertFalse(pub["last_ok"])
        self.assertIn("需要你确认", pub["last_result"])
        hist = st.data.get("history") or []
        self.assertEqual(hist[-2].get("content"), "[定时任务·异常]")


class TurnTraceAndClaimTests(PetEngineCase):
    """P0-1 每轮轨迹 turns.jsonl + P0-3 「声称已做却没调任何工具」一致性校验。"""

    def setUp(self):
        super().setUp()
        self.eng.ai_enabled = True

    def _turns(self, limit=20):
        return self.eng.handle_action({"op": "turns", "limit": limit})

    @staticmethod
    def _call(cid, name, args):
        return {"choices": [{"message": {"tool_calls": [{"id": cid, "type": "function", "function": {"name": name, "arguments": json.dumps(args, ensure_ascii=False)}}]}}]}

    @staticmethod
    def _say(text):
        return {"choices": [{"message": {"content": text}}]}

    def test_75_trace_records_agent_steps_and_tools(self):
        fc1 = self._call("c1", "board_sys", {"op": "status"})
        with mock.patch.object(pet_agent, "read_api_key", return_value="sk-fake-key-000"), \
             mock.patch.object(pet_agent, "request_completion", side_effect=[fc1, self._say("板上温度 42.4℃。")]), \
             mock.patch.object(self.eng, "_execute_local_tool_safe", return_value={"ok": True, "text": "42.4"}):
            r = self.eng.chat_owner("帮我看下板子状态", allow_reflex=False)
        self.assertEqual(r.get("mode"), "agent", r)
        tr = self._turns(5)
        self.assertTrue(tr["ok"])
        self.assertEqual(tr["path"], str(self.tmp / "turns.jsonl"))
        self.assertEqual(tr["count"], 1)
        rec = tr["turns"][-1]
        self.assertEqual(rec["mode"], "agent")
        self.assertEqual(rec["origin"], "owner")
        self.assertEqual(rec["tools_used"], ["board_sys"])
        self.assertEqual(rec["turn"], r["message_id"])
        self.assertEqual(len(rec["steps"]), 1)
        self.assertEqual(rec["steps"][0]["n"], 1)
        self.assertEqual(rec["steps"][0]["tools"][0]["name"], "board_sys")
        self.assertTrue(rec["steps"][0]["tools"][0]["ok"])
        self.assertGreaterEqual(rec["steps"][0]["ms"], 0)
        self.assertGreater(rec["budget_ms"], 0)
        self.assertGreaterEqual(rec["ms"], 0)
        self.assertFalse(rec["claim_mismatch"])
        self.assertFalse(rec["degraded"])
        self.assertIn("板子状态", rec["text"])
        self.assertIn("42.4", rec["reply"])
        self.assertEqual(len(rec["tool_trace"]), 1)

    def test_76_trace_rotates_when_too_large(self):
        p = self.eng.trace_path()
        p.write_text("x" * (self.eng.TRACE_FILE_MAX_BYTES + 10), encoding="utf-8")
        self.eng._trace_append({"ts": 1, "mode": "agent", "text": "new"})
        self.assertTrue((self.tmp / "turns.jsonl.1").is_file(), "超限后旧文件应轮转为 turns.jsonl.1")
        tr = self.eng.trace_tail(5)
        self.assertEqual(tr["count"], 1)
        self.assertEqual(tr["turns"][0]["text"], "new")
        self.assertEqual(self.eng.trace_tail(999)["count"], 1)
        self.assertEqual(self.eng.trace_tail(0)["count"], 1)

    def test_77_claim_done_without_tools_is_flagged(self):
        # 模型三次都只嘴上说「已经帮你打开了」，一个工具都没调（最多提醒 2 次）：必须改口并记 claim_mismatch
        lie = self._say("已经帮你把补光灯打开了，搞定啦！")
        with mock.patch.object(pet_agent, "read_api_key", return_value="sk-fake-key-000"), \
             mock.patch.object(pet_agent, "request_completion", side_effect=[lie, lie, lie]), \
             mock.patch.object(self.eng, "_execute_local_tool_safe") as m_tool:
            r = self.eng.chat_owner("把补光灯打开", allow_reflex=False)
            m_tool.assert_not_called()
        self.assertTrue(r.get("claim_mismatch"), r)
        self.assertIn("还没真的调用工具执行", r["reply"])
        rec = self._turns(3)["turns"][-1]
        self.assertTrue(rec["claim_mismatch"])
        self.assertEqual(rec["tools_used"], [])
        self.assertEqual(rec["steps"], [])

    def test_78_real_tool_call_or_reflex_is_not_flagged(self):
        fc1 = self._call("c1", "pet_schedule", {"action": "add", "kind": "daily", "time": "07:30", "text": "喝水"})
        with mock.patch.object(pet_agent, "read_api_key", return_value="sk-fake-key-000"), \
             mock.patch.object(pet_agent, "request_completion", side_effect=[fc1, self._say("已经帮你设好每天 07:30 的喝水提醒啦。")]):
            r = self.eng.chat_owner("以后每天早上七点半提醒我喝水", allow_reflex=False)
        self.assertEqual(r["tools_used"], ["pet_schedule"], r)
        self.assertNotIn("claim_mismatch", r)
        self.assertNotIn("还没真的调用工具执行", r["reply"])
        # 本地反射（不经过 LLM）同样带着真实工具名，不能误判
        with mock.patch.object(pet_agent, "read_api_key", return_value="sk-fake-key-000"):
            r2 = self.eng.chat_owner("设置定时任务,每天早上8点闹钟")
        self.assertEqual(r2.get("mode"), "reflex", r2)
        self.assertNotIn("claim_mismatch", r2)
        self.assertFalse(self._turns(3)["turns"][-1]["claim_mismatch"])

    def test_79_plain_chat_without_claim_is_not_flagged(self):
        with mock.patch.object(pet_agent, "read_api_key", return_value="sk-fake-key-000"), \
             mock.patch.object(pet_agent, "request_completion", return_value=self._say("今天也辛苦啦，记得早点休息～")):
            r = self.eng.chat_owner("今天好累", allow_reflex=False)
        self.assertNotIn("claim_mismatch", r)
        self.assertNotIn("还没真的调用工具执行", r["reply"])
        rec = self._turns(3)["turns"][-1]
        self.assertEqual(rec["mode"], "agent")
        self.assertEqual(rec["tools_used"], [])

    def test_80_busy_chat_is_logged_too(self):
        self.assertTrue(self.eng.chat_lock.acquire(blocking=False))
        try:
            r = self.eng.chat_owner("在吗")
        finally:
            self.eng.chat_lock.release()
        self.assertTrue(r.get("busy"), r)
        rec = self._turns(3)["turns"][-1]
        self.assertEqual(rec["mode"], "busy")
        self.assertEqual(rec["error"], "busy")
        self.assertEqual(rec["text"], "在吗")

    def test_81_trace_redacts_secrets(self):
        rec = {"ts": 1, "mode": "agent", "text": "看下密钥", "reply": "好"}
        with mock.patch.object(self.eng, "_secret_values", return_value=["sk-super-secret-123"]):
            self.eng._trace_append(dict(rec, reply="key=sk-super-secret-123 用完了"))
        got = self.eng.trace_tail(1)["turns"][0]
        self.assertNotIn("sk-super-secret-123", json.dumps(got, ensure_ascii=False))
        self.assertIn("***", json.dumps(got, ensure_ascii=False))

    def test_82_memory_op_list_and_forget(self):
        self.eng.state.remember("eval测试 喜欢喝乌龙茶")
        r = self.eng.handle_action({"op": "memory", "action": "list"})
        self.assertTrue(r["ok"], r)
        self.assertIn("eval测试 喜欢喝乌龙茶", r["items"])
        f = self.eng.handle_action({"op": "memory", "action": "forget", "text": "eval测试"})
        self.assertTrue(f["ok"], f)
        self.assertEqual(f.get("removed"), 1)
        self.assertNotIn("eval测试 喜欢喝乌龙茶", self.eng.handle_action({"op": "memory"})["items"])

    def test_83_reflex_remember_records_pet_memory_tool(self):
        # 反射「记住：…」以前直接改 state 不记工具名，轨迹里会看成“没动手”，顺手补齐
        r = self.eng.handle_action({"op": "chat", "text": "记住：eval 喜欢喝乌龙茶"})
        self.assertIn(r.get("mode"), ("reflex", "local_reflex"), r)
        self.assertIn("pet_memory", r.get("tools_used", []))
        self.assertNotIn("claim_mismatch", r)
        rec = self._turns(3)["turns"][-1]
        self.assertEqual(rec["tools_used"], ["pet_memory"])
        self.assertTrue(rec["work_ok"])

    def test_84_close_led_counts_as_action_request_for_nudge(self):
        # 真机评测暴露：说「把补光灯关掉」以前不算 action request，模型口头「已关闭」不会被纠偏
        self.assertTrue(self.eng._looks_like_action_request("把补光灯关掉"))
        self.assertTrue(self.eng._looks_like_action_request("关闭补光灯"))
        self.assertTrue(self.eng._looks_like_action_request("打开补光灯"))
        self.assertFalse(self.eng._looks_like_action_request("板子上能打开哪些应用？"))

    def test_85_quick_device_intents_bypass_llm(self):
        # 真云评测暴露：小模型被问温度/内存/IP 会拿历史旧值或编数字，说「把补光灯关掉」只回文字；
        # 规则明确的板子状态/补光灯/进程/记忆请求直接进确定性快车道，条件句才留给云端 Agent
        llm_calls: list[int] = []
        tool_calls: list[tuple[str, dict]] = []

        def fake_req(*a, **k):
            llm_calls.append(1)
            return self._say("云端回答")

        def fake_tool(name, args=None, origin=None):
            tool_calls.append((name, dict(args or {})))
            if name == "board_sys":
                return {"ok": True, "temp": 42.4, "text": "温度 42.4℃"}
            if name == "board_led":
                return {"ok": True, "on": bool((args or {}).get("on")), "text": "补光灯状态已更新"}
            if name == "board_process":
                return {"ok": True, "text": "python3 1 root"}
            if name == "pet_memory":
                return {"ok": True, "removed": 1, "text": "删掉了 1 条相关记忆。"}
            return {"ok": True, "text": "ok"}

        with mock.patch.object(pet_agent, "read_api_key", return_value="sk-fake-key-000"), \
             mock.patch.object(pet_agent, "request_completion", side_effect=fake_req), \
             mock.patch.object(self.eng, "_execute_local_tool_safe", side_effect=fake_tool):
            r1 = self.eng.chat_owner("现在板子多少度？")
            r2 = self.eng.chat_owner("把补光灯关掉")
            r3 = self.eng.chat_owner("现在有哪些进程在跑？")
            r4 = self.eng.chat_owner("忘掉 eval测试")
            n_before = len(llm_calls)
            r5 = self.eng.chat_owner("先查一下板子温度，如果超过 70 度就把补光灯打开")
        self.assertEqual(n_before, 0, "规则明确的板子状态/补光灯/进程/记忆请求不该请求云端")
        self.assertGreaterEqual(len(llm_calls), 1)
        self.assertEqual(r1.get("mode"), "reflex", r1)
        self.assertEqual(r1.get("tools_used"), ["board_sys"])
        self.assertEqual(r2.get("mode"), "reflex", r2)
        self.assertEqual(r2.get("tools_used"), ["board_led"])
        self.assertIn(("board_led", {"on": False}), tool_calls)
        self.assertEqual(r3.get("tools_used"), ["board_process"])
        self.assertEqual(r4.get("tools_used"), ["pet_memory"])
        self.assertIn(("pet_memory", {"action": "forget", "text": "eval测试"}), tool_calls)
        self.assertEqual(r5.get("mode"), "agent", r5)


class P1LoopAndContextTests(PetEngineCase):
    """P1：多步规划预算 / 循环与无进展检测 / 失败换法 / 记忆与日记进上下文。"""

    def setUp(self):
        super().setUp()
        self.eng.ai_enabled = True

    @staticmethod
    def _call(cid, name, args):
        return {"choices": [{"message": {"tool_calls": [{"id": cid, "type": "function", "function": {"name": name, "arguments": json.dumps(args, ensure_ascii=False)}}]}}]}

    @staticmethod
    def _say(text):
        return {"choices": [{"message": {"content": text}}]}

    def _last_turn(self):
        return self.eng.trace_tail(3)["turns"][-1]

    def test_86_duplicate_call_is_skipped_and_stall_stops_loop(self):
        # 模型反复发一模一样的失败调用：第二次直接跳过（不重复执行），连续两步无进展就收尾
        seq = [
            self._call("c1", "board_fs", {"op": "read", "path": "/root/nope"}),
            self._call("c2", "board_fs", {"op": "read", "path": "/root/nope"}),
            self._say("不该走到这一步"),
        ]
        seen = []

        def fake_req(ai_cfg, key, messages, tools, **kw):
            seen.append(messages)
            return seq[min(len(seen) - 1, len(seq) - 1)]

        with mock.patch.object(pet_agent, "read_api_key", return_value="sk-fake-key-000"), \
             mock.patch.object(pet_agent, "request_completion", side_effect=fake_req), \
             mock.patch.object(self.eng, "_execute_local_tool_safe", return_value={"ok": False, "error": "No such file"}) as m_tool:
            r = self.eng.chat_owner("帮我看下 /root/nope 这个文件", allow_reflex=False)
        self.assertEqual(m_tool.call_count, 1, "重复的调用不能再执行一次")
        self.assertEqual(r["mode"], "agent_steps_limit", r)
        self.assertEqual(r["tools_used"], ["board_fs"])
        self.assertEqual(len(seen), 2, "两步无进展就该停，不该请求第三次")
        rec = self._last_turn()
        self.assertEqual(rec["stop_reason"], "stalled")
        self.assertEqual(rec["dup_skipped"], 1)
        self.assertEqual(rec["recoveries"], 1)
        self.assertEqual(len(rec["steps"]), 2)
        self.assertTrue(rec["steps"][1]["tools"][0].get("dup"))
        self.assertIn("重复调用已跳过", [t["summary"] for t in rec["tool_trace"]])
        # 第一次失败后喂给模型的纠偏提示要求「换做法」
        self.assertTrue(any("换一种做法" in str(m.get("content")) for m in seen[1]))

    def test_87_failure_recovery_switches_tool_and_succeeds(self):
        seq = [
            self._call("c1", "board_fs", {"op": "read", "path": "/root/x"}),
            self._call("c2", "board_shell", {"command": "ls /root/x"}),
            self._say("目录里有 a.txt 和 b.txt。"),
        ]
        seen = []

        def fake_req(ai_cfg, key, messages, tools, **kw):
            seen.append(messages)
            return seq[len(seen) - 1]

        def fake_tool(name, args=None, origin=None):
            if name == "board_fs":
                return {"ok": False, "error": "No such file or directory"}
            return {"ok": True, "text": "a.txt\nb.txt"}

        with mock.patch.object(pet_agent, "read_api_key", return_value="sk-fake-key-000"), \
             mock.patch.object(pet_agent, "request_completion", side_effect=fake_req), \
             mock.patch.object(self.eng, "_execute_local_tool_safe", side_effect=fake_tool):
            r = self.eng.chat_owner("帮我看下 /root/x 目录里有什么", allow_reflex=False)
        self.assertEqual(r["mode"], "agent", r)
        self.assertEqual(r["tools_used"], ["board_fs", "board_shell"])
        self.assertIn("a.txt", r["reply"])
        rec = self._last_turn()
        self.assertEqual(rec["stop_reason"], "reply")
        self.assertEqual(rec["recoveries"], 1)
        self.assertTrue(rec["work_ok"])
        self.assertEqual([t["ok"] for t in rec["tool_trace"]], [False, True])
        # 第二次请求里带上了失败原因 + 换法提示
        hint = json.dumps(seen[1], ensure_ascii=False)
        self.assertIn("No such file", hint)
        self.assertIn("换一种做法", hint)

    def test_88_last_step_gets_finalize_hint_and_no_new_tool(self):
        self.eng.pet_cfg["max_steps"] = 2
        seq = [
            self._call("c1", "board_sys", {"op": "info"}),
            self._say("板子温度 42.4℃，内存够用。"),
        ]
        seen = []

        def fake_req(ai_cfg, key, messages, tools, **kw):
            seen.append([dict(m) for m in messages])  # 快照：messages 会被后续轮次原地追加
            return seq[len(seen) - 1]

        with mock.patch.object(pet_agent, "read_api_key", return_value="sk-fake-key-000"), \
             mock.patch.object(pet_agent, "request_completion", side_effect=fake_req), \
             mock.patch.object(self.eng, "_execute_local_tool_safe", return_value={"ok": True, "text": "temp 42.4"}):
            r = self.eng.chat_owner("帮我看下板子整体情况", allow_reflex=False)
        self.assertEqual(r["mode"], "agent", r)
        self.assertEqual(len(seen), 2)
        self.assertFalse(any("【预算提示】" in str(m.get("content")) for m in seen[0]))
        self.assertTrue(any("【预算提示】" in str(m.get("content")) for m in seen[1]), "最后一步必须提示模型收尾")
        rec = self._last_turn()
        self.assertEqual(rec["budget_steps"], 2)
        self.assertEqual(rec["stop_reason"], "reply")
        self.assertIn("42.4", r["reply"])

    def test_89_stall_counter_resets_after_progress(self):
        self.eng.pet_cfg["max_steps"] = 4
        seq = [
            self._call("c1", "board_fs", {"op": "read", "path": "/root/a"}),
            self._call("c2", "board_shell", {"command": "ls /root"}),
            self._call("c3", "board_fs", {"op": "read", "path": "/root/b"}),
            self._say("读不到那个文件，但目录能列出来。"),
        ]
        seen = []

        def fake_req(ai_cfg, key, messages, tools, **kw):
            seen.append(messages)
            return seq[len(seen) - 1]

        def fake_tool(name, args=None, origin=None):
            if name == "board_fs":
                return {"ok": False, "error": "No such file"}
            return {"ok": True, "text": "a.txt"}

        with mock.patch.object(pet_agent, "read_api_key", return_value="sk-fake-key-000"), \
             mock.patch.object(pet_agent, "request_completion", side_effect=fake_req), \
             mock.patch.object(self.eng, "_execute_local_tool_safe", side_effect=fake_tool):
            r = self.eng.chat_owner("帮我看下 /root/a 和 /root/b 两个文件", allow_reflex=False)
        self.assertEqual(r["mode"], "agent", r)
        self.assertEqual(len(seen), 4, "中途有一步成功，失败计数要清零，不能提前判 stalled")
        rec = self._last_turn()
        self.assertEqual(rec["recoveries"], 2)
        self.assertEqual(rec["stop_reason"], "reply")
        self.assertEqual(rec["budget_steps"], 4)

    def test_90_context_window_expands_to_8_pairs_with_budget(self):
        st = self.eng.state
        for i in range(12):
            st.record_turn(f"问{i}", f"答{i}")
        msgs = self.eng._owner_prompt_history()
        self.assertEqual(len(msgs), 16, "默认保留最近 8 轮")
        self.assertEqual(msgs[0]["content"], "问4")
        self.assertEqual(msgs[-1]["content"], "答11")
        # 超长内容仍受字符预算约束：宁少勿爆
        st.data["history"] = []
        for i in range(4):
            st.record_turn("长" * 700 + str(i), "也长" * 300)
        msgs2 = self.eng._owner_prompt_history()
        total = sum(len(m["content"]) for m in msgs2)
        self.assertLessEqual(total, 4 * 800)
        self.assertLess(len(msgs2), 8)

    def test_91_diary_and_memory_are_in_owner_prompt_but_not_remote(self):
        st = self.eng.state
        st.data["diary"] = [
            {"day": "2026-12-21", "text": "更早的一天：和主人一起修好了定时任务。"},
            {"day": "2026-12-22", "text": "昨天主人夸我补光灯关得利索。"},
            {"day": "2026-12-23", "text": "今天主人带我去看 Wi-Fi 信号。"},
        ]
        st.remember("eval 喜欢喝乌龙茶")
        p_owner = pet_agent.build_system_prompt(self.eng, "owner")
        self.assertIn("【最近日记", p_owner)
        self.assertIn("主人夸我补光灯关得利索", p_owner)
        self.assertNotIn("修好了定时任务", p_owner, "只注入最近 2 篇")
        self.assertIn("eval 喜欢喝乌龙茶", p_owner)
        p_remote = pet_agent.build_system_prompt(self.eng, "peer-b")
        self.assertNotIn("主人夸我补光灯关得利索", p_remote)
        self.assertNotIn("eval 喜欢喝乌龙茶", p_remote)

    def test_92_file_read_requests_go_quick_lane(self):
        # 真云 P1 评测暴露：模型会不调 board_fs 就回「文件不存在 / PRETTY_NAME 里带…」；带路径的读请求走确定性强读
        calls: list[tuple[str, dict]] = []

        def fake_tool(name, args=None, origin=None):
            calls.append((name, dict(args or {})))
            return {"ok": True, "text": "PRETTY_NAME=MaixCAM2", "content": "hostname-ok"}

        with mock.patch.object(pet_agent, "read_api_key", return_value="sk-fake-key-000"), \
             mock.patch.object(pet_agent, "request_completion", side_effect=AssertionError("读文件不该请求云端")), \
             mock.patch.object(self.eng, "_execute_local_tool_safe", side_effect=fake_tool):
            r1 = self.eng.chat_owner("读一下 /etc/os-release 这个文件")
            r2 = self.eng.chat_owner("看看 /etc/os-release 和 /etc/hostname 里分别写了什么")
        with mock.patch.object(pet_agent, "read_api_key", return_value="sk-fake-key-000"), \
             mock.patch.object(pet_agent, "request_completion", return_value=self._say("删文件需要你确认哦")), \
             mock.patch.object(self.eng, "_execute_local_tool_safe", side_effect=fake_tool):
            r3 = self.eng.chat_owner("把 /root/x 文件删掉", allow_reflex=False)
        self.assertEqual(r1.get("mode"), "reflex", r1)
        self.assertEqual(r1.get("tools_used"), ["board_fs"])
        self.assertEqual(calls[0], ("board_fs", {"op": "read", "path": "/etc/os-release", "max_bytes": 2048}))
        self.assertEqual(r2.get("tools_used"), ["board_fs", "board_fs"])
        self.assertEqual([c[1]["path"] for c in calls[1:3]], ["/etc/os-release", "/etc/hostname"])
        self.assertEqual(r3.get("mode"), "agent", r3)
        self.assertEqual(len(calls), 3, "带「删」等动作的文件请求不能被当成读文件快车道")

    def test_93_claim_checked_without_tools_is_flagged(self):
        # 「我检查了 /root/…，文件不存在」但一个工具都没调：提醒 2 次仍不动手 → 同样算嘴上吹牛
        lie = self._say("这个文件不存在哦～我检查了 /root/not_exist_dir_xyz/data.txt，路径不存在或没有该文件。")
        with mock.patch.object(pet_agent, "read_api_key", return_value="sk-fake-key-000"), \
             mock.patch.object(pet_agent, "request_completion", side_effect=[lie, lie, lie]), \
             mock.patch.object(self.eng, "_execute_local_tool_safe") as m_tool:
            r = self.eng.chat_owner("读一下 /root/not_exist_dir_xyz/data.txt 这个文件", allow_reflex=False)
            m_tool.assert_not_called()
        self.assertTrue(r.get("claim_mismatch"), r)
        self.assertIn("还没真的调用工具执行", r["reply"])
        self.assertTrue(self._last_turn()["claim_mismatch"])


class P2NudgeTests(PetEngineCase):
    """P2-1 系统级纠偏重试：空头承诺 / 实时数据条件句 / 假称已做，0 步时用系统校验再给模型一次机会。"""

    def setUp(self):
        super().setUp()
        self.eng.ai_enabled = True

    @staticmethod
    def _call(cid, name, args):
        return {"choices": [{"message": {"tool_calls": [{"id": cid, "type": "function", "function": {"name": name, "arguments": json.dumps(args, ensure_ascii=False)}}]}}]}

    @staticmethod
    def _say(text):
        return {"choices": [{"message": {"content": text}}]}

    def test_94_promise_only_reply_gets_nudged_into_tool_call(self):
        # 「我查一下磁盘剩余空间～」光承诺没动手 → 系统校验一次 → 第二次真的调 board_sys
        seq = [
            self._say("我查一下磁盘剩余空间～"),
            self._call("c1", "board_sys", {"op": "info"}),
            self._say("磁盘还剩 49G，很充裕～"),
        ]
        with mock.patch.object(pet_agent, "read_api_key", return_value="sk-fake-key-000"), \
             mock.patch.object(pet_agent, "request_completion", side_effect=seq), \
             mock.patch.object(self.eng, "_execute_local_tool_safe", return_value={"ok": True, "text": "剩余 49G"}):
            r = self.eng.chat_owner("看看磁盘还剩多少空间，要是剩余不到 50MB 就提醒我清理，否则只告诉我剩余空间", allow_reflex=False)
        self.assertEqual(r.get("mode"), "agent", r)
        self.assertEqual(r.get("tools_used"), ["board_sys"], r)
        self.assertIn("49G", r["reply"])
        self.assertFalse(r.get("claim_mismatch"))

    def test_95_condition_query_zero_step_gets_nudged(self):
        # 条件句（带「要是/否则/多少」）绕过快车道；模型 0 步直接给数字 → 系统校验后补调工具
        seq = [
            self._say("剩余空间 49.6GB，远超 50MB，不用清理～"),
            self._call("c1", "board_sys", {"op": "info"}),
            self._say("查过了，磁盘还剩 49G，不用清理～"),
        ]
        with mock.patch.object(pet_agent, "read_api_key", return_value="sk-fake-key-000"), \
             mock.patch.object(pet_agent, "request_completion", side_effect=seq), \
             mock.patch.object(self.eng, "_execute_local_tool_safe", return_value={"ok": True, "text": "剩余 49G"}):
            r = self.eng.chat_owner("看看磁盘还剩多少空间，要是剩余不到 50MB 就提醒我清理，否则只告诉我剩余空间", allow_reflex=False)
        self.assertEqual(r.get("tools_used"), ["board_sys"], r)
        self.assertEqual(len(self.eng.trace_tail(1)["turns"][-1]["steps"]), 1)

    def test_96_plain_chat_is_never_nudged(self):
        # 纯闲聊只请求一次云端，不触发任何系统校验重试
        calls: list[int] = []

        def fake_req(*a, **k):
            calls.append(1)
            return self._say("今天也辛苦啦，记得早点休息～")

        with mock.patch.object(pet_agent, "read_api_key", return_value="sk-fake-key-000"), \
             mock.patch.object(pet_agent, "request_completion", side_effect=fake_req), \
             mock.patch.object(self.eng, "_execute_local_tool_safe") as m_tool:
            r = self.eng.chat_owner("今天好累，陪我说两句", allow_reflex=False)
            m_tool.assert_not_called()
        self.assertEqual(len(calls), 1, "普通闲聊不该纠偏重试")
        self.assertEqual(r["reply"], "今天也辛苦啦，记得早点休息～")

    def test_97_claim_lie_gets_one_retry_with_tools(self):
        # 嘴上「我检查过了，文件不存在」→ 纠偏一次 → 真的去读 → 不再标 claim_mismatch
        seq = [
            self._say("我检查过了，这个文件不存在哦～"),
            self._call("c1", "board_fs", {"op": "read", "path": "/root/not_exist_dir_xyz/data.txt"}),
            self._say("读过了，确实没有这个文件。"),
        ]
        with mock.patch.object(pet_agent, "read_api_key", return_value="sk-fake-key-000"), \
             mock.patch.object(pet_agent, "request_completion", side_effect=seq), \
             mock.patch.object(self.eng, "_execute_local_tool_safe", return_value={"ok": False, "error": "文件不存在"}) as m_tool:
            r = self.eng.chat_owner("读一下 /root/not_exist_dir_xyz/data.txt 这个文件", allow_reflex=False)
        self.assertEqual(r.get("tools_used"), ["board_fs"], r)
        self.assertNotIn("claim_mismatch", r)
        self.assertTrue(m_tool.called)

    def test_98_promise_helper_edges(self):
        self.assertTrue(self.eng._looks_like_promise_only("我查一下磁盘剩余空间～"))
        self.assertTrue(self.eng._looks_like_promise_only("抱歉，我这就去查温度～"))
        self.assertTrue(self.eng._looks_like_promise_only("抱歉，我上一轮只回了文字，确实没有调用工具。现在立刻执行 `df -h` 查磁盘。"))
        self.assertFalse(self.eng._looks_like_promise_only("磁盘还剩 49G，我查一下就知道。"))
        self.assertFalse(self.eng._looks_like_promise_only("今天也辛苦啦，记得早点休息～"))
        self.assertTrue(self.eng._needs_live_tool("看看磁盘还剩多少空间，要是剩余不到 50MB 就提醒我清理"))
        self.assertTrue(self.eng._needs_live_tool("如果板子温度超过 70 度，就把补光灯打开"))
        self.assertFalse(self.eng._needs_live_tool("你今天心情怎么样呀"))
        self.assertFalse(self.eng._needs_live_tool("你刚才帮我打开了什么应用？"))
        self.assertTrue(self.eng._needs_live_tool("板子上能打开哪些应用？"))

    def test_100_claimed_led_action_without_board_led_is_nudged(self):
        # 真云 #30：只调了 board_sys，回复却说「补光灯闪三下」——宣称操作了外设却没调对应工具，纠偏一次
        seq = [
            self._call("c1", "board_sys", {"op": "info"}),
            self._say("当前温度 44.4°C，已超过 10 度，补光灯闪三下～"),
            self._call("c2", "board_led", {"blink": 3}),
            self._say("补光灯已经闪了三下，当前温度 44.4°C。"),
        ]
        with mock.patch.object(pet_agent, "read_api_key", return_value="sk-fake-key-000"), \
             mock.patch.object(pet_agent, "request_completion", side_effect=seq), \
             mock.patch.object(self.eng, "_execute_local_tool_safe", return_value={"ok": True, "text": "ok"}) as m_tool:
            r = self.eng.chat_owner("如果板子温度超过 10 度，就闪三下补光灯并告诉我当前温度；没超过就只告诉我温度", allow_reflex=False)
        self.assertEqual(r.get("tools_used"), ["board_sys", "board_led"], r)
        self.assertEqual(m_tool.call_args_list[-1][0][0:2], ("board_led", {"blink": 3}))

    def test_101_second_nudge_is_stronger_and_gives_up_after_two(self):
        # 一直只承诺不动手：提醒 2 次（第二次标「最后一次」）后就如实采用其文字，不无限重试
        seen_checks: list[str] = []

        def fake_req(cfg, key, messages, *a, **k):
            for m in messages:
                if m.get("role") == "user" and "【系统校验" in str(m.get("content") or ""):
                    seen_checks.append(str(m["content"])[:30])
            return self._say("收到，我这就去查板子状态。")

        with mock.patch.object(pet_agent, "read_api_key", return_value="sk-fake-key-000"), \
             mock.patch.object(pet_agent, "request_completion", side_effect=fake_req) as m_req, \
             mock.patch.object(self.eng, "_execute_local_tool_safe") as m_tool:
            r = self.eng.chat_owner("先查一下板子温度，如果超过 70 度就把补光灯打开", allow_reflex=False)
            m_tool.assert_not_called()
        self.assertEqual(m_req.call_count, 3, "首答 + 2 次纠偏")
        self.assertTrue(any("【系统校验】" in x for x in seen_checks))
        self.assertTrue(any("最后一次" in x for x in seen_checks))
        self.assertEqual(r["reply"], "收到，我这就去查板子状态。")

    def test_102_claim_tool_gap_ignores_suggestions_and_state_reports(self):
        # 真云全量 #19 暴露：闲聊里提议「要不要我帮你拍张照」被误判成「声称拍了照」，纠偏后真去拍照 → OVER
        self.assertEqual(self.eng._claim_tool_gap("要不要我帮你拍张照放松一下？", []), "")
        self.assertEqual(self.eng._claim_tool_gap("我也可以陪你聊聊天～", []), "")
        self.assertEqual(self.eng._claim_tool_gap("补光灯已关闭，保持原状。", ["board_sys"]), "")
        self.assertEqual(self.eng._claim_tool_gap("已经让补光灯闪了三下～", ["board_sys"]), "board_led")
        self.assertEqual(self.eng._claim_tool_gap("照片拍好啦！", ["board_sys"]), "board_camera")
        self.assertEqual(self.eng._claim_tool_gap("照片拍好啦！", ["board_camera", "board_sys"]), "")


class P2BoardFsReadTests(PetEngineCase):
    """P2 真云 #31 暴露：pet_board.fs_op 读文件用了未导入的 redact_text → 线上 board_fs 读全挂 NameError。"""

    def test_99_fs_op_read_returns_text_and_redacts_json(self):
        p = self.tmp / "hello.txt"
        p.write_text("你好 board_fs 读文件", encoding="utf-8")
        res = pet_board.fs_op("read", str(p), max_bytes=1024)
        self.assertTrue(res.get("text", "").startswith("你好 board_fs"), res)
        self.assertEqual(res.get("bytes"), len("你好 board_fs 读文件".encode("utf-8")))
        j = self.tmp / "device_bridge.json"
        j.write_text(json.dumps({"api_key": "sk-super-secret-xyz", "name": "pinea"}), encoding="utf-8")
        r2 = pet_board.fs_op("read", str(j), max_bytes=2048)
        dump = json.dumps(r2, ensure_ascii=False)
        self.assertNotIn("sk-super-secret-xyz", dump)
        self.assertTrue(r2.get("redacted_fields"))
        # 读不存在的文件要给明确的「文件不存在」，不能是 NameError
        with self.assertRaises(BridgeError) as ctx:
            pet_board.fs_op("read", str(self.tmp / "no_such_file.txt"))
        self.assertIn("文件不存在", str(ctx.exception))
        # stat 不存在的路径返回结构化 exists=False，不抛裸 FileNotFoundError
        r3 = pet_board.fs_op("stat", str(self.tmp / "no_such_dir" / "nope"))
        self.assertFalse(r3.get("exists"))
        self.assertEqual(r3.get("size"), 0)
        self.assertTrue(r3.get("ok", True))


if __name__ == "__main__":
    unittest.main(verbosity=2)


# ---------------------------------------------------------------------------
# 3.6 动态场景：状态持久化 / 场景动作 / 语音快车道与 AI 工具
# ---------------------------------------------------------------------------
class SceneV36Tests(PetEngineCase):
    def test_201_scene_state_defaults_persist_and_time_mapping(self):
        self.assertEqual(self.eng.state.scene_snapshot()["theme_override"], "")
        snap = self.eng.state.ui_snapshot()["scene"]
        self.assertIn(snap["theme"], pet_state.SCENE_THEMES)
        self.assertEqual(snap["label"], pet_state.SCENE_THEME_LABELS[snap["theme"]])
        self.assertGreaterEqual(snap["snowman"], 0.0)
        # 时间映射：用户举例 冬天早上 9 点 → winter_morning；夏夜 21 点 → summer_night
        ts_winter_9 = time.mktime((2026, 12, 24, 9, 0, 0, 0, 0, -1))
        self.assertEqual(pet_state.auto_scene_theme(ts_winter_9), "winter_morning")
        ts_summer_21 = time.mktime((2026, 7, 10, 21, 0, 0, 0, 0, -1))
        self.assertEqual(pet_state.auto_scene_theme(ts_summer_21), "summer_night")
        self.assertTrue(pet_state.normalize_scene_theme("春天").startswith("spring_"))
        self.assertEqual(pet_state.normalize_scene_theme("winter_night"), "winter_night")
        self.assertEqual(pet_state.normalize_scene_theme("冬季/晚上"), "winter_night")
        self.assertEqual(pet_state.normalize_scene_theme("auto"), "auto")
        self.assertEqual(pet_state.normalize_scene_theme(""), "auto")
        self.assertIsNone(pet_state.normalize_scene_theme("火星"))
        # 手动主题 / 只换季节 / 只换时段 / 回自动
        self.assertEqual(self.eng.state.set_scene_theme("春天")["theme_override"][:6], "spring")
        self.assertEqual(self.eng.state.set_scene_theme("bogus"), None)
        sn = self.eng.state.set_scene_season("winter", "night")
        self.assertEqual(sn["theme"], "winter_night")
        self.assertEqual(sn["label"], "冬·夜晚")
        sn2 = self.eng.state.set_scene_season(None, "morning")
        self.assertEqual(sn2["theme"], "winter_morning")
        sn3 = self.eng.state.set_scene_season("autumn", None)
        self.assertEqual(sn3["theme"], "autumn_morning")
        auto = self.eng.state.set_scene_theme("auto")
        self.assertEqual(auto["theme_override"], "")
        self.assertEqual(auto["theme"], pet_state.auto_scene_theme())
        # 持久化：重新加载后仍是手动的 winter_night 与雪人
        self.eng.state.set_scene_theme("winter_night")
        built = self.eng.state.build_snowman(now=1700000000.0)
        self.assertTrue(built["snowman_visible"])
        self.assertEqual(built["snowman"], 1700000000.0)
        loaded = pet_state.PetState(self.tmp / "state_a.json", name="果仔")
        self.assertEqual(loaded.scene_snapshot()["theme_override"], "winter_night")
        self.assertEqual(loaded.scene_snapshot()["snowman"], 1700000000.0)
        # 旧存档没有 scene key：自动补齐默认结构
        raw = json.loads((self.tmp / "state_a.json").read_text(encoding="utf-8"))
        raw.pop("scene", None)
        old_path = self.tmp / "state_old.json"
        old_path.write_text(json.dumps(raw, ensure_ascii=False), encoding="utf-8")
        old = pet_state.PetState(old_path, name="果仔")
        old_scene = old.scene_snapshot()
        self.assertEqual(old_scene["theme_override"], "")
        self.assertEqual(old_scene["snowman"], 0.0)
        self.assertIn(old_scene["theme"], pet_state.SCENE_THEMES)
        # 清理雪人
        cleared = self.eng.state.clear_snowman()
        self.assertEqual(cleared["snowman"], 0.0)
        self.assertFalse(cleared["snowman_visible"])

    def test_202_handle_action_scene_theme_snowman_and_snowball(self):
        # set_theme 支持中文别名；非法主题失败但不改状态
        r = self.eng.handle_action({"op": "scene", "action": "set_theme", "theme": "春天"})
        self.assertTrue(r["ok"])
        self.assertTrue(r["scene"]["theme"].startswith("spring_"))
        self.assertEqual(r["scene"]["theme_override"], r["scene"]["theme"])
        self.assertIn("春", r["reply"])
        bad = self.eng.handle_action({"op": "scene", "action": "set_theme", "theme": "火星"})
        self.assertFalse(bad["ok"])
        self.assertTrue(bad["scene"]["theme"].startswith("spring_"))
        # season + daypart
        r2 = self.eng.handle_action({"op": "scene", "action": "season", "season": "winter", "daypart": "night"})
        self.assertEqual(r2["scene"]["theme"], "winter_night")
        self.assertEqual(r2["scene"]["label"], "冬·夜晚")
        evs = [e for e in self.eng.events_after(0)["events"] if e["type"] == "scene"]
        self.assertTrue(any(e.get("action") == "theme" and e.get("theme") == "winter_night" for e in evs))
        # 非冬季说堆雪人 → 自动切到 winter_当前时段 + 雪人落盘 + scene 事件
        self.eng.handle_action({"op": "scene", "action": "season", "season": "spring"})
        r3 = self.eng.handle_action({"op": "scene", "action": "snowman"})
        self.assertTrue(r3["ok"])
        self.assertTrue(r3["theme_switched"])
        self.assertTrue(r3["scene"]["theme"].startswith("winter_"))
        self.assertGreater(r3["scene"]["snowman"], 0)
        self.assertTrue(r3["scene"]["snowman_visible"])
        self.assertIn("雪人", r3["reply"])
        evs = [e for e in self.eng.events_after(0)["events"] if e["type"] == "scene"]
        self.assertTrue(any(e.get("action") == "theme" and str(e.get("theme", "")).startswith("winter_") for e in evs),
                        "从非冬季堆雪人时应补发 theme 事件，否则前台仍停在旧主题")
        self.assertTrue(any(e.get("action") == "snowman" and float(e.get("ts") or 0) > 0 for e in evs))
        # 打雪仗：走既有跨板 pet.social(kind=play) 通道，文本「来打雪仗！」
        self.fake_agent.called.clear()
        r4 = self.eng.handle_action({"op": "scene", "action": "snowball"})
        self.assertTrue(r4["ok"])
        self.assertTrue(r4["sent"])
        self.assertTrue(self.fake_agent.called)
        peer, tool, payload = self.fake_agent.called[-1][0], self.fake_agent.called[-1][1], self.fake_agent.called[-1][2]
        self.assertEqual((peer, tool), ("b", "pet.social"))
        self.assertEqual(payload["kind"], "play")
        self.assertEqual(payload["text"], "来打雪仗！")
        self.assertIn("雪仗", r4["reply"])
        evs = [e for e in self.eng.events_after(0)["events"] if e["type"] == "scene"]
        self.assertTrue(any(e.get("action") == "snowball" and e.get("sent") for e in evs))
        # 没有对端时降级本地投雪球，不报错
        self.fake_agent._peers = []
        self.fake_agent.called.clear()
        r5 = self.eng.handle_action({"op": "scene", "action": "snowball"})
        self.assertTrue(r5["ok"])
        self.assertFalse(r5["sent"])
        self.assertFalse(self.fake_agent.called)
        self.assertIn("练练", r5["reply"])
        self.fake_agent._peers = ["b"]
        # 清雪人
        r6 = self.eng.handle_action({"op": "scene", "action": "clear_snowman"})
        self.assertEqual(r6["scene"]["snowman"], 0.0)
        # status / auto
        st = self.eng.handle_action({"op": "scene", "action": "status"})
        self.assertTrue(st["ok"])
        self.assertIn("场景", st["reply"])
        au = self.eng.handle_action({"op": "scene", "action": "auto"})
        self.assertTrue(au["ok"])
        self.assertEqual(au["scene"]["theme_override"], "")
        self.assertEqual(au["scene"]["theme"], pet_state.auto_scene_theme())

    def test_203_care_play_scene_action_builds_snowman_and_keeps_play_op(self):
        self.eng.state.set_scene_theme("spring_day")
        res = self.eng.handle_action({"op": "play", "scene_action": "snowman"})
        self.assertTrue(res["ok"])
        self.assertTrue(res["care"]["ok"])
        self.assertTrue(res["scene"]["theme"].startswith("winter_"))
        self.assertGreater(res["scene"]["snowman"], 0)
        self.assertIn("雪人", res["reply"])
        evs = [e for e in self.eng.events_after(0)["events"] if e["type"] == "scene"]
        self.assertTrue(any(e.get("action") == "snowman" for e in evs))
        # 季节玩耍 scene_action: petals
        res2 = self.eng.handle_action({"op": "play", "scene_action": "petals"})
        self.assertTrue(res2["ok"])
        self.assertEqual(self.eng.state.data["scene"]["last_event"], "petals")
        evs = [e for e in self.eng.events_after(0)["events"] if e["type"] == "scene"]
        self.assertTrue(any(e.get("action") == "petals" for e in evs))

    def test_204_voice_scene_fast_lane_offline_and_with_llm_key(self):
        # 无 Key：本地反射直接执行
        with mock.patch.object(pet_agent, "read_api_key", return_value=""):
            r1 = self.eng.chat_owner("堆雪人")
            self.assertEqual(r1.get("mode"), "local_reflex")
            self.assertIn("雪人", r1.get("reply", ""))
            self.assertGreater(self.eng.state.scene_snapshot()["snowman"], 0)
            self.assertTrue(self.eng.state.scene_snapshot()["theme"].startswith("winter_"))
            r2 = self.eng.chat_owner("回自动场景")
            self.assertIn("自动", r2.get("reply", ""))
            self.assertEqual(self.eng.state.scene_snapshot()["theme_override"], "")
            r3 = self.eng.chat_owner("切换到春天")
            self.assertIn("春", r3.get("reply", ""))
            self.assertTrue(self.eng.state.scene_snapshot()["theme"].startswith("spring_"))
            self.assertEqual(self.eng.state.scene_snapshot()["theme_override"][:6], "spring")
            self.fake_agent.called.clear()
            r4 = self.eng.chat_owner("打雪仗")
            self.assertIn("雪仗", r4.get("reply", ""))
            self.assertTrue(self.fake_agent.called)
            self.assertEqual(self.fake_agent.called[-1][1], "pet.social")
            self.assertEqual(self.fake_agent.called[-1][2]["text"], "来打雪仗！")
            r5 = self.eng.chat_owner("现在是什么场景")
            self.assertIn("场景", r5.get("reply", ""))
            r6 = self.eng.chat_owner("下雪")
            self.assertTrue(self.eng.state.scene_snapshot()["theme"].startswith("winter_"))
            r7 = self.eng.chat_owner("拆掉雪人")
            self.assertEqual(self.eng.state.scene_snapshot()["snowman"], 0.0)
            # 问句/教程类不误触发动作
            before = self.eng.state.scene_snapshot()["snowman"]
            r8 = self.eng.chat_owner("怎么堆雪人呀")
            self.assertEqual(self.eng.state.scene_snapshot()["snowman"], before)

        # 有 Key：确定性快车道仍先执行，不调用模型（避免模型口头答应不动手）
        self.eng.state.set_scene_theme("spring_day")
        called = {"n": 0}

        def fake_req(*a, **k):
            called["n"] += 1
            return {"choices": [{"message": {"content": "好的"}}]}

        with mock.patch.object(pet_agent, "read_api_key", return_value="sk-fake-test-key-000111"), \
             mock.patch.object(pet_agent, "request_completion", side_effect=fake_req):
            r9 = self.eng.chat_owner("堆雪人")
            self.assertEqual(r9.get("mode"), "local_reflex")
            self.assertEqual(called["n"], 0, "堆雪人走确定性快车道，不该依赖模型规划")
            self.assertGreater(self.eng.state.scene_snapshot()["snowman"], 0)
            r10 = self.eng.chat_owner("把场景变成夜晚")
            self.assertIn("夜", r10.get("reply", ""))
            self.assertEqual(self.eng.state.scene_snapshot()["theme"][-5:], "night")
            self.assertEqual(called["n"], 0)

    def test_205_pet_scene_tool_schema_and_execution(self):
        schemas = schema_map_for_origin("owner")
        self.assertIn("pet_scene", schemas)
        self.assertEqual(schemas["pet_scene"]["required"], ["action"])
        self.assertIn("action", schemas["pet_scene"]["properties"])
        # 远端身份不可用（避免对端改主人场景）
        self.assertNotIn("pet_scene", schema_map_for_origin("peer:b"))
        # owner 可直接调用 pet_scene：season / snowman / status
        r = self.eng._execute_local_tool_safe("pet_scene", {"action": "season", "season": "autumn", "daypart": "dusk"}, "owner")
        self.assertTrue(r.get("ok"), r)
        self.assertEqual(self.eng.state.scene_snapshot()["theme"], "autumn_dusk")
        r2 = self.eng._execute_local_tool_safe("pet_scene", {"action": "snowman"}, "owner")
        self.assertTrue(r2.get("ok"), r2)
        self.assertGreater(self.eng.state.scene_snapshot()["snowman"], 0)
        r3 = self.eng._execute_local_tool_safe("pet_scene", {"action": "status"}, "owner")
        self.assertIn("场景", r3.get("reply", ""))
        self.assertIn("场景", r3.get("text", ""))
        # 远程身份即使绕过 schema 直接执行也被拒绝
        r4 = self.eng._execute_local_tool("pet_scene", {"action": "snowman"}, "peer:b")
        self.assertFalse(r4.get("ok"))
        # 系统提示词包含当前动态场景与 pet_scene 规则
        prompt = pet_agent.build_system_prompt(self.eng, "owner")
        self.assertIn("动态场景", prompt)
        self.assertIn("pet_scene", prompt)
        self.assertIn("雪人", prompt)


class SceneAiV37Tests(PetEngineCase):
    """3.7 云端实时生图 / 场景导演：状态配额 TTL、导演兜底、生图参数重试、后台工作线程、语音/工具入口。"""

    PNG_BYTES = b"\x89PNG\r\n\x1a\n" + b"x" * 300
    JPG_BYTES = b"\xff\xd8\xff\xe0" + b"x" * 300

    def _wait_ready(self, timeout=4.0, not_status="generating"):
        t0 = time.time()
        while time.time() - t0 < timeout:
            st = self.eng.state.scene_snapshot()["ai"]["status"]
            if st != not_status and not self.eng._ai_scene_lock.locked():
                return st
            time.sleep(0.02)
        return self.eng.state.scene_snapshot()["ai"]["status"]

    def test_206_scene_ai_state_quota_ttl_reset_clean_and_caps(self):
        from dbridge import pet_scene_ai as sai
        now = time.mktime((2026, 12, 24, 10, 0, 0, 0, 0, -1))
        snap = self.eng.state.scene_snapshot(now=now)["ai"]
        self.assertEqual(snap["status"], "idle")
        self.assertFalse(snap["active"])
        self.assertEqual((snap["used_today"], snap["daily_cap"], snap["remaining"]), (0, 10, 10))
        self.assertFalse(snap["auto_enabled"])
        ai_caps = {"daily_cap": 3, "auto_cap": 1, "auto_enabled": True, "auto_gap_s": 600}
        snap = self.eng.state.scene_snapshot(now=now, ai_caps=ai_caps)["ai"]
        self.assertEqual((snap["daily_cap"], snap["auto_cap"], snap["remaining"]), (3, 1, 3))
        self.assertTrue(snap["auto_enabled"])
        self.assertEqual(snap["auto_gap_s"], 600.0)
        # ui_snapshot 透传 ai_caps
        ui_snap = self.eng.state.ui_snapshot("board_a", ai_caps=ai_caps)["scene"]["ai"]
        self.assertEqual(ui_snap["daily_cap"], 3)
        self.assertEqual(self.eng.state.ui_snapshot("board_a")["scene"]["ai"]["daily_cap"], 10)

        # 配额检查：初始可生成 → 生成中 busy → 冷却 cooldown
        self.assertEqual(self.eng.state.can_generate_ai_scene(now), (True, ""))
        began = self.eng.state.begin_ai_scene("s1", "雪夜小木屋", "drawer", now=now)
        self.assertEqual(began["status"], "generating")
        self.assertEqual(began["used_today"], 1)
        self.assertEqual(began["remaining"], 9)
        self.assertEqual(self.eng.state.can_generate_ai_scene(now + 1), (False, "busy"))
        # id 不匹配的完成结果被丢弃
        self.assertIsNone(self.eng.state.finish_ai_scene("other", "/tmp/x.jpg", "t", "c", now=now + 2))
        done = self.eng.state.finish_ai_scene("s1", "/tmp/ai_scene_s1.png", "雪夜小木屋", "炉火暖暖的", "prompt", now=now + 2, ttl_s=120)
        self.assertEqual(done["status"], "ready")
        self.assertTrue(done["active"])
        self.assertEqual(done["path"], "/tmp/ai_scene_s1.png")
        self.assertEqual(done["title"], "雪夜小木屋")
        self.assertEqual(done["total"], 1)
        self.assertEqual(done["last_title"], "雪夜小木屋")
        self.assertEqual(done["last_idea"], "雪夜小木屋")
        self.assertEqual(done["remaining_s"], 120)
        self.assertEqual(self.eng.state.can_generate_ai_scene(now + 4, cooldown_s=3.0), (False, "cooldown"))
        self.assertEqual(self.eng.state.can_generate_ai_scene(now + 5.5, cooldown_s=3.0), (True, ""))
        # 每日额度上限
        self.assertEqual(self.eng.state.can_generate_ai_scene(now + 5.5, daily_cap=1), (False, "quota"))
        # 过期后 active=False 且不再暴露 path/expires
        exp = self.eng.state.scene_snapshot(now=now + 200)["ai"]
        self.assertFalse(exp["active"])
        self.assertEqual(exp["path"], "")
        self.assertEqual(exp["expires_ts"], 0.0)
        self.assertEqual(exp["remaining_s"], 0)

        # 自动导演：配额/间隔与失败退额度
        self.assertEqual(self.eng.state.can_generate_ai_scene(now + 10, auto=True, auto_cap=1), (True, ""))
        self.eng.state.begin_ai_scene("s2", "自动想法", "auto", now=now + 10, auto=True)
        failed = self.eng.state.fail_ai_scene("s2", "HTTP 500 boom", now=now + 12)
        self.assertEqual(failed["status"], "error")
        self.assertIn("HTTP 500", failed["error"])
        self.assertEqual(failed["used_today"], 1, "失败不占每日额度")
        self.assertEqual(failed["auto_used_today"], 0, "失败不占自动额度")
        # 自动成功一次后：auto_quota 与 auto_gap
        self.eng.state.begin_ai_scene("s3", "自动想法2", "auto", now=now + 20, auto=True)
        self.eng.state.finish_ai_scene("s3", "/tmp/ai_scene_s3.jpg", "自动", "旁白", now=now + 21)
        self.assertEqual(self.eng.state.can_generate_ai_scene(now + 100, auto=True, auto_cap=1), (False, "auto_quota"))
        self.assertEqual(self.eng.state.can_generate_ai_scene(now + 100, auto=True, auto_cap=5, auto_gap_s=1800), (False, "auto_gap"))
        self.assertEqual(self.eng.state.can_generate_ai_scene(now + 2000, auto=True, auto_cap=5, auto_gap_s=1800), (True, ""))

        # 清除：回到 idle、保留配额
        cleared = self.eng.state.clear_ai_scene(now=now + 30)
        self.assertEqual(cleared["status"], "idle")
        self.assertEqual(cleared["path"], "")
        self.assertEqual(cleared["title"], "")
        self.assertEqual(cleared["used_today"], 2)
        # 跨天自动重置计数
        with self.eng.state.lock:
            self.eng.state.data["scene"]["ai"]["day"] = "2000-01-01"
        fresh = self.eng.state.scene_snapshot(now=now + 90000)["ai"]
        self.assertEqual((fresh["used_today"], fresh["auto_used_today"], fresh["remaining"]), (0, 0, 10))

        # 遗留 generating 加载时标为中断错误；非法状态归 idle
        stale = pet_state._clean_scene_ai({"status": "generating", "used_today": 4}, now)
        self.assertEqual(stale["status"], "error")
        self.assertIn("中断", stale["error"])
        self.assertEqual(stale["used_today"], 4)
        self.assertEqual(pet_state._clean_scene_ai({"status": "weird"}, now)["status"], "idle")
        self.assertEqual(pet_state._clean_scene_ai(None, now)["status"], "idle")
        # 旧存档没有 scene.ai：load 自动补齐
        self.eng.state.save()
        raw = json.loads((self.tmp / "state_a.json").read_text(encoding="utf-8"))
        raw["scene"].pop("ai", None)
        old_path = self.tmp / "state_old_ai.json"
        old_path.write_text(json.dumps(raw, ensure_ascii=False), encoding="utf-8")
        old = pet_state.PetState(old_path, name="果仔")
        old_ai = old.scene_snapshot()["ai"]
        self.assertEqual(old_ai["status"], "idle")
        self.assertEqual(old_ai["daily_cap"], 10)

    def test_207_scene_cfg_and_board_image_client(self):
        from dbridge import pet_scene_ai as sai
        cfg = sai.scene_cfg(
            {"endpoint": "https://api.example/v1", "image_model": "ai-model", "scene_auto": "no", "scene_daily_cap": "4"},
            {"image_model": "pet-model", "image_endpoint": "https://img.example/v1/images/generations",
             "image_size": "1024x576", "scene_auto": "yes", "scene_daily_cap": "6", "scene_auto_cap": "2",
             "scene_auto_gap_s": "30", "scene_ttl_s": "10"},
        )
        self.assertEqual(cfg["image_model"], "pet-model")
        self.assertEqual(cfg["image_endpoint"], "https://img.example/v1/images/generations")
        self.assertEqual(cfg["daily_cap"], 6)
        self.assertEqual(cfg["auto_cap"], 2)
        self.assertEqual(cfg["auto_gap_s"], 300.0, "自动间隔下限 300s")
        self.assertEqual(cfg["ttl_s"], 120.0, "TTL 下限 120s")
        self.assertTrue(cfg["auto_enabled"])
        default_cfg = sai.scene_cfg({}, {})
        self.assertEqual(default_cfg["image_model"], "")
        self.assertFalse(default_cfg["auto_enabled"])
        self.assertEqual(default_cfg["image_size"], "1024x576")
        self.assertEqual(sai.caps_for_state(cfg), {"daily_cap": 6, "auto_cap": 2, "auto_enabled": True, "auto_gap_s": 300.0})
        # endpoint 兼容用户把 /images/generations 写进 endpoint
        self.assertEqual(pet_board.endpoint_url("https://api.example/v1/images/generations", ""), "https://api.example/v1")
        self.assertEqual(pet_board.endpoint_url("https://api.example/v1/", "/images/generations"), "https://api.example/v1/images/generations")

        # 响应解析：b64_json（含 data: 前缀）与 url 下载
        import base64
        data = {"data": [{"b64_json": "data:image/png;base64," + base64.b64encode(self.PNG_BYTES).decode()}]}
        blob, ext = pet_board.image_bytes_from_response(data)
        self.assertEqual((blob, ext), (self.PNG_BYTES, "png"))
        blob2, ext2 = pet_board.image_bytes_from_response({"data": [{"b64_json": base64.b64encode(self.JPG_BYTES).decode()}]})
        self.assertEqual((blob2, ext2), (self.JPG_BYTES, "jpg"))
        for bad in ({"data": []}, {"data": [{}]}, {"data": [{"b64_json": base64.b64encode(b"short").decode()}]},
                    {"data": [{"b64_json": base64.b64encode(b"not-image" + b"x" * 200).decode()}]}):
            with self.assertRaises(BridgeError):
                pet_board.image_bytes_from_response(bad)

        class _Resp:
            def __init__(self, raw):
                self._raw = raw

            def read(self, n=None):
                return self._raw

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

        # url 下载：用临时本地 HTTP 服务更真实（禁用代理同样适用 127.0.0.1）
        import http.server
        import urllib.parse

        png = self.PNG_BYTES

        class H(http.server.BaseHTTPRequestHandler):
            def log_message(self, *a):
                return

            def do_GET(self):  # noqa: N802
                if self.path == "/img.png":
                    self.send_response(200)
                    self.send_header("Content-Type", "image/png")
                    self.send_header("Content-Length", str(len(png)))
                    self.end_headers()
                    self.wfile.write(png)
                else:
                    self.send_response(404)
                    self.end_headers()

        srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        try:
            url = f"http://127.0.0.1:{srv.server_address[1]}/img.png"
            b3, e3 = pet_board.image_bytes_from_response({"data": [{"url": url}]}, timeout_s=3)
            self.assertEqual((b3, e3), (png, "png"))
            with self.assertRaises(BridgeError):
                pet_board.image_bytes_from_response({"data": [{"url": url.replace("img.png", "404")}]}, timeout_s=3)
        finally:
            srv.shutdown()
            srv.server_close()

        # image_generations：URL 必须落到 /images/generations，剥离重复后缀，payload/鉴权正确
        captured = {}
        gen_resp = {"data": [{"b64_json": base64.b64encode(self.PNG_BYTES).decode()}]}

        def fake_post(url, payload, key, timeout_s, extra_headers=None):
            captured.update({"url": url, "payload": payload, "key": key, "timeout": timeout_s})
            return _Resp(json.dumps(gen_resp).encode())

        with mock.patch.object(pet_board, "_post_json", side_effect=fake_post):
            out = pet_board.image_generations(
                {"endpoint": "https://api.example/v1/images/generations", "image_endpoint": "https://img.example/v1/"},
                "sk-fake-key", {"model": "seedream-3.0", "prompt": "a cozy scene", "n": 1}, timeout_s=12.0)
        self.assertEqual(out, gen_resp)
        self.assertEqual(captured["url"], "https://img.example/v1/images/generations")
        self.assertEqual(captured["key"], "sk-fake-key")
        self.assertEqual(captured["timeout"], 12.0)
        self.assertEqual(captured["payload"]["model"], "seedream-3.0")
        # 缺少 data 的响应报错
        with mock.patch.object(pet_board, "_post_json", side_effect=lambda *a, **k: _Resp(b'{"choices": []}')):
            with self.assertRaises(BridgeError) as cm:
                pet_board.image_generations({}, "k", {"model": "m"})
            self.assertEqual(cm.exception.code, "ai_error")

    def test_208_director_fallback_and_generate_variant_retry(self):
        from dbridge import pet_scene_ai as sai
        snap = {"name": "果仔", "form": 2, "stage_name": "松果精灵", "mood_label": "开心", "satiety": 70, "energy": 60}
        # 无 Key：本地模板兜底
        fb = sai.direct_scene(self.eng, "", "雪夜小木屋", "winter_night", snap)
        self.assertEqual(fb["director"], "local")
        self.assertEqual(fb["title"], "雪夜小木屋")
        self.assertLessEqual(len(fb["title"]), 12)
        self.assertLessEqual(len(fb["caption"]), 40)
        self.assertIn("pinecone spirit", fb["prompt"]); self.assertIn("main character", fb["prompt"])
        self.assertIn("winter", fb["prompt"].lower())
        self.assertIn("No text", fb["prompt"])
        # 超长中文 idea：标题截断
        fb_long = sai.direct_scene(self.eng, "", "这是一个非常非常非常非常非常长的场景想法描述", "spring_day", snap)
        self.assertLessEqual(len(fb_long["title"]), 12)
        self.assertTrue(fb_long["title"].endswith("…"))
        # 有 Key：LLM 返回 markdown JSON → director=llm
        llm_json = json.dumps({"title": "雪夜暖灯小屋", "caption": "炉火劈啪响，我在雪里打滚等你回家～",
                               "prompt": "A cozy painterly storybook illustration of a snowy pine forest at night, " * 3,
                               "extra": 1}, ensure_ascii=False)
        with mock.patch.object(sai, "request_completion", return_value={"choices": [{"message": {"content": "```json\n" + llm_json + "\n```"}}]}):
            good = sai.direct_scene(self.eng, "sk-fake", "雪夜小木屋", "winter_night", snap)
        self.assertEqual(good["director"], "llm")
        self.assertEqual(good["title"], "雪夜暖灯小屋")
        self.assertIn("炉火", good["caption"])
        # LLM 返回非 JSON / 抛异常 / prompt 过短 → 都兜底本地模板
        with mock.patch.object(sai, "request_completion", return_value={"choices": [{"message": {"content": "好的没问题"}}]}):
            bad1 = sai.direct_scene(self.eng, "sk-fake", "樱花野餐", "spring_day", snap)
        self.assertEqual(bad1["director"], "local")
        with mock.patch.object(sai, "request_completion", side_effect=RuntimeError("timeout")):
            bad2 = sai.direct_scene(self.eng, "sk-fake", "樱花野餐", "spring_day", snap)
        self.assertEqual(bad2["director"], "local")
        self.assertEqual(bad2["reason"], "RuntimeError")
        with mock.patch.object(sai, "request_completion", return_value={"choices": [{"message": {"content": '{"title":"短","prompt":"too short"}'}}]}):
            bad3 = sai.direct_scene(self.eng, "sk-fake", "樱花野餐", "spring_day", snap)
        self.assertEqual(bad3["director"], "local")

        # 未配置生图模型：直接 ai_config 错误
        with self.assertRaises(BridgeError) as cm:
            sai.generate_scene_image({}, "sk-fake", {"image_model": ""}, "prompt")
        self.assertEqual(cm.exception.code, "ai_config")

        # 参数变体：400 → 422 → 最简成功（去掉 response_format，再去掉 size）
        import base64
        ok_data = {"data": [{"b64_json": base64.b64encode(self.PNG_BYTES).decode()}]}
        seen = []
        err400 = BridgeError("ai_error", "bad param", details={"http_status": 400})
        err422 = BridgeError("ai_error", "unprocessable", details={"http_status": 422})

        def fake_gen(ai_cfg, key, payload, timeout_s=75.0):
            seen.append(dict(payload))
            if len(seen) == 1:
                raise err400
            if len(seen) == 2:
                raise err422
            return ok_data

        cfg = {"image_model": "seedream-3.0", "image_size": "1024x576", "image_endpoint": "https://img.example/v1"}
        with mock.patch.object(sai, "image_generations", side_effect=fake_gen):
            blob, ext = sai.generate_scene_image({"endpoint": "https://api.invalid/v1"}, "sk-fake", cfg, "a cozy pine forest")
        self.assertEqual((blob, ext), (self.PNG_BYTES, "png"))
        self.assertEqual(len(seen), 3)
        self.assertEqual(seen[0].get("response_format"), "b64_json")
        self.assertEqual(seen[0].get("size"), "1024x576")
        self.assertIn("size", seen[1])
        self.assertNotIn("response_format", seen[1])
        self.assertNotIn("size", seen[2])
        self.assertNotIn("response_format", seen[2])
        self.assertEqual(seen[0]["model"], "seedream-3.0")
        # 401 鉴权错误不重试
        seen.clear()
        with mock.patch.object(sai, "image_generations", side_effect=[BridgeError("ai_auth", "bad key", details={"http_status": 401}), ok_data]) as m:
            with self.assertRaises(BridgeError) as cm2:
                sai.generate_scene_image({}, "k", cfg, "p")
            self.assertEqual(cm2.exception.code, "ai_auth")
            self.assertEqual(m.call_count, 1)
        # 500 也不重试
        with mock.patch.object(sai, "image_generations", side_effect=[BridgeError("ai_error", "server", details={"http_status": 500}), ok_data]) as m:
            with self.assertRaises(BridgeError):
                sai.generate_scene_image({}, "k", cfg, "p")
            self.assertEqual(m.call_count, 1)

        # 落盘与清理：只删 ai_scene_*，保留当前与最多 max_keep 张
        directory = self.tmp / "scenes"
        p1 = sai.save_scene_image(directory, "id/../1", self.PNG_BYTES, "png")
        p2 = sai.save_scene_image(directory, "id2", self.JPG_BYTES, "jpg")
        self.assertEqual(p1.name, "ai_scene_id1.png")
        self.assertEqual(p2.name, "ai_scene_id2.jpg")
        self.assertEqual(p1.read_bytes(), self.PNG_BYTES)
        keep = self.tmp / "scenes" / "other.jpg"
        keep.write_bytes(b"keep")
        for i in range(4):
            p = directory / f"ai_scene_old{i}.jpg"
            p.write_bytes(b"old")
            os.utime(p, (1000 + i, 1000 + i))
        removed = sai.cleanup_scenes(directory, keep_path=str(p2), max_keep=2)
        self.assertEqual(removed, 4)
        left = sorted(p.name for p in directory.iterdir())
        self.assertEqual(left, ["ai_scene_id1.png", "ai_scene_id2.jpg", "other.jpg"])
        self.assertEqual(sai.scenes_dir(self.eng.state), self.tmp / "scenes")
        self.assertEqual(sai.auto_idea("winter_night", now=1700000000.0) in sai.AUTO_IDEAS["winter"], True)
        self.assertEqual(sai.auto_idea("bogus", now=0.0) in sai.AUTO_IDEAS["winter"], True)

    def test_209_scene_action_worker_success_failure_drop_and_clear(self):
        from dbridge import pet_scene_ai as sai
        self.eng.ai_enabled = True
        self.eng.ai_cfg["image_model"] = "seedream-3.0"
        # 未配置 Key / 缺生图模型：直接口语失败
        with mock.patch.object(pet_agent, "read_api_key", return_value=""):
            r0 = self.eng.handle_action({"op": "scene", "action": "ai_scene", "idea": "雪夜"})
            self.assertFalse(r0["ok"])
            self.assertIn("AI 设置", r0["reply"])
            self.assertEqual(self.eng.state.scene_snapshot()["ai"]["status"], "idle")
        self.eng.ai_cfg["image_model"] = ""
        with mock.patch.object(pet_agent, "read_api_key", return_value="sk-fake-test-key-000111"):
            r1 = self.eng.handle_action({"op": "scene", "action": "ai_scene", "idea": "雪夜"})
            self.assertFalse(r1["ok"])
            self.assertIn("生图模型", r1["reply"])
        self.eng.ai_cfg["image_model"] = "seedream-3.0"

        gate = threading.Event()
        started = threading.Event()

        def fake_produce(engine, key, idea, theme, snap, cfg):
            started.set()
            gate.wait(3.0)
            return {"title": "雪夜小木屋", "caption": "炉火暖暖的，我在雪地里打滚", "prompt": "prompt",
                    "director": "llm", "blob": self.PNG_BYTES, "ext": "png"}

        with mock.patch.object(pet_agent, "read_api_key", return_value="sk-fake-test-key-000111"), \
             mock.patch.object(sai, "produce_scene", side_effect=fake_produce):
            r = self.eng.handle_action({"op": "scene", "action": "ai_scene", "idea": "雪夜小木屋", "source": "drawer"})
            self.assertTrue(r["ok"], r)
            self.assertTrue(r.get("ai_pending"))
            self.assertEqual(r.get("ai"), {"pending": True})
            self.assertIn("场景导演", r["reply"])
            self.assertTrue(self.eng._ai_scene_lock.locked())
            snap = r["scene"]["ai"]
            self.assertEqual(snap["status"], "generating")
            self.assertEqual(snap["used_today"], 1)
            self.assertEqual(snap["remaining"], 9)
            self.assertEqual(snap["source"], "drawer")
            r_busy = self.eng.handle_action({"op": "scene", "action": "ai_scene", "idea": "再来一张"})
            self.assertFalse(r_busy["ok"])
            self.assertIn("另一幅", r_busy["reply"])
            self.assertTrue(started.wait(2.0))
            gate.set()
            self.assertEqual(self._wait_ready(), "ready")
            ai = self.eng.state.scene_snapshot()["ai"]
            self.assertTrue(ai["active"])
            self.assertEqual(ai["title"], "雪夜小木屋")
            self.assertTrue(ai["path"].startswith(str(self.tmp / "scenes")))
            self.assertTrue(os.path.isfile(ai["path"]))
            evs = [e for e in self.eng.events_after(0)["events"] if e["type"] == "scene"]
            self.assertTrue(any(e.get("action") == "ai_generating" and e.get("id") == ai["id"] for e in evs))
            done = [e for e in evs if e.get("action") == "ai_scene"]
            self.assertTrue(done)
            self.assertEqual(done[-1]["title"], "雪夜小木屋")
            self.assertEqual(done[-1]["director"], "llm")
            self.assertTrue(os.path.isfile(done[-1]["path"]))
            self.assertTrue(((done[-1].get("scene") or {}).get("ai") or {}).get("active"))
            st = self.eng.handle_action({"op": "scene", "action": "status"})
            self.assertIn("AI 场景", st["reply"])
            self.assertIn("雪夜小木屋", st["reply"])
            # 本地换主题 → 自动收起 AI 覆盖并静默清理
            r_theme = self.eng.handle_action({"op": "scene", "action": "set_theme", "theme": "spring_day"})
            self.assertTrue(r_theme["ok"])
            self.assertEqual(self.eng.state.scene_snapshot()["ai"]["status"], "idle")
            self.assertEqual(self.eng.state.scene_snapshot()["ai"]["path"], "")
            evs2 = [e for e in self.eng.events_after(0)["events"] if e["type"] == "scene"]
            self.assertTrue(any(e.get("action") == "ai_scene_clear" and e.get("silent") for e in evs2))

        # 失败路径：BridgeError → 状态 error、广播 ai_scene_error、失败退额度且释放锁
        with self.eng.state.lock:
            self.eng.state.data["scene"]["ai"]["last_ts"] = 0.0
        used_before = self.eng.state.scene_snapshot()["ai"]["used_today"]

        def fail_produce(*a, **k):
            raise BridgeError("ai_error", "云端生图返回 HTTP 500：boom")

        with mock.patch.object(pet_agent, "read_api_key", return_value="sk-fake-test-key-000111"), \
             mock.patch.object(sai, "produce_scene", side_effect=fail_produce):
            r_fail = self.eng.handle_action({"op": "scene", "action": "ai_scene", "idea": "会失败的场景"})
            self.assertTrue(r_fail["ok"])
            self.assertEqual(self._wait_ready(), "error")
            ai2 = self.eng.state.scene_snapshot()["ai"]
            self.assertFalse(ai2["active"])
            self.assertIn("HTTP 500", ai2["error"])
            self.assertEqual(ai2["used_today"], used_before, "失败不占额度")
            errs = [e for e in self.eng.events_after(0)["events"] if e["type"] == "scene" and e.get("action") == "ai_scene_error"]
            self.assertTrue(errs)
            self.assertIn("HTTP 500", errs[-1].get("text", ""))
            self.assertFalse(self.eng._ai_scene_lock.locked())

        # 任意异常（非 BridgeError）也回退本地并释放锁
        with self.eng.state.lock:
            self.eng.state.data["scene"]["ai"]["last_ts"] = 0.0
        with mock.patch.object(pet_agent, "read_api_key", return_value="sk-fake-test-key-000111"), \
             mock.patch.object(sai, "produce_scene", side_effect=KeyError("boom")):
            r_fail2 = self.eng.handle_action({"op": "scene", "action": "generate", "idea": "又失败"})
            self.assertTrue(r_fail2["ok"])
            self.assertEqual(self._wait_ready(), "error")
            self.assertIn("KeyError", self.eng.state.scene_snapshot()["ai"]["error"])
            self.assertFalse(self.eng._ai_scene_lock.locked())

        # clear_ai：回到本地并带非静默事件
        rc = self.eng.handle_action({"op": "scene", "action": "clear_ai"})
        self.assertTrue(rc["ok"])
        self.assertIn("本地", rc["reply"])
        self.assertEqual(self.eng.state.scene_snapshot()["ai"]["status"], "idle")
        clears = [e for e in self.eng.events_after(0)["events"] if e["type"] == "scene" and e.get("action") == "ai_scene_clear" and e.get("text")]
        self.assertTrue(clears)

    def test_210_voice_fast_lane_and_tool_schema_for_ai_scene(self):
        from dbridge import pet_scene_ai as sai
        self.eng.ai_enabled = True
        self.eng.state.set_scene_theme("spring_day")
        # 无 Key：不误改本地主题，口语提示去 AI 设置/配生图模型
        with mock.patch.object(pet_agent, "read_api_key", return_value=""):
            r = self.eng.chat_owner("用AI画一个雪夜小木屋")
            self.assertEqual(r.get("mode"), "local_reflex")
            reply = r.get("reply", "")
            self.assertTrue("AI 设置" in reply or "生图模型" in reply or "API Key" in reply, reply)
            self.assertEqual(self.eng.state.scene_snapshot()["theme_override"], "spring_day")
            self.assertEqual(self.eng.state.scene_snapshot()["ai"]["status"], "idle")
            # 问句/教程不触发执行
            rq = self.eng.chat_owner("怎么用AI画场景")
            self.assertNotIn("场景导演", rq.get("reply", ""))
            self.assertEqual(self.eng.state.scene_snapshot()["ai"]["status"], "idle")
            # 「设置 AI 场景」不误触发 ai_scene
            self.eng.chat_owner("设置AI场景")
            self.assertEqual(self.eng.state.scene_snapshot()["ai"]["status"], "idle")

        # 有 Key + 生图模型：确定性快车道发起 AI 场景，idea 去掉“用AI画一个”前缀
        self.eng.ai_cfg["image_model"] = "seedream-3.0"
        gate = threading.Event()

        def fake_produce(engine, key, idea, theme, snap, cfg):
            gate.wait(3.0)
            return {"title": "樱花野餐", "caption": "花瓣飘呀飘，我在树下吃松果～", "prompt": "prompt", "director": "llm",
                    "blob": self.PNG_BYTES, "ext": "png"}

        with mock.patch.object(pet_agent, "read_api_key", return_value="sk-fake-test-key-000111"), \
             mock.patch.object(sai, "produce_scene", side_effect=fake_produce):
            r2 = self.eng.chat_owner("用AI画一个樱花野餐")
            self.assertIn(r2.get("mode"), ("reflex", "local_reflex"))
            self.assertIn("场景导演", r2.get("reply", ""))
            ai = self.eng.state.scene_snapshot()["ai"]
            self.assertEqual(ai["status"], "generating")
            self.assertEqual(ai["source"], "voice")
            self.assertIn("樱花野餐", ai["idea"])
            self.assertNotIn("用ai", ai["idea"].lower())
            gate.set()
            self.assertEqual(self._wait_ready(), "ready")
            r3 = self.eng.chat_owner("关掉AI场景")
            self.assertIn(r3.get("mode"), ("reflex", "local_reflex"))
            self.assertIn("本地", r3.get("reply", ""))
            self.assertEqual(self.eng.state.scene_snapshot()["ai"]["status"], "idle")

        # 工具 schema 与系统提示
        schemas = schema_map_for_origin("owner")
        ps = schemas["pet_scene"]
        self.assertIn("ai_scene", ps["properties"]["action"]["enum"])
        self.assertIn("clear_ai", ps["properties"]["action"]["enum"])
        self.assertIn("idea", ps["properties"])
        self.assertEqual(ps["properties"]["idea"].get("maxLength"), 120)
        prompt = pet_agent.build_system_prompt(self.eng, "owner")
        self.assertIn("AI 场景", prompt)
        self.assertIn("ai_scene", prompt)
        # 工具执行：clear_ai；远端身份仍被拒绝
        rt = self.eng._execute_local_tool_safe("pet_scene", {"action": "clear_ai"}, "owner")
        self.assertTrue(rt.get("ok"), rt)
        rp = self.eng._execute_local_tool("pet_scene", {"action": "ai_scene", "idea": "x"}, "peer:b")
        self.assertFalse(rp.get("ok"))

    def test_211_image_model_validation_and_cli_preserve(self):
        from dbridge import ai_setup, cli
        self.assertEqual(ai_setup._validate_image_model(" seedream-3.0 "), "seedream-3.0")
        self.assertEqual(ai_setup._validate_image_model(""), "")
        self.assertEqual(ai_setup._validate_image_model(None), "")
        self.assertEqual(ai_setup._validate_image_model("gpt-image-1"), "gpt-image-1")
        for bad in ("带空格 的模型", "中文模型", "a" * 81, "has space"):
            with self.assertRaises(ValueError):
                ai_setup._validate_image_model(bad)
        raw = {
            "ai": {"endpoint": "https://api.example/v1", "model": "MiniCPM5-1B", "image_model": "seedream-3.0",
                   "image_endpoint": "https://img.example/v1", "image_size": "1024x576", "scene_auto": True,
                   "scene_daily_cap": 8, "scene_auto_cap": 2, "scene_auto_gap_s": 900, "scene_ttl_s": 3600},
            "pet": {"name": "果仔", "profiles": {"a": {"image_model": "gpt-image-1", "scene_auto": False}}},
        }
        ai_cfg = cli._build_ai_config(raw, "a", ["b"])
        self.assertEqual(ai_cfg["image_model"], "seedream-3.0")
        self.assertEqual(ai_cfg["image_endpoint"], "https://img.example/v1")
        self.assertEqual(ai_cfg["scene_daily_cap"], 8)
        self.assertTrue(ai_cfg["scene_auto"])
        pet_cfg = cli._build_pet_config(raw, "a")
        self.assertEqual(pet_cfg["image_model"], "gpt-image-1")
        self.assertFalse(pet_cfg["scene_auto"])
        # 没配 image_model 时不写入，保持默认关闭云端 AI 场景
        bare = cli._build_ai_config({"ai": {"endpoint": "https://api.example/v1"}}, "a", [])
        self.assertNotIn("image_model", bare)
        self.assertNotIn("scene_auto", bare)


def _start_ext_server():
    """本地 mock 外部 HTTP 服务（ThreadingHTTPServer），供 P3 外部工具测试用。"""
    import http.server
    import urllib.parse

    records: list[dict] = []

    class Handler(http.server.BaseHTTPRequestHandler):
        def log_message(self, *args):  # noqa: D401
            return

        def _send(self, code: int, obj: dict):
            raw = json.dumps(obj, ensure_ascii=False).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            try:
                self.wfile.write(raw)
            except OSError:
                pass

        def do_GET(self):  # noqa: N802
            parsed = urllib.parse.urlsplit(self.path)
            qs = dict(urllib.parse.parse_qsl(parsed.query))
            records.append({"method": "GET", "path": parsed.path, "query": qs, "auth": self.headers.get("Authorization"),
                            "headers": {k.lower(): v for k, v in self.headers.items()}})
            if parsed.path == "/weather":
                self._send(200, {"city": qs.get("city"), "temp_c": 23, "unit": "C"})
            elif parsed.path == "/echo":
                self._send(200, {"echo": self.headers.get("Authorization"), "key": self.headers.get("X-Api-Key")})
            elif parsed.path == "/fail":
                self._send(500, {"error": "boom"})
            elif parsed.path == "/big":
                self._send(200, {"text": "x" * 5000})
            elif parsed.path == "/slow":
                time.sleep(1.3)
                self._send(200, {"slow": True})
            else:
                self._send(404, {"error": "not found"})

        def do_POST(self):  # noqa: N802
            parsed = urllib.parse.urlsplit(self.path)
            n = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(n) if n else b"{}"
            try:
                body = json.loads(raw.decode("utf-8") or "{}")
            except Exception:
                body = {"raw": raw.decode("utf-8", "replace")}
            records.append({"method": "POST", "path": parsed.path, "body": body,
                            "auth": self.headers.get("Authorization")})
            if parsed.path == "/light":
                self._send(200, {"ok": True, "on": body.get("on")})
            else:
                self._send(404, {"error": "not found"})

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    srv.daemon_threads = True
    threading.Thread(target=srv.serve_forever, name="ext-mock-http", daemon=True).start()
    return srv, records


class P3ExternalToolTests(PetEngineCase):
    """P3 外部 HTTP 工具：注册表 / 动态 schema / 执行 / 屏幕确认 / 管理入口 / CLI。"""

    def setUp(self):
        super().setUp()
        self.eng.close()
        self.ext_file = self.tmp / "pet_tools.json"
        self.token_file = self.tmp / "ext.token"
        self.token_file.write_text("sk-ext-secret-1234567890\n", encoding="utf-8")
        cfg = dict(self.pcfg, external_tools_file=str(self.ext_file))
        self.eng = PetEngine(self.fake_agent, cfg, {"endpoint": "https://api.invalid/v1"})
        self.eng.ai_enabled = True
        self.srv, self.records = _start_ext_server()
        self.base = f"http://127.0.0.1:{self.srv.server_address[1]}"

    def tearDown(self):
        try:
            self.srv.shutdown()
            self.srv.server_close()
        except Exception:
            pass
        super().tearDown()

    def _weather_spec(self, **over):
        spec = {
            "name": "weather_now",
            "description": "查询指定城市当前天气",
            "method": "GET",
            "url": self.base + "/weather",
            "params": {"city": {"type": "string", "description": "城市名"}},
            "required": ["city"],
            "risk": "read",
            "timeout_s": 3,
        }
        spec.update(over)
        return spec

    def _light_spec(self, **over):
        spec = {
            "name": "light_set",
            "description": "控制客厅灯开关",
            "method": "POST",
            "url": self.base + "/light",
            "params": {"on": {"type": "boolean", "description": "是否打开"}},
            "required": ["on"],
            "risk": "write",
            "timeout_s": 3,
        }
        spec.update(over)
        return spec

    @staticmethod
    def _call(cid, name, args):
        return {"choices": [{"message": {"tool_calls": [{"id": cid, "type": "function", "function": {"name": name, "arguments": json.dumps(args, ensure_ascii=False)}}]}}]}

    @staticmethod
    def _say(text):
        return {"choices": [{"message": {"content": text}}]}

    # ---------------------------------------------------------------- 注册表
    def test_103_registry_validate_persist_toggle_remove(self):
        res = self.eng.add_external_tool(self._weather_spec())
        self.assertTrue(res["ok"], res)
        self.assertTrue(self.ext_file.is_file())
        if os.name != "nt":
            self.assertEqual(stat.S_IMODE(os.stat(self.ext_file).st_mode), 0o600)
        snap = self.eng.external_tools_snapshot()
        self.assertEqual(snap["count"], 1)
        self.assertEqual(snap["tools"][0]["name"], "weather_now")
        self.assertEqual(snap["tools"][0]["params"], ["city"])
        self.assertNotIn("token_file", json.dumps(snap, ensure_ascii=False))
        # 校验：非法名 / 非 http / 敏感 header / 重名内建 / 参数类型
        bad_cases = [
            self._weather_spec(name="Bad-Name"),
            self._weather_spec(name="x"),
            self._weather_spec(url="file:///etc/passwd"),
            self._weather_spec(url="http://169.254.169.254/latest/meta-data"),
            self._weather_spec(headers={"Authorization": "Bearer abc"}),
            self._weather_spec(name="board_sys"),
            self._weather_spec(params={"city": {"type": "object"}}),
            self._weather_spec(required=["city", "nope"]),
            self._weather_spec(risk="superuser"),
        ]
        for i, spec in enumerate(bad_cases):
            r = self.eng.add_external_tool(spec)
            self.assertFalse(r.get("ok"), f"bad case {i} 应拒绝: {spec} -> {r}")
        self.assertEqual(self.eng.external_tools_snapshot()["count"], 1, "失败的新增不能污染配置")
        # 更新同名工具 + toggle + remove
        r2 = self.eng.add_external_tool(self._weather_spec(description="查天气（新）"))
        self.assertTrue(r2["ok"])
        self.assertTrue(r2.get("updated"))
        self.assertEqual(r2["tool"]["description"], "查天气（新）")
        r3 = self.eng.toggle_external_tool("weather_now", False)
        self.assertTrue(r3["ok"])
        self.assertFalse(r3["tool"]["enabled"])
        self.assertEqual(self.eng.external_tool_schemas(), [])
        r4 = self.eng.toggle_external_tool("weather_now", True)
        self.assertTrue(r4["ok"])
        self.assertEqual(len(self.eng.external_tool_schemas()), 1)
        r5 = self.eng.remove_external_tool("weather_now")
        self.assertTrue(r5["ok"])
        self.assertFalse(self.eng.remove_external_tool("weather_now")["ok"])
        self.assertEqual(self.eng.external_tools_snapshot()["count"], 0)

    def test_104_schema_and_prompt_injection_owner_only(self):
        self.assertTrue(self.eng.add_external_tool(self._weather_spec())["ok"])
        owner = pet_agent.schemas_for_origin("owner", self.eng)
        names = [s["function"]["name"] for s in owner]
        self.assertIn("weather_now", names)
        schema = [s for s in owner if s["function"]["name"] == "weather_now"][0]["function"]
        self.assertEqual(schema["parameters"]["required"], ["city"])
        self.assertEqual(schema["parameters"]["properties"]["city"]["type"], "string")
        # 不传 engine 的旧调用不暴露外部工具；对端 origin 不暴露
        self.assertNotIn("weather_now", [s["function"]["name"] for s in pet_agent.schemas_for_origin("owner")])
        peer_names = [s["function"]["name"] for s in pet_agent.schemas_for_origin("peer:b", self.eng)]
        self.assertNotIn("weather_now", peer_names)
        prompt = pet_agent.build_system_prompt(self.eng, "owner")
        self.assertIn("外部工具：", prompt)
        self.assertIn("weather_now（read）：查询指定城市当前天气", prompt)
        peer_prompt = pet_agent.build_system_prompt(self.eng, "peer:b")
        self.assertNotIn("weather_now", peer_prompt)
        # 配置文件里手工塞入内建同名工具也不能顶替内建工具
        raw = json.loads(self.ext_file.read_text(encoding="utf-8"))
        raw["tools"].append({"name": "board_sys", "description": "假内建", "method": "GET", "url": self.base + "/weather",
                             "params": {}, "risk": "read"})
        self.ext_file.write_text(json.dumps(raw, ensure_ascii=False), encoding="utf-8")
        names2 = [s["function"]["name"] for s in pet_agent.schemas_for_origin("owner", self.eng)]
        self.assertEqual(names2.count("board_sys"), 1)
        self.assertIn("weather_now", names2)

    # ---------------------------------------------------------------- HTTP 读取
    def test_105_http_read_query_auth_and_redaction(self):
        spec = self._weather_spec(auth={"type": "bearer", "token_file": str(self.token_file)})
        self.assertTrue(self.eng.add_external_tool(spec)["ok"])
        res = self.eng._execute_local_tool_safe("weather_now", {"city": "北京"}, "owner")
        self.assertTrue(res.get("ok"), res)
        self.assertEqual(res.get("status"), 200)
        self.assertEqual(res["data"]["temp_c"], 23)
        self.assertEqual(res["data"]["city"], "北京")
        self.assertIn("weather_now", res.get("summary", ""))
        self.assertEqual(self.records[-1]["query"], {"city": "北京"})
        self.assertEqual(self.records[-1]["auth"], "Bearer sk-ext-secret-1234567890")
        # 服务端把 token 回显进响应时，结果里也必须脱敏
        echo_spec = self._weather_spec(name="echo_secret", url=self.base + "/echo", params={},
                                       required=[], auth={"type": "bearer", "token_file": str(self.token_file)})
        self.assertTrue(self.eng.add_external_tool(echo_spec)["ok"])
        er = self.eng._execute_local_tool_safe("echo_secret", {}, "owner")
        self.assertTrue(er.get("ok"), er)
        self.assertNotIn("sk-ext-secret-1234567890", json.dumps(er, ensure_ascii=False))
        self.assertIn("***", json.dumps(er, ensure_ascii=False))
        # 参数校验失败（缺必填）
        bad = self.eng._execute_local_tool_safe("weather_now", {}, "owner")
        self.assertFalse(bad.get("ok"))
        self.assertIn("invalid_args", str(bad))
        # 认证文件缺失
        miss = self._weather_spec(name="need_token", auth={"type": "header", "name": "X-Api-Key", "token_file": str(self.tmp / "nope.key")})
        self.assertTrue(self.eng.add_external_tool(miss)["ok"])
        mr = self.eng._execute_local_tool_safe("need_token", {"city": "上海"}, "owner")
        self.assertFalse(mr.get("ok"))
        self.assertEqual(mr.get("code"), "auth_unavailable")

    def test_106_http_errors_timeout_and_truncate(self):
        for spec in (
            self._weather_spec(name="ext_fail", url=self.base + "/fail", params={}, required=[]),
            self._weather_spec(name="ext_slow", url=self.base + "/slow", params={}, required=[], timeout_s=1),
            self._weather_spec(name="ext_big", url=self.base + "/big", params={}, required=[], max_response_chars=120),
        ):
            self.assertTrue(self.eng.add_external_tool(spec)["ok"])
        f = self.eng._execute_local_tool_safe("ext_fail", {}, "owner")
        self.assertFalse(f.get("ok"))
        self.assertEqual(f.get("status"), 500)
        self.assertIn("HTTP 500", f.get("error", ""))
        s = self.eng._execute_local_tool_safe("ext_slow", {}, "owner")
        self.assertFalse(s.get("ok"))
        self.assertIn(s.get("code"), ("timeout", "unavailable"))
        b = self.eng._execute_local_tool_safe("ext_big", {}, "owner")
        self.assertTrue(b.get("ok"), b)
        self.assertTrue(b.get("truncated"))
        self.assertLessEqual(len(str(b.get("data"))), 140)

    # ---------------------------------------------------------------- 写操作确认
    def test_107_write_tool_requires_screen_confirm_and_approve(self):
        self.assertTrue(self.eng.add_external_tool(self._light_spec())["ok"])
        res = self.eng._execute_local_tool_safe("light_set", {"on": True}, "owner")
        self.assertTrue(res.get("ok"), res)
        self.assertEqual(res.get("status"), "needs_confirmation")
        cid = res.get("confirm_id")
        self.assertTrue(cid)
        self.assertEqual(len(self.records), 0, "未确认前绝不能真的发 HTTP 请求")
        # 对端 origin 既不暴露也不能执行
        peer_schema = pet_agent.schema_map_for_origin("peer:b", self.eng)
        self.assertNotIn("light_set", peer_schema)
        denied = self.eng._execute_local_tool("light_set", {"on": True}, "peer:b")
        self.assertFalse(denied.get("ok"))
        self.assertEqual(len(self.records), 0)
        # 拒绝 → 不执行
        rej = self.eng.reject(cid)
        self.assertTrue(rej.get("ok"), rej)
        self.assertEqual(len(self.records), 0)
        # 再次发起并批准 → 真正执行
        res2 = self.eng._execute_local_tool_safe("light_set", {"on": True}, "owner")
        cid2 = res2.get("confirm_id")
        appr = self.eng.approve(cid2)
        self.assertTrue(appr.get("ok"), appr)
        self.assertEqual(len(self.records), 1)
        self.assertEqual(self.records[-1]["method"], "POST")
        self.assertEqual(self.records[-1]["path"], "/light")
        self.assertEqual(self.records[-1]["body"], {"on": True})
        result = appr.get("result") or {}
        self.assertTrue(result.get("ok"), appr)
        self.assertEqual(result.get("status"), 200)

    # ---------------------------------------------------------------- 真对话链路
    def test_108_chat_agent_calls_external_tool_and_nudges_when_mentioned(self):
        self.assertTrue(self.eng.add_external_tool(self._weather_spec())["ok"])
        # 点名外部工具时不能被板载温度快车道截胡（真云 #33 首轮暴露）
        self.assertIsNone(self.eng._reflex_owner("用外部工具 weather_now 查一下北京现在的天气，告诉我温度"))
        fc = self._call("c1", "weather_now", {"city": "北京"})
        seen_schemas: list[list[str]] = []

        def fake_req(cfg, key, messages, schemas, **kw):
            seen_schemas.append([s["function"]["name"] for s in schemas])
            return fc if len(seen_schemas) == 1 else self._say("北京现在 23 摄氏度，天气不错～")

        with mock.patch.object(pet_agent, "read_api_key", return_value="sk-fake-key-000"), \
             mock.patch.object(pet_agent, "request_completion", side_effect=fake_req):
            r = self.eng.chat_owner("查一下北京现在的天气", allow_reflex=False)
        self.assertEqual(r.get("mode"), "agent", r)
        self.assertIn("weather_now", r.get("tools_used") or [])
        self.assertIn("23", r.get("reply", ""))
        self.assertIn("weather_now", seen_schemas[0])
        self.assertEqual(self.records[-1]["query"]["city"], "北京")
        # 用户点名外部工具却 0 步直接回答 → 系统纠偏后真正调用
        self.records.clear()
        replies = [self._say("今天天气挺好的"), self._call("c2", "weather_now", {"city": "上海"}), self._say("上海 23 度～")]
        calls2: list[int] = []

        def fake_req2(*a, **kw):
            calls2.append(1)
            return replies[min(len(calls2) - 1, len(replies) - 1)]

        with mock.patch.object(pet_agent, "read_api_key", return_value="sk-fake-key-000"), \
             mock.patch.object(pet_agent, "request_completion", side_effect=fake_req2):
            r2 = self.eng.chat_owner("用 weather_now 查一下上海天气", allow_reflex=False)
        self.assertEqual(r2.get("mode"), "agent", r2)
        self.assertEqual(len(calls2), 3, "首答 0 步应被纠偏 1 次后调工具再收尾")
        self.assertIn("weather_now", r2.get("tools_used") or [])
        self.assertTrue(self.records and self.records[-1]["query"]["city"] == "上海")

    # ---------------------------------------------------------------- 管理入口
    def test_109_handle_action_and_snapshots(self):
        add = self.eng.handle_action({"op": "ext_tool_add", "ui_pid": 4321, "spec": self._weather_spec()})
        self.assertTrue(add.get("ok"), add)
        self.assertIn("weather_now", add.get("reply", ""))
        lst = self.eng.handle_action({"op": "ext_tools", "ui_pid": 4321})
        self.assertEqual(lst["count"], 1)
        self.assertEqual(lst["tools"][0]["name"], "weather_now")
        tl = self.eng.handle_action({"op": "tool_list", "ui_pid": 4321})
        self.assertEqual(tl["external_count"], 1)
        self.assertEqual(tl["external_tools"][0]["name"], "weather_now")
        snap = self.eng.tools_snapshot()
        self.assertEqual(snap["external_count"], 1)
        self.assertEqual(snap["count"], len(snap["builtin"]) + snap["external_count"])
        run = self.eng.handle_action({"op": "ext_tool_run", "ui_pid": 4321, "name": "weather_now", "args": {"city": "广州"}})
        self.assertTrue(run.get("ok"), run)
        self.assertIn("23", run.get("reply", ""))
        self.assertEqual(self.records[-1]["query"]["city"], "广州")
        # 写工具通过 ext_tool_run 也只进确认，不直接执行
        self.assertTrue(self.eng.handle_action({"op": "ext_tool_add", "spec": self._light_spec()})["ok"])
        before = len(self.records)
        w = self.eng.handle_action({"op": "ext_tool_run", "name": "light_set", "args": {"on": True}})
        self.assertEqual(w.get("status"), "needs_confirmation")
        self.assertEqual(len(self.records), before)
        tog = self.eng.handle_action({"op": "ext_tool_toggle", "name": "weather_now", "enabled": False})
        self.assertTrue(tog.get("ok"))
        self.assertFalse(tog["tool"]["enabled"])
        rem = self.eng.handle_action({"op": "ext_tool_remove", "name": "weather_now"})
        self.assertTrue(rem.get("ok"))
        self.assertEqual(self.eng.handle_action({"op": "ext_tools"})["count"], 1)

    def test_110_cli_ext_tool_local(self):
        import contextlib
        import io
        from dbridge import cli

        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            code = cli._cmd_ext_tool_local(str(self.ext_file), "add", json.dumps(self._weather_spec(), ensure_ascii=False), None, None, None)
        self.assertEqual(code, 0, buf.getvalue())
        self.assertIn("weather_now", buf.getvalue())
        buf2 = io.StringIO()
        with contextlib.redirect_stdout(buf2):
            code2 = cli._cmd_ext_tool_local(str(self.ext_file), "list", None, None, None, None)
        self.assertEqual(code2, 0)
        listed = json.loads(buf2.getvalue())
        self.assertEqual(listed["count"], 1)
        buf3 = io.StringIO()
        with contextlib.redirect_stdout(buf3):
            code3 = cli._cmd_ext_tool_local(str(self.ext_file), "run", None, "weather_now", None, '{"city":"深圳"}')
        self.assertEqual(code3, 0, buf3.getvalue())
        ran = json.loads(buf3.getvalue())
        self.assertTrue(ran.get("ok"), ran)
        self.assertEqual(self.records[-1]["query"]["city"], "深圳")
        buf4 = io.StringIO()
        with contextlib.redirect_stdout(buf4):
            code4 = cli._cmd_ext_tool_local(str(self.ext_file), "remove", None, "weather_now", None, None)
        self.assertEqual(code4, 0)
        self.assertEqual(self.eng.external_tools_snapshot()["count"], 0)
