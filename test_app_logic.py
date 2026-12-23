"""设备桥板端可视化应用的纯逻辑测试（自然语言解析、结果/错误格式化）。"""
import copy
import importlib.util
import sys
import types
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent
# 单仓布局：根目录 app/ 已是合并版松果灵宠（PineaPet）；历史 DeviceBridge 2.x 前台应用保留在 device_bridge/app/
APP_DIR = ROOT / "device_bridge" / "app"


def load_app_module():
    for name in (
        "maix",
        "maix.app",
        "maix.audio",
        "maix.display",
        "maix.image",
        "maix.touchscreen",
        "maix.sensevoice",
    ):
        sys.modules.setdefault(name, types.ModuleType(name))
    maix = sys.modules["maix"]
    for sub in ("app", "audio", "display", "image", "touchscreen", "sensevoice"):
        setattr(maix, sub, sys.modules[f"maix.{sub}"])
    sys.modules["maix.app"].get_sys_config_kv = lambda *a, **k: "0"
    sys.modules["maix.app"].set_sys_config_kv = lambda *a, **k: None
    sys.modules["maix.app"].need_exit = lambda: False
    spec = importlib.util.spec_from_file_location("device_bridge_app_main", APP_DIR / "main.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


app = load_app_module()


class ParseCommandTests(unittest.TestCase):
    def check(self, phrases, expected):
        for phrase in phrases:
            with self.subTest(phrase=phrase):
                self.assertEqual(app.parse_command(phrase), expected, phrase)

    def test_ping(self):
        self.check(
            ["测试", "测试一下", "在吗？", "ping", "PING 对端", "检查连接", "对端怎么样", "连通吗", "在线吗", "状态"],
            "ping",
        )

    def test_info(self):
        self.check(
            ["系统信息", "看一下设备信息", "内存还有多少", "温度多少", "详细信息", "系统状态", "主机名是什么"],
            "info",
        )

    def test_capture(self):
        self.check(["拍照", "拍张照片", "帮我拍一张", "拍个照", "打开摄像头", "看看对端画面", "来一张", "拍一下吧"], "capture")

    def test_led(self):
        self.check(["开灯", "把灯打开", "打开对端灯", "点亮对端", "把对面的灯开一下", "别关灯"], "led_on")
        self.check(["关灯", "把灯关掉", "关掉对端的灯", "熄灭", "灯关了", "不要开灯"], "led_off")

    def test_refresh_repeat_exit_unknown(self):
        self.check(["刷新", "刷新状态", "重新检测", "更新状态"], "refresh")
        self.check(["再来一次", "再试一次", "重试", "重复刚才的"], "repeat")
        self.check(["退出", "退出应用", "关闭应用"], "exit")
        self.check(["今天天气不错", "讲个笑话", "", "   "], "unknown")

    def test_punctuation_and_spaces(self):
        self.assertEqual(app.parse_command("  拍 张 照 片！ "), "capture")
        self.assertEqual(app.parse_command("测 试 一 下。"), "ping")

    def test_ai_auto_command(self):
        self.check(["AI互聊", "ai互聊", "AI 互聊", "让两个AI聊起来", "你们聊聊", "互相聊天", "AI对话"], "ai_auto")

    def test_parse_ai_message(self):
        cases = {
            "问对端AI：你好": "你好",
            "问对端AI：今天天气怎么样？": "今天天气怎么样？",
            "问一下对端的AI，讲个笑话": "讲个笑话",
            "对端AI，推荐一个拍照姿势": "推荐一个拍照姿势",
            "跟对端的AI说晚安": "晚安",
            "跟对端AI讲个笑话": "讲个笑话",
            "问对端：你好": "你好",
            "问一下对面天气": "天气",
            "跟对面说早上好": "早上好",
            "AI对话：你好": "你好",
            "ai聊天 讲个故事": "讲个故事",
            "AI对话": "",
            " 问 对端 AI ： 你好 ": "你好",
        }
        for phrase, expected in cases.items():
            with self.subTest(phrase=phrase):
                self.assertEqual(app.parse_ai_message(phrase), expected)
        for phrase in ("AI互聊", "拍照", "退出", "测试对端", "对端怎么样", "今天天气不错", ""):
            with self.subTest(phrase=phrase):
                self.assertIsNone(app.parse_ai_message(phrase))


class ActionAndFormatTests(unittest.TestCase):
    def test_alias(self):
        self.assertEqual(app.tool_alias("b", "camera.capture"), "b_camera_capture")
        self.assertEqual(app.tool_alias("a", "sys.info"), "a_sys_info")

    def test_build_action(self):
        action = app.build_action("capture")
        self.assertEqual(action["tool"], "camera.capture")
        self.assertTrue(action["args"]["inline"])
        self.assertIsNone(app.build_action("unknown"))

    def test_ping_format(self):
        title, body = app.format_payload("ping", {"pong": True, "device": "b"}, peer="b", elapsed_ms=123)
        self.assertEqual(title, "对端 b 在线")
        self.assertIn("123", body)

    def test_info_format(self):
        title, body = app.format_payload(
            "info",
            {
                "device": "b",
                "hostname": "maixcam2-943c",
                "machine": "aarch64",
                "mem_total_mb": 457.0,
                "mem_available_mb": 210.5,
                "temperature_c": 46.2,
                "uptime_s": 3725,
                "python": "3.13.2",
                "simulated": False,
            },
        )
        self.assertEqual(title, "对端 b 系统信息")
        self.assertIn("maixcam2-943c", body)
        self.assertIn("210/457MB", body)
        self.assertIn("46.2℃", body)
        self.assertIn("1小时2分", body)

    def test_led_format(self):
        self.assertEqual(app.format_payload("led_on", {"on": True, "device": "b"})[0], "对端 b 的灯已打开")
        self.assertEqual(app.format_payload("led_off", {"on": False, "device": "b"})[0], "对端 b 的灯已关闭")

    def test_capture_format(self):
        title, body = app.format_payload(
            "capture", {"device": "b", "width": 320, "height": 240, "bytes": 1827, "image_base64": "abc"}
        )
        self.assertEqual(title, "对端 b 拍照成功")
        self.assertIn("320×240", body)
        self.assertNotIn("未收到", body)
        _title, body2 = app.format_payload("capture", {"device": "b", "width": 320, "height": 240, "bytes": 1827})
        self.assertIn("未收到", body2)

    def test_error_format(self):
        self.assertEqual(
            app.format_error_text("ERROR[unavailable]: cannot reach hub")[0], "对端当前离线"
        )
        self.assertEqual(app.format_error_text("ERROR[timeout]: slow")[0], "对端响应超时")
        self.assertEqual(app.format_error_text("ERROR[unknown_tool]: x")[0], "对端工具未配置")
        title, body = app.format_error_text("ERROR[tool_error]: camera failed")
        self.assertEqual(title, "对端执行失败")
        self.assertIn("camera failed", body)
        title, body = app.format_error_text(app.HarnessError("ERROR[forbidden]: denied"))
        self.assertEqual(title, "调用被拒绝")
        self.assertTrue(body)

    def test_error_format_direct(self):
        title, body = app.format_error_text("ERROR[unavailable]: cannot reach", mode="direct")
        self.assertEqual(title, "对端未连通")
        self.assertIn("同一个 Wi-Fi/热点", body)
        self.assertNotIn("电脑中继", body)
        title, body = app.format_error_text("ERROR[forbidden]: denied", mode="direct")
        self.assertEqual(title, "调用被拒绝")
        self.assertIn("direct-setup", body)
        title, body = app.format_error_text("ERROR[unknown_tool]: missing", mode="direct")
        self.assertEqual(title, "对端工具未配置")
        self.assertIn("direct-setup", body)

    def test_direct_mode_ui_state_and_refresh(self):
        bridge = app.BridgeApp()
        ui = {
            "ok": True,
            "device_id": "a",
            "mode": "direct",
            "hub_online": False,
            "link_online": True,
            "peers": ["b"],
            "harness_tools": ["b_ping"],
        }
        bridge._apply_agent_status({"device_id": "a", "mode": "direct"}, ui)
        self.assertEqual(bridge.mode, "direct")
        self.assertTrue(bridge.hub_online)
        self.assertEqual(bridge.peer_id, "b")

        bridge._handle_refresh_done(
            {"device_id": "a"},
            ui,
            "b",
            "ok",
            {"pong": True, "device": "b"},
            12,
            False,
        )
        self.assertEqual(bridge.message_title, "状态已刷新")
        self.assertIn("链路正常", bridge.message_body)
        self.assertNotIn("中继 PC", bridge.message_body)

        offline_ui = dict(ui, link_online=False)
        bridge2 = app.BridgeApp()
        bridge2._handle_refresh_done(
            {"device_id": "a"},
            offline_ui,
            "b",
            "error",
            app.HarnessError("ERROR[unavailable]: cannot reach http://192.168.43.11:17800/call"),
            None,
            False,
        )
        self.assertEqual(bridge2.mode, "direct")
        self.assertEqual(bridge2.message_title, "直连链路未连通")
        self.assertIn("同一个 Wi-Fi/热点", bridge2.message_body)
        self.assertFalse(bridge2.peer_online)
        self.assertFalse(bridge2.hub_online)

        # 旧的 Hub 模式保持原显示逻辑
        bridge3 = app.BridgeApp()
        bridge3._apply_agent_status(
            {"device_id": "a"},
            {"ok": True, "device_id": "a", "mode": "hub", "hub_online": True, "peers": ["b"]},
        )
        self.assertEqual(bridge3.mode, "hub")
        self.assertTrue(bridge3.hub_online)

    def test_error_format_ai(self):
        title, body = app.format_error_text("ERROR[ai_config]: 未配置个人 API Key，请运行 dbridge set-ai-key")
        self.assertEqual(title, "AI 服务未配置")
        self.assertIn("set-ai-key", body)
        title, body = app.format_error_text("ERROR[ai_config]:", mode="direct")
        self.assertEqual(title, "AI 服务未配置")
        self.assertIn("set-ai-key", body)
        title, body = app.format_error_text("ERROR[ai_auth]: AI 服务鉴权失败（HTTP 401），请检查个人 API Key", mode="direct")
        self.assertEqual(title, "AI 服务鉴权失败")
        self.assertIn("API Key", body)
        self.assertEqual(app.format_error_text("ERROR[ai_timeout]: slow")[0], "AI 响应超时")
        title, body = app.format_error_text("ERROR[ai_error]: 无法连接 AI 服务")
        self.assertEqual(title, "AI 调用失败")
        self.assertIn("无法连接", body)

        local = app.local_ai_error(app.HarnessError("ERROR[ai_config]: 未配置个人 API Key"))
        self.assertIsInstance(local, app.AppError)
        self.assertIn("本端 AI 未配置", str(local))
        self.assertIn("本端 AI 鉴权失败", str(app.local_ai_error(app.HarnessError("ERROR[ai_auth]: denied"))))
        self.assertIn("超时", str(app.local_ai_error(app.HarnessError("ERROR[ai_timeout]: slow"))))

    def test_ai_chat_format(self):
        title, body = app.format_payload("ai_chat", {"reply": "你好呀", "device": "b"})
        self.assertEqual(title, "对端 b 的 AI 回复")
        self.assertEqual(body, "你好呀")
        title2, body2 = app.format_payload("ai_chat", {"reply": "", "device": "b"})
        self.assertEqual(title2, "对端 b 的 AI 回复")
        self.assertIn("空内容", body2)

    def test_humanize_uptime(self):
        self.assertEqual(app.humanize_uptime(42), "42秒")
        self.assertEqual(app.humanize_uptime(125), "2分钟")
        self.assertEqual(app.humanize_uptime(3600 + 120), "1小时2分")
        self.assertEqual(app.humanize_uptime(None), "未知")


class FakeAIClient:
    def __init__(self):
        self.calls = []
        self.local_calls = []
        self.local_responses = []
        self.peer_responses = []
        self.local_error = None
        self.peer_error = None

    def ensure_agent(self):
        return {"ok": True, "device_id": "a", "mode": "direct"}

    def ui_status(self):
        return {
            "ok": True,
            "device_id": "a",
            "mode": "direct",
            "hub_online": False,
            "link_online": True,
            "peers": ["b"],
            "harness_tools": ["b_ai_chat", "b_ping"],
        }

    def call_peer(self, peer, tool, args):
        self.calls.append((peer, tool, copy.deepcopy(args)))
        if self.peer_error is not None:
            raise self.peer_error
        return self.peer_responses.pop(0), 7

    def local_ai_chat(self, message, history=None, max_tokens=None):
        self.local_calls.append((message, list(history or [])))
        if self.local_error is not None:
            raise self.local_error
        return {"reply": self.local_responses.pop(0), "device": "a"}


class BridgeAppAITests(unittest.TestCase):
    def _make_bridge(self, client):
        bridge = app.BridgeApp()
        bridge.client = client
        bridge._apply_agent_status({"device_id": "a", "mode": "direct"}, client.ui_status())
        bridge._start_worker = lambda target, *args: target(*args)
        return bridge

    def test_ai_chat_voice_and_history_and_repeat(self):
        fake = FakeAIClient()
        fake.peer_responses = [{"reply": "你好呀，我是对端 AI", "device": "b"}, {"reply": "继续说", "device": "b"}, {"reply": "重复结果", "device": "b"}]
        bridge = self._make_bridge(fake)
        bridge._handle_text_command("问对端AI：你好")
        bridge.advance()
        self.assertEqual(len(fake.calls), 1)
        peer, tool, args = fake.calls[0]
        self.assertEqual((peer, tool), ("b", "ai.chat"))
        self.assertEqual(args["message"], "你好")
        self.assertEqual(args["history"], [])
        self.assertEqual(bridge.message_title, "对端 b 的 AI 回复")
        self.assertEqual(bridge.message_body, "你好呀，我是对端 AI")
        self.assertTrue(bridge.peer_online)
        self.assertTrue(bridge.hub_online)
        self.assertEqual(len(bridge.ai_history), 2)
        self.assertEqual(bridge.ai_history[0]["role"], "user")
        self.assertEqual(bridge.ai_history[1]["role"], "assistant")

        bridge._handle_text_command("问对端AI：继续聊")
        bridge.advance()
        self.assertEqual(len(fake.calls), 2)
        args2 = fake.calls[1][2]
        self.assertEqual(args2["message"], "继续聊")
        self.assertEqual(len(args2["history"]), 2)
        self.assertEqual(args2["history"][0]["content"], "你好")
        self.assertEqual(args2["history"][1]["content"], "你好呀，我是对端 AI")
        self.assertEqual(len(bridge.ai_history), 4)

        bridge._handle_text_command("再来一次")
        bridge.advance()
        self.assertEqual(len(fake.calls), 3)
        self.assertEqual(fake.calls[2][2]["message"], "继续聊")
        self.assertEqual(bridge.message_body, "重复结果")

    def test_ai_chat_empty_prompt_and_errors(self):
        fake = FakeAIClient()
        bridge = self._make_bridge(fake)
        bridge._handle_text_command("AI对话")
        self.assertEqual(bridge.message_title, "要问对端 AI 什么？")
        self.assertEqual(fake.calls, [])

        fake.peer_responses = []
        fake.peer_error = app.HarnessError("ERROR[ai_auth]: AI 服务鉴权失败（HTTP 401），请检查个人 API Key")
        bridge._handle_text_command("问对端AI：hello")
        bridge.advance()
        self.assertEqual(bridge.busy_kind, None)
        self.assertEqual(bridge.message_title, "AI 服务鉴权失败")
        self.assertIn("API Key", bridge.message_body)

        fake.peer_error = app.HarnessError("ERROR[ai_config]: key missing")
        bridge._handle_text_command("问对端AI：hello2")
        bridge.advance()
        self.assertEqual(bridge.message_title, "AI 服务未配置")

    def test_ai_auto_two_rounds_history_and_final(self):
        fake = FakeAIClient()
        fake.local_responses = ["A1", "A2"]
        fake.peer_responses = [
            {"reply": "B1", "device": "b"},
            {"reply": "B2", "device": "b"},
        ]
        bridge = self._make_bridge(fake)
        bridge.start_action("ai_auto", source="button")
        bridge.advance()
        self.assertEqual(bridge.busy_kind, None)
        self.assertEqual(bridge.message_title, "AI 互聊完成 · 2 轮")
        self.assertEqual(bridge.message_body, "B2")
        self.assertEqual(len(fake.local_calls), 2)
        self.assertEqual(len(fake.calls), 2)
        self.assertEqual(fake.local_calls[0][1], [])
        self.assertTrue(fake.calls[0][2]["message"] == "A1")
        self.assertEqual(fake.calls[0][2]["history"], [])
        self.assertEqual(
            fake.local_calls[1][1],
            [{"role": "assistant", "content": "A1"}, {"role": "user", "content": "B1"}],
        )
        self.assertEqual(fake.calls[1][2]["message"], "A2")
        self.assertEqual(
            fake.calls[1][2]["history"],
            [{"role": "user", "content": "A1"}, {"role": "assistant", "content": "B1"}],
        )
        self.assertEqual(bridge.last_action["kind"], "ai_auto")
        self.assertTrue(bridge.peer_online)

    def test_ai_auto_local_error_and_peer_error(self):
        fake = FakeAIClient()
        fake.local_error = app.HarnessError("ERROR[ai_config]: 未配置个人 API Key")
        bridge = self._make_bridge(fake)
        bridge.start_action("ai_auto", source="button")
        bridge.advance()
        self.assertEqual(bridge.busy_kind, None)
        self.assertEqual(bridge.message_title, "本端 AI 不可用")
        self.assertIn("本端 AI 未配置", bridge.message_body)
        self.assertEqual(fake.calls, [])

        fake2 = FakeAIClient()
        fake2.local_responses = ["A1"]
        fake2.peer_error = app.HarnessError("ERROR[ai_timeout]: slow")
        bridge2 = self._make_bridge(fake2)
        bridge2.start_action("ai_auto", source="voice", text="AI互聊")
        bridge2.advance()
        self.assertEqual(bridge2.busy_kind, None)
        self.assertEqual(bridge2.message_title, "AI 响应超时")

    def test_ai_auto_repeat_command(self):
        fake = FakeAIClient()
        fake.local_responses = ["A1", "A2", "A3", "A4"]
        fake.peer_responses = [
            {"reply": "B1", "device": "b"},
            {"reply": "B2", "device": "b"},
            {"reply": "B3", "device": "b"},
            {"reply": "B4", "device": "b"},
        ]
        bridge = self._make_bridge(fake)
        bridge._handle_text_command("AI互聊")
        bridge.advance()
        self.assertEqual(len(fake.local_calls), 2)
        bridge._handle_text_command("再来一次")
        bridge.advance()
        self.assertEqual(len(fake.local_calls), 4)
        self.assertEqual(bridge.message_body, "B4")


class FakeCanvas:
    """记录绘制调用的假画布（只验证渲染不崩溃与产出文字，不做像素比较）。"""

    def __init__(self):
        self.calls = {"rect": 0, "line": 0, "circle": 0, "string": 0, "image": 0}

    def draw_rect(self, *a, **k):
        self.calls["rect"] += 1

    def draw_line(self, *a, **k):
        self.calls["line"] += 1

    def draw_circle(self, *a, **k):
        self.calls["circle"] += 1

    def draw_string(self, *a, **k):
        self.calls["string"] += 1

    def draw_image(self, *a, **k):
        self.calls["image"] += 1


def _rect_overlap(a, b):
    ax, ay, aw, ah = a
    bx, by, bw, bh = b
    return ax < bx + bw and bx < ax + aw and ay < by + bh and by < ay + ah


class SmallScreenLayoutTests(unittest.TestCase):
    """DeviceBridge 2.0 的小屏热区布局与补光单键状态机。"""

    def _make_bridge(self):
        bridge = app.BridgeApp()
        bridge._apply_agent_status({"device_id": "a", "mode": "direct"}, {"device_id": "a", "mode": "direct", "peer_id": "b"})
        self.workers = []
        bridge._start_worker = lambda target, *args: self.workers.append((target, args))
        return bridge

    def test_60_hotspots_inside_screen_and_no_overlap(self):
        rects = [("tab_" + key, rect) for key, rect in app.TAB_RECTS.items()]
        rects += [
            ("log", app.CHAT_LOG_RECT),
            ("mic", app.CHAT_MIC_RECT),
            ("side", app.CHAT_SIDE_RECT),
            ("more", app.CHAT_MORE_RECT),
        ]
        rects += [("chip%d" % i, r) for i, r in enumerate(app.CHAT_CHIP_RECTS)]
        rects += [("live_%s" % k, r) for k, r in app.LIVE_CTRL_RECTS.items()]
        rects += [("tool%d" % i, r) for i, r in enumerate(app.TOOL_CARD_RECTS)]
        rects += [("task%d" % i, r) for i, r in enumerate(app.TASK_ROWS)]
        rects += [("task_new", app.TASK_NEW_RECT)]
        rects += [("dev%d" % i, r) for i, r in enumerate(app.DEV_CARD_RECTS + app.DEV_BTN_RECTS)]
        rects += [("sheet_l", app.SHEET_BTN_L), ("sheet_r", app.SHEET_BTN_R)]
        for name, (x, y, w, h) in rects:
            self.assertGreaterEqual(x, 0, name)
            self.assertGreaterEqual(y, 0, name)
            self.assertLessEqual(x + w, app.SCREEN_W, name)
            self.assertLessEqual(y + h, app.SCREEN_H, name)
            self.assertGreaterEqual(h, 44, f"{name} 热区高度不足 44px")
        tabs = [r for _k, r in app.TAB_RECTS.items()]
        for i in range(len(tabs)):
            for j in range(i + 1, len(tabs)):
                self.assertFalse(_rect_overlap(tabs[i], tabs[j]), "页签重叠")
        chat_rects = [r for _n, r in rects[:8]]
        for i in range(len(chat_rects)):
            for j in range(i + 1, len(chat_rects)):
                self.assertFalse(_rect_overlap(chat_rects[i], chat_rects[j]), "对话页热区重叠")
        x, y, w, h = app.PET_BTN_RECT
        self.assertTrue(x <= x + w // 2 <= x + w and y <= y + h // 2 <= y + h)

    def test_61_touch_each_tool_card_maps_to_kind(self):
        bridge = self._make_bridge()
        bridge.tab = "tools"
        seen = []
        bridge.start_action = lambda kind, source="button", text="", remember=True, message=None: seen.append((kind, source))
        for i, (kind, _title, _desc, _risk) in enumerate(app.TOOL_ITEMS[:5]):
            x, y, w, h = app.TOOL_CARD_RECTS[i]
            bridge.handle_touch(x + w // 2, y + h // 2, True, False)
        self.assertEqual(seen, [(k, "button") for k, _t, _d, _r in app.TOOL_ITEMS[:5]])
        x, y, w, h = app.TOOL_CARD_RECTS[5]
        bridge.handle_touch(x + w // 2, y + h // 2, True, False)
        self.assertEqual(bridge.sheet.get("kind"), "ai_chat")
        bridge.sheet = None
        bridge.tool_page = 1
        x, y, w, h = app.TOOL_CARD_RECTS[0]
        bridge.handle_touch(x + w // 2, y + h // 2, True, False)
        self.assertEqual(seen[-1][0], "refresh")

    def test_62_touch_pet_exit_and_confirm_sheet(self):
        bridge = self._make_bridge()
        x, y, w, h = app.PET_BTN_RECT
        bridge.handle_touch(x + w // 2, y + h // 2, True, False)
        self.assertEqual(bridge.next_app, "pineapet")
        self.assertTrue(bridge.stop)
        bridge2 = self._make_bridge()
        bridge2.tab = "dev"
        x, y, w, h = app.DEV_BTN_RECTS[2]
        bridge2.handle_touch(x + 20, y + 20, True, False)
        self.assertEqual(bridge2.sheet.get("kind"), "confirm_exit")
        bridge2.handle_touch(app.SHEET_BTN_L[0] + 10, app.SHEET_BTN_L[1] + 10, True, False)
        self.assertIsNone(bridge2.sheet)
        self.assertFalse(bridge2.stop)
        bridge2.handle_touch(x + 20, y + 20, True, False)
        bridge2.handle_touch(app.SHEET_BTN_R[0] + 10, app.SHEET_BTN_R[1] + 10, True, False)
        self.assertTrue(bridge2.stop)

    def test_63_led_toggle_is_single_button_state_machine(self):
        bridge = self._make_bridge()
        bridge.voice.state = "ready"
        self.assertFalse(bridge.led_on)
        bridge.start_action("led_toggle")
        self.assertTrue(bridge.led_on)
        self.assertEqual(self.workers[-1][1][0]["kind"], "led_on")
        bridge.busy_kind = None
        bridge.start_action("led_toggle")
        self.assertFalse(bridge.led_on)
        self.assertEqual(self.workers[-1][1][0]["kind"], "led_off")

    def test_64_led_state_syncs_with_result_and_rolls_back_on_failure(self):
        bridge = self._make_bridge()
        bridge.led_on = True  # 乐观切换为「打开」
        act = {"kind": "led_on", "tool": "led.set", "args": {"on": True}, "label": "打开对端灯"}
        bridge.results.put(("action_ok", act, {"on": False, "device": "b"}, 18, "button", "b", None))
        bridge.busy_kind = "call"
        bridge.advance()
        self.assertFalse(bridge.led_on)  # 以对端回报为准
        self.assertIn("关闭", bridge.message_title)

        act2 = {"kind": "led_off", "tool": "led.set", "args": {"on": False}, "label": "关闭对端灯"}
        bridge.led_on = False
        bridge.results.put(("action_fail", act2, "对端超时", "button"))
        bridge.busy_kind = "call"
        bridge.advance()
        self.assertTrue(bridge.led_on)  # 失败回滚乐观切换

        class HarnessError(Exception):
            raw = {"code": "timeout", "message": "timeout"}

        act3 = {"kind": "led_on", "tool": "led.set", "args": {"on": True}, "label": "打开对端灯"}
        bridge.led_on = True
        bridge.results.put(("action_harness_error", act3, HarnessError("timeout"), "button"))
        bridge.busy_kind = "call"
        bridge.advance()
        self.assertFalse(bridge.led_on)

    def test_65_render_all_states_without_error(self):
        bridge = self._make_bridge()
        bridge.voice.state = "ready"
        fake_img = types.SimpleNamespace(Color=types.SimpleNamespace(from_rgb=lambda *rgb: rgb))
        saved = (app.image, app._PALETTE)
        app.image = fake_img
        app._PALETTE = None
        try:
            states = []
            c = FakeCanvas(); bridge.render(c); states.append(("idle", c))
            bridge.busy_kind = "call"; bridge.busy_label = "正在测试连通"; c = FakeCanvas(); bridge.render(c); states.append(("busy", c))
            bridge.busy_kind = None
            bridge.recording = True; bridge.record_started = 0.0; bridge.record_seconds = 0.0; c = FakeCanvas(); bridge.render(c); states.append(("rec", c))
            bridge.recording = False
            bridge.led_on = True; bridge.voice_text = "拍张照片"; bridge.message_title = "对端 b 拍照完成"; bridge.message_body = "已收到对端画面：320×240，约 18 KB，耗时 420 ms。"; bridge.preview_path = ""; c = FakeCanvas(); bridge.render(c); states.append(("led_on", c))
            for name, canvas in states:
                self.assertGreater(canvas.calls["string"], 8, f"{name} 状态未见文字绘制")
                self.assertGreater(canvas.calls["rect"], 4, f"{name} 状态未见卡片绘制")
        finally:
            app.image, app._PALETTE = saved


if __name__ == "__main__":
    unittest.main(verbosity=2)