#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""小屏 Agent 改造的聚焦测试：任务型定时、工具快照、只读任务工具白名单、本机接口。"""
from __future__ import annotations

import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parent))

from dbridge.pet_agent import PetEngine  # noqa: E402
from dbridge.pet_bridge import handle_pet_get, is_pet_local_path  # noqa: E402
from dbridge.pet_state import PetState  # noqa: E402


class FakeTaskState:
    def __init__(self):
        self.results = []
        self.turns = []

    def mark_schedule_result(self, key, ok, text=""):
        self.results.append((key, bool(ok), text))

    def record_turn(self, who, text):
        self.turns.append((who, text))


class TaskScheduleTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.state = PetState(str(Path(self.tmp.name) / "state_a.json"), name="果仔")

    def tearDown(self):
        self.tmp.cleanup()

    def test_01_task_fields_persist_and_public(self):
        now = time.time()
        res = self.state.add_schedule(
            "每天汇报状态",
            "daily",
            "08:00",
            now=now,
            prompt="汇报温度与内存",
            tool="",
        )
        self.assertTrue(res["ok"])
        pub = res["schedule"]
        self.assertEqual(pub["prompt"], "汇报温度与内存")
        self.assertEqual(pub["tool"], "")
        self.assertIsNone(pub["last_ok"])
        self.state.mark_schedule_result(pub["id"], True, "温度 44℃")
        again = [s for s in self.state.public_schedules() if s["id"] == pub["id"]][0]
        self.assertTrue(again["last_ok"])
        self.assertEqual(again["last_result"], "温度 44℃")
        self.assertEqual(again["last_ts"] > 0, True)

    def test_02_tool_schedule_keeps_safe_args_only(self):
        res = self.state.add_schedule(
            "定时拍照",
            "interval",
            every_min=60,
            tool="board_camera",
            args={"width": 320, "quality": 70, "evil": "rm -rf /"},
        )
        self.assertTrue(res["ok"])
        self.assertEqual(res["schedule"]["args"], {"width": 320, "quality": 70})
        self.assertEqual(res["schedule"]["every_min"], 60)

    def test_03_rejects_shell_tool_on_timer(self):
        res = self.state.add_schedule("危险任务", "daily", "09:00", tool="board_shell")
        self.assertFalse(res["ok"])
        self.assertIn("不支持", res["error"])

    def test_04_due_schedule_carries_prompt(self):
        now = time.time()
        res = self.state.add_schedule("巡检", "interval", every_min=30, now=now, prompt="检查温度")
        self.assertTrue(res["ok"])
        fired = self.state.due_schedules(now + 1801)
        self.assertEqual(len(fired), 1)
        self.assertEqual(fired[0]["prompt"], "检查温度")
        self.assertEqual(fired[0]["title"], "巡检")

    def test_05_run_task_executes_tool_and_records_result(self):
        state = FakeTaskState()
        called = []

        def fake_tool(name, args, origin):
            called.append((name, args, origin))
            return {"ok": True, "temperature_c": 44.2}

        engine = SimpleNamespace(
            state=state,
            _execute_local_tool_safe=fake_tool,
            _summarize_tool_result=lambda name, res: f"{name} ok",
            chat_owner=lambda prompt: {"ok": True, "reply": "汇报：" + prompt},
            _last_reply="",
            _last_message_id="",
            emit=lambda *a, **k: None,
        )
        PetEngine._run_schedule_task(engine, {"id": "s1", "title": "巡检", "tool": "board_sys", "args": {}})
        self.assertEqual(called[0][0], "board_sys")
        self.assertEqual(called[0][1], {"op": "info"})
        self.assertEqual(called[0][2], "owner")
        self.assertEqual(state.results[0][0], "s1")
        self.assertTrue(state.results[0][1])
        self.assertIn("巡检", engine._last_reply)

    def test_07_schedule_run_routes_and_spawns_task(self):
        calls = []

        class S:
            def public_schedules(self):
                return [{"id": "s1", "title": "巡检", "tool": "board_sys", "enabled": True}]

        engine = SimpleNamespace(
            touch_ui=lambda *a, **k: None,
            _drain_milestones=lambda: None,
            state=S(),
            _run_schedule_task=lambda sched: calls.append(sched["id"]),
            pending_for_ui=lambda: [],
        )
        res = PetEngine.handle_action(engine, {"op": "schedule_run", "id": "s1"})
        self.assertTrue(res["ok"])
        for _ in range(50):
            if calls:
                break
            time.sleep(0.01)
        self.assertEqual(calls, ["s1"])
        bad = PetEngine.handle_action(engine, {"op": "schedule_run", "id": "nope"})
        self.assertFalse(bad["ok"])

    def test_06_run_task_executes_prompt(self):
        state = FakeTaskState()
        engine = SimpleNamespace(
            state=state,
            _execute_local_tool_safe=lambda *a, **k: {},
            _summarize_tool_result=lambda *a, **k: "",
            chat_owner=lambda prompt, wait_s=0.0, allow_reflex=True: {"ok": True, "reply": "收到：" + prompt},
            _last_reply="",
            _last_message_id="",
            emit=lambda *a, **k: None,
        )
        PetEngine._run_schedule_task(engine, {"id": "s2", "title": "汇报", "prompt": "报温度"})
        self.assertEqual(state.results[0][0], "s2")
        self.assertIn("报温度", engine._last_reply)
        self.assertEqual(state.turns[0][0], "[定时任务]")


class LocalEndpointTests(unittest.TestCase):
    def test_01_tools_and_tasks_paths_are_local(self):
        self.assertTrue(is_pet_local_path("/pet/tools"))
        self.assertTrue(is_pet_local_path("/pet/tasks"))
        self.assertFalse(is_pet_local_path("/pet/other"))

    def test_02_get_returns_snapshots(self):
        engine = SimpleNamespace(
            tools_snapshot=lambda: {"ok": True, "builtin": [{"name": "board_sys"}], "tools": [], "count": 1},
            tasks_snapshot=lambda: {"ok": True, "tasks": [{"id": "s1"}], "now": 1.0},
        )
        agent = SimpleNamespace(pet_engine=engine)
        code, body = handle_pet_get(agent, "/pet/tools", "")
        self.assertEqual(code, 200)
        self.assertEqual(body["count"], 1)
        code, body = handle_pet_get(agent, "/pet/tasks", "")
        self.assertEqual(code, 200)
        self.assertEqual(body["tasks"][0]["id"], "s1")


if __name__ == "__main__":
    unittest.main(verbosity=2)
