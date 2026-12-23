"""松果灵宠前台 UI、device_bridge 联动与安装脚本远端逻辑的本地测试（不连开发板）。

运行：python -B pineapet/test_pet_ui.py -v
"""
from __future__ import annotations

import importlib.util
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import types
import unittest
from pathlib import Path
from types import SimpleNamespace

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
# 兼容开发包布局（<ROOT>/device_bridge/app）与 device-bridge 独立仓库布局（<ROOT>/app）
DB_DIR = ROOT / "device_bridge" if (ROOT / "device_bridge" / "app" / "main.py").is_file() else ROOT
for _p in (str(HERE / "tools"), str(DB_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import preview_mock  # noqa: E402

spec = importlib.util.spec_from_file_location("pineapet_app_main", HERE / "app" / "main.py")
pet_main = importlib.util.module_from_spec(spec)
spec.loader.exec_module(pet_main)

pet_main.M_IMG = preview_mock.MockImageModule
pet_main.load_fonts()


def _load_bridge_app_module():
    for name in (
        "maix", "maix.app", "maix.audio", "maix.display", "maix.image",
        "maix.touchscreen", "maix.sensevoice",
    ):
        sys.modules.setdefault(name, types.ModuleType(name))
    maix = sys.modules["maix"]
    for sub in ("app", "audio", "display", "image", "touchscreen", "sensevoice"):
        setattr(maix, sub, sys.modules[f"maix.{sub}"])
    sys.modules["maix.app"].get_sys_config_kv = lambda *a, **k: "0"
    sys.modules["maix.app"].set_sys_config_kv = lambda *a, **k: None
    sys.modules["maix.app"].need_exit = lambda: False
    s = importlib.util.spec_from_file_location("device_bridge_main_for_pet", DB_DIR / "app" / "main.py")
    mod = importlib.util.module_from_spec(s)
    s.loader.exec_module(mod)
    return mod


db_app = _load_bridge_app_module()


def rects_overlap(a, b):
    ax, ay, aw, ah = a
    bx, by, bw, bh = b
    return ax < bx + bw and bx < ax + aw and ay < by + bh and by < ay + ah


def center(rect):
    x, y, w, h = rect
    return x + w // 2, y + h // 2


class FakeRecorder:
    def __init__(self):
        self._pcm = b"\x00\x01" * 16000

    def reset(self, flag):
        pass

    def record(self, n):
        return self._pcm

    def finish(self):
        pass


class PureLogicTests(unittest.TestCase):
    def test_01_parse_pet_command_branches(self):
        cases = [
            ("退出宠物", "exit"),
            ("返回首页", "exit"),
            ("打开设备桥", "switch_bridge"),
            ("设备桥状态怎么样", "chat"),  # 绝不误判成跳转
            ("云端识图看看桌上有什么", "vision_start"),
            ("拍照", "photo"),              # 本地拍照，不混淆为云端
            ("拍张照片", "photo"),
            ("让对端查一下温度", "delegate"),
            ("给对端传话：今天开心吗", "social"),
            ("去串门", "social"),
            ("送 15 枚松果", "social"),
            ("夸夸朋友", "social"),
            ("喂蛋糕", "care"),
            ("喂食", "care"),
            ("摸头", "care"),
            ("玩耍", "care"),
            ("训练", "care"),
            ("起床", "care"),
            ("睡觉", "care"),
            ("朗读一下", "speak"),
            ("换个名字", "cycle_name"),
            ("帮我查一下内存并清理临时缓存", "chat"),
        ]
        for phrase, expected_kind in cases:
            with self.subTest(phrase=phrase):
                self.assertEqual(pet_main.parse_pet_command(phrase)["kind"], expected_kind, phrase)

        g = pet_main.parse_pet_command("送 25 枚松果")
        self.assertEqual((g["social_kind"], g["nuts"]), ("gift", 25))
        g2 = pet_main.parse_pet_command("送 999 枚松果")
        self.assertEqual(g2["nuts"], 30)  # 单次上限 30

    def test_02_wrap_lines_and_hit_rect(self):
        lines = pet_main.wrap_lines("这是一段非常非常长的中文对话内容用来测试自动换行以及超长截断省略号功能是否正常", 140, font="pet14", max_lines=2)
        self.assertLessEqual(len(lines), 2)
        self.assertTrue(lines[-1].endswith("…") or len(lines[-1]) <= 12)
        self.assertTrue(lines[0])
        short = pet_main.wrap_lines("你好呀", 300, font="pet14", max_lines=2)
        self.assertEqual(short, ["你好呀"])
        self.assertTrue(pet_main.hit_rect(0, 0, (0, 0, 10, 10)))
        self.assertFalse(pet_main.hit_rect(10, 5, (0, 0, 10, 10)))

    def test_03_rects_disjoint_and_in_screen(self):
        for name, (x, y, w, h) in pet_main.RECTS.items():
            self.assertGreaterEqual(x, 0, name)
            self.assertGreaterEqual(y, 0, name)
            self.assertLessEqual(x + w, pet_main.SCREEN_W, name)
            self.assertLessEqual(y + h, pet_main.SCREEN_H, name)
        keys = [k for k in pet_main.RECTS if k not in ("dialog_card", "speak")]
        for i, k1 in enumerate(keys):
            for k2 in keys[i + 1:]:
                self.assertFalse(rects_overlap(pet_main.RECTS[k1], pet_main.RECTS[k2]), f"{k1} 与 {k2} 热区重叠")
        for k, r in pet_main.RECTS.items():
            if k not in ("inbox_btn", "close_preview", "stats_card"):
                self.assertFalse(rects_overlap(pet_main.PET_HIT_RECT, r), f"宠物热区与 {k} 重叠")


class UIBehaviorTests(unittest.TestCase):
    def setUp(self):
        self.ui = pet_main.PetApp()
        self.calls = []
        self.stub_response = {"ok": True, "reply": "好耶", "message_id": "m-default"}

        def fake_action(body, timeout=15.0):
            self.calls.append(body)
            return self.stub_response

        self.ui.client.pet_action = fake_action
        self.ui.client.pet_get = lambda path, timeout=3.0: {"ok": True}
        self.ui.client.ensure_agent = lambda timeout=10.0: True

    def _flush_worker(self, timeout=2.0):
        t0 = time.monotonic()
        while self.ui.busy_op is not None and time.monotonic() - t0 < timeout:
            self.ui.advance()
            time.sleep(0.02)
        self.ui.advance()

    def test_10_advance_consumes_mixed_queue_and_dedups_reply(self):
        # 覆盖此前「非 asr_done 项塞回队列导致永远不消费」的回归场景
        self.ui._inbox.put(("status", {
            "ok": True,
            "pet": {"name": "测试栗", "level": 6, "form": 2, "mood_face": "happy", "unread": 2},
            "bridge": {"peers": ["b"], "mode": "direct"},
            "ai": {"configured": False},
            "pending": [],
        }))
        self.ui._inbox.put(("result", "测试动作", {"ok": True, "reply": "HTTP 返回的回答", "message_id": "mid-1"}, None))
        self.ui._inbox.put(("events", {
            "events": [
                {"seq": 11, "type": "reply", "reply": "事件重复推送的回答", "message_id": "mid-1"},
                {"seq": 12, "type": "growth", "kind": "level_up", "level": 7, "new_stage": "松果精灵"},
            ],
            "last_seq": 12,
            "pending": [],
        }))
        self.ui.advance()
        self.assertTrue(self.ui.connected)
        self.assertEqual(self.ui.pet["name"], "测试栗")
        self.assertEqual(self.ui.target_peer, "b")
        # message_id=mid-1 只展示一次；之后 level_up 事件把对话切到升级提示
        self.assertEqual(self.ui.title, "升级进化啦！")
        self.assertIn("Lv.7", self.ui.reply)
        self.assertIn("mid-1", self.ui.seen_msg_ids)

        # 重放相同 seq 事件不再触发对话变更
        self.ui._inbox.put(("events", {"events": [{"seq": 12, "type": "growth", "kind": "level_up", "level": 99}], "pending": []}))
        self.ui.advance()
        self.assertIn("Lv.7", self.ui.reply)

    def test_11_care_buttons_and_touch_pet(self):
        for key, op in (("feed", "feed"), ("play", "play"), ("train", "train"), ("sleep", "sleep")):
            self.calls.clear()
            x, y = center(pet_main.RECTS[key])
            self.ui.handle_touch(x, y, True, True, False)
            self._flush_worker()
            self.assertEqual(len(self.calls), 1, key)
            self.assertEqual(self.calls[0]["op"], op, key)

        # 睡觉时按钮变成叫醒
        self.ui.pet["resting"] = True
        self.calls.clear()
        self.ui.handle_touch(*center(pet_main.RECTS["sleep"]), True, True, False)
        self._flush_worker()
        self.assertEqual(self.calls[0]["op"], "wake")

        # 点宠物本体 = 抚摸 + 爱心粒子
        self.calls.clear()
        self.ui.handle_touch(180, 200, True, True, False)
        self._flush_worker()
        self.assertEqual(self.calls[0]["op"], "pat")
        self.assertTrue(len(self.ui.particles) > 0)

    def test_12_modal_blocks_underlying_buttons_and_confirm_reject_ids(self):
        cid = "abc123def456"
        # pending_confirm 事件即时弹窗并带齐风险与 photo_path
        self.ui._inbox.put(("events", {
            "events": [{"seq": 30, "type": "pending_confirm", "confirm_id": cid, "title": "执行命令", "summary": "reboot", "risk": "high", "expires_in": 180, "photo_path": None}],
            "pending": [{"confirm_id": cid, "title": "执行命令", "summary": "reboot", "risk": "high", "expires_in": 180, "photo_path": None}],
        }))
        self.ui.advance()
        self.assertEqual(len(self.ui.pending), 1)

        # 点击底层喂食按钮：被模态拦截，绝不发出 feed
        self.ui.handle_touch(*center(pet_main.RECTS["feed"]), True, True, False)
        time.sleep(0.05)
        self.assertEqual(self.calls, [])

        # 点击「取消」-> 只发 reject 对应 confirm_id
        self.ui.handle_touch(*center(pet_main.MODAL_REJECT), True, True, False)
        self._flush_worker()
        self.assertEqual(self.calls[-1]["op"], "reject")
        self.assertEqual(self.calls[-1]["confirm_id"], cid)
        self.assertEqual(self.ui.pending, [])

        # 确认按钮 -> approve
        self.ui.pending = [{"confirm_id": "cid-2", "title": "高危", "summary": "rm", "risk": "high", "expires_in": 120}]
        self.ui.handle_touch(*center(pet_main.MODAL_APPROVE), True, True, False)
        self._flush_worker()
        self.assertEqual(self.calls[-1]["op"], "approve")
        self.assertEqual(self.calls[-1]["confirm_id"], "cid-2")
        self.assertEqual(self.ui.pending, [])

    def test_13_switch_bridge_and_exit(self):
        self.ui.handle_touch(*center(pet_main.RECTS["bridge"]), True, True, False)
        self.assertEqual(self.ui.next_app, "device_bridge")
        self.assertTrue(self.ui.stop)

        ui2 = pet_main.PetApp()
        ui2.handle_touch(*center(pet_main.RECTS["exit"]), True, True, False)
        self.assertTrue(ui2.stop)
        self.assertIsNone(ui2.next_app)

        # 语音退出需要 7 秒内二次确认
        ui3 = pet_main.PetApp()
        ui3.execute_intent({"kind": "exit"}, from_voice=True)
        self.assertFalse(ui3.stop)
        ui3.execute_intent({"kind": "exit"}, from_voice=True)
        self.assertTrue(ui3.stop)

    def test_14_privacy_modal_uses_bound_photo_path_not_stale_preview(self):
        tmp = Path(tempfile.mkdtemp(prefix="pet-ui-img-"))
        try:
            old_p = tmp / "old.png"
            new_p = tmp / "bound.png"
            preview_mock.MockImageModule.Image(40, 30, preview_mock.MockImageModule.Format.FMT_RGB888).save(str(old_p))
            preview_mock.MockImageModule.Image(320, 240, preview_mock.MockImageModule.Format.FMT_RGB888).save(str(new_p))

            # 先把 preview_img 设为旧图，且故意给 pending 不带 photo_path：隐私弹窗不能拿旧图冒充！
            self.ui._load_preview(str(old_p))
            self.assertIsNotNone(self.ui.preview_img)
            self.ui.pending = [{"confirm_id": "v1", "title": "云端识图", "summary": "上传照片", "risk": "privacy", "expires_in": 150, "photo_path": None}]
            dst = preview_mock.MockImageModule.Image(640, 480, preview_mock.MockImageModule.Format.FMT_RGB888)
            self.ui.render(dst)  # 不崩溃且不闪退

            # 带 photo_path：加载绑定的那张新图
            self.ui.pending[0]["photo_path"] = str(new_p)
            self.ui.render(dst)
            self.assertEqual(self.ui.preview_path, str(new_p))
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_15_render_all_states_without_errors(self):
        cfg_path = ROOT / ".maixpy" / "device_bridge.direct.dev.json"
        _ = cfg_path
        dst = preview_mock.MockImageModule.Image(640, 480, preview_mock.MockImageModule.Format.FMT_RGB888)
        states = [
            ({}, None, []),
            ({"resting": True, "mood_face": "sleepy", "level": 12, "form": 3, "name": "果仔"}, None, []),
            ({"level": 22, "form": 4, "mood_face": "excited", "nuts": 888, "unread": 3}, None, []),
            ({}, {"confirm_id": "c1", "title": "高危命令确认", "summary": "rm -rf /root/test_dir 以及较长说明文本" * 3, "risk": "high", "expires_in": 99}, []),
            ({}, None, [{"board_id": "b", "pet_name": "栗栗", "level": 5}]),
        ]
        for pet_patch, pend, friends in states:
            self.ui.pet.update(pet_patch)
            self.ui.pet["friends"] = friends
            self.ui.pending = [pend] if pend else []
            self.ui.render(dst)
            self.assertEqual(dst.width(), 640)
        self.assertGreater(len(list(Path(HERE / "app").glob("icon.png"))), 0)

    def test_16_modal_shows_risk_pill_and_privacy_image(self):
        from unittest import mock

        texts, images = [], []
        orig_draw_text = pet_main.draw_text
        orig_draw_image = preview_mock.MockImageObj.draw_image

        def spy_text(dst, x, y, text, color, font="pet16"):
            texts.append(str(text))
            return orig_draw_text(dst, x, y, text, color, font)

        def spy_image(dst, x, y, img, *a, **kw):
            images.append((x, y))
            return orig_draw_image(dst, x, y, img, *a, **kw)

        dst = preview_mock.MockImageModule.Image(640, 480, preview_mock.MockImageModule.Format.FMT_RGB888)
        icon_path = str((HERE / "app" / "icon.png").resolve())
        self.ui.preview_img = None
        self.ui.preview_path = ""
        self.ui.pending = [{
            "confirm_id": "rx1", "title": "云端看图确认（隐私保护）",
            "summary": "仅将这一张照片发给云端视觉模型进行描述，其他文件不会上传。",
            "risk": "privacy", "expires_in": 170, "photo_path": icon_path,
        }]
        with mock.patch.object(pet_main, "draw_text", side_effect=spy_text), mock.patch.object(preview_mock.MockImageObj, "draw_image", spy_image):
            self.ui.render(dst)
        self.assertIn("隐私保护 · 不确认不上传", "\n".join(texts))
        self.assertIn((88, 164), images, "privacy 弹窗应在弹窗左侧绘制本机照片缩略图")

        texts.clear()
        images.clear()
        self.ui.pending = [{
            "confirm_id": "rx2", "title": "执行系统命令确认",
            "summary": "重启开发板，命令：reboot", "risk": "high", "expires_in": 170,
        }]
        with mock.patch.object(pet_main, "draw_text", side_effect=spy_text), mock.patch.object(preview_mock.MockImageObj, "draw_image", spy_image):
            self.ui.render(dst)
        self.assertIn("风险等级：高 · 请核对命令后再确认", "\n".join(texts))
        self.assertNotIn((88, 164), images, "高危命令弹窗内不应绘制照片缩略图")
        self.ui.pending = []
    def test_17_particles_render_with_strict_int_maix_args(self):
        # 真机 MaixPy pybind11 的 draw_circle/draw_line/draw_rect 严格要求 int，float 会抛 TypeError。
        # 之前 PIL 模拟器接受 float，掩盖了抚摸爱心/松子/信件/星星粒子崩溃的问题。
        inner = preview_mock.MockImageModule.Image(640, 480, preview_mock.MockImageModule.Format.FMT_RGB888)

        class StrictIntCanvas:
            def __init__(self, target):
                self._t = target

            def width(self):
                return self._t.width()

            def height(self):
                return self._t.height()

            def __getattr__(self, name):
                attr = getattr(self._t, name)
                if name not in ("draw_circle", "draw_line", "draw_rect"):
                    return attr

                def wrapper(*args, **kw):
                    for v in args:
                        if isinstance(v, float):
                            raise TypeError(f"{name} received float coordinate/arg: {args}")
                    return attr(*args, **kw)
                return wrapper

        strict_dst = StrictIntCanvas(inner)
        now = time.monotonic()
        self.ui.particles = []
        for i, kind in enumerate(("heart", "nut", "letter", "star", "heart", "nut")):
            self.ui.particles.append({
                "kind": kind, "x": 180.3 + i * 7.7, "y": 160.45 + i * 5.3,
                "vx": 31.6 * (-1 if i % 2 else 1), "vy": -45.25 + i * 3.1,
                "born": now - 0.12, "life": 1.2,
            })
        self.ui.bubble = "测试气泡 浮点/中文"
        self.ui.bubble_until = now + 5.0
        for form in (1, 2, 3, 4):
            self.ui.pet.update({"form": form, "mood_face": "happy", "resting": False})
            for face in ("happy", "excited", "hungry", "tired", "sleepy", "miss"):
                self.ui.pet["mood_face"] = face
                self.ui.render(strict_dst)
        # 极高形态光环/金冠、cheering 摆动动画路径也全部走一遍
        self.ui.cheer_until = now + 3.0
        for form in (3, 4):
            self.ui.pet["form"] = form
            self.ui.render(strict_dst)

    def test_18_recorder_thread_full_capture_and_asr_error_recovery(self):
        class StreamingFakeRecorder:
            def __init__(self):
                self.calls = 0

            def reset(self, flag):
                pass

            def record(self, ms):
                self.calls += 1
                time.sleep(0.008)
                return b"\x01\x02" * 160 if ms > 0 else b""

            def finish(self):
                pass

        got_pcm, intents = [], []
        self.ui.recorder = StreamingFakeRecorder()
        self.ui.voice.state = "ready"
        self.ui.voice.client = object()
        self.ui.voice.transcribe = lambda pcm: got_pcm.append(pcm) or "你好果仔"
        self.ui.execute_intent = lambda intent, from_voice=False: intents.append((intent, from_voice))

        self.ui.start_recording()
        self.assertTrue(self.ui.recording)
        # 故意完全不调用 record_step，验证独立录音线程自主排空
        time.sleep(1.0)
        self.ui.finish_recording()
        self.assertFalse(self.ui.recording)
        self.assertIsNone(self.ui._rec_thread)

        t0 = time.monotonic()
        while not intents and time.monotonic() - t0 < 3.0:
            self.ui.advance()
            time.sleep(0.02)
        self.assertTrue(intents, "ASR 完成后应派发 execute_intent")
        self.assertEqual(intents[0][0].get("text"), "你好果仔")
        self.assertTrue(intents[0][1], "from_voice 应为 True")
        self.assertGreaterEqual(len(got_pcm[0]), int(32000 * 0.8), f"1秒录音采集量不足: {len(got_pcm[0])}")

        # transcribe 抛错时界面应从「正在听你说…」恢复到错误提示，而非永久卡住
        def fail_transcribe(pcm):
            raise pet_main.AppError("语音模型尚未就绪，请稍后再试。")
        self.ui.voice.transcribe = fail_transcribe
        self.ui.start_recording()
        time.sleep(0.4)
        self.ui.finish_recording()
        t1 = time.monotonic()
        while time.monotonic() - t1 < 3.0:
            self.ui.advance()
            if self.ui.title != "正在听你说…":
                break
            time.sleep(0.02)
        self.assertEqual(self.ui.title, "没听清，再试一次吧")
        self.assertIn("语音模型尚未就绪", self.ui.reply)


class DeviceBridgeLinkTests(unittest.TestCase):
    def test_20_parse_command_open_pet_and_non_confusion(self):
        for phrase in ("宠物", "打开宠物", "松果灵宠", "灵宠", "找果仔", "帮我打开松果灵宠", "去找灵宠玩"):
            self.assertEqual(db_app.parse_command(phrase), "open_pet", phrase)
        self.assertEqual(db_app.parse_command("状态"), "ping")
        self.assertEqual(db_app.parse_command("拍照"), "capture")
        self.assertEqual(db_app.parse_command("设备桥状态"), "ping")

    def test_21_touch_pet_button_releases_resources_then_switch_app(self):
        order = []

        class FakeScreen:
            def width(self):
                return 640

            def height(self):
                return 480

            def show(self, canvas):
                pass

            def close(self):
                order.append("screen.close")

        class FakeTouch:
            def __init__(self):
                self._n = 0

            def read(self):
                self._n += 1
                if self._n == 1:
                    return (240, 30, True)  # 点在 PET_BTN_RECT 内
                return (0, 0, False)

            def close(self):
                order.append("touch.close")

        fake_app = SimpleNamespace(
            get_sys_config_kv=lambda *a, **k: "0",
            set_sys_config_kv=lambda *a, **k: None,
            need_exit=lambda: False,
            switch_app=lambda target: order.append(("switch_app", target)),
        )
        fake_display = SimpleNamespace(Display=lambda: FakeScreen())
        fake_touch_mod = SimpleNamespace(TouchScreen=lambda: FakeTouch())
        fake_img_mod = SimpleNamespace(Format=SimpleNamespace(FMT_RGB888=1), Image=lambda w, h, f: object())

        saved = (db_app.app, db_app.display, db_app.touchscreen, db_app.image, db_app.load_fonts)
        try:
            db_app.app = fake_app
            db_app.display = fake_display
            db_app.touchscreen = fake_touch_mod
            db_app.image = fake_img_mod
            db_app.load_fonts = lambda: None

            ui = db_app.BridgeApp()
            ui.claim_busy = lambda: order.append("claim_busy")
            ui.release_busy = lambda: order.append("release_busy")
            ui.advance = lambda: None
            ui.render = lambda c: None
            ui._start_worker = lambda *a, **k: None
            ui.run()

            self.assertEqual(ui.next_app, None)  # run 末尾已消费并清空
            switch_entries = [i for i, e in enumerate(order) if isinstance(e, tuple) and e[0] == "switch_app"]
            self.assertEqual(len(switch_entries), 1, f"应恰好调用一次 switch_app，实际 order={order}")
            sidx = switch_entries[0]
            self.assertEqual(order[sidx], ("switch_app", "pineapet"))
            for marker in ("touch.close", "screen.close", "release_busy"):
                self.assertIn(marker, order, f"缺少资源清理步骤 {marker}")
                self.assertLess(order.index(marker), sidx, f"{marker} 必须在 switch_app 之前完成")
        finally:
            db_app.app, db_app.display, db_app.touchscreen, db_app.image, db_app.load_fonts = saved

    def test_22_pet_top_button_does_not_overlap_existing_top_controls(self):
        px, py, pw, ph = db_app.PET_BTN_RECT
        self.assertGreaterEqual(px, 0)
        self.assertLessEqual(px + pw, 640)
        self.assertFalse(rects_overlap(db_app.PET_BTN_RECT, db_app.EXIT_RECT))
        if hasattr(db_app, "STATUS_RECT"):
            self.assertFalse(rects_overlap(db_app.PET_BTN_RECT, db_app.STATUS_RECT))


class RemoteInstallerSimulationTests(unittest.TestCase):
    """用临时目录替换 REMOTE_INSTALL 里的 4 个路径常量，在子进程里原样执行远端脚本。"""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="pet-installer-test-"))
        self.apps = self.tmp / "apps"
        self.apps.mkdir()
        self.backup = self.tmp / "backups"
        self.busy = self.tmp / "run" / "busy"
        self.busy.parent.mkdir()
        self.refresh_log = self.tmp / "refresh_count.txt"
        self.fail_flag = self.tmp / "fail_refresh.flag"
        refresh_py = self.apps / "gen_app_info.py"
        refresh_py.write_text(
            "import sys\n"
            "from pathlib import Path\n"
            f"log = Path({str(self.refresh_log)!r})\n"
            "log.write_text(str(int(log.read_text() or '0') + 1) if log.exists() and log.read_text() else '1')\n"
            f"sys.exit(1 if Path({str(self.fail_flag)!r}).exists() else 0)\n",
            encoding="utf-8",
        )
        self.pkg_bytes = __import__("importlib.util").util.spec_from_file_location("pineapet_install_app", HERE / "tools" / "install_app.py")
        self.installer = __import__("importlib.util").util.module_from_spec(self.pkg_bytes)
        self.pkg_bytes.loader.exec_module(self.installer)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _run_remote(self, action: str, stdin_bytes: bytes = b"{}", env_action: str | None = None):
        code = self.installer.REMOTE_INSTALL
        code = code.replace('APPS = Path("/maixapp/apps")', f'APPS = Path({str(self.apps)!r})')
        code = code.replace('BACKUP_DIR = Path("/root/devicebridge/app-backups")', f'BACKUP_DIR = Path({str(self.backup)!r})')
        code = code.replace('BUSY = Path("/maixapp/modelbest/run/busy")', f'BUSY = Path({str(self.busy)!r})')
        wrapper = "import os\nos.geteuid = lambda: 0\n" + code
        env = dict(os.environ, PET_INSTALL_ACTION=env_action or action)
        proc = subprocess.run(
            [sys.executable, "-B", "-c", wrapper],
            input=stdin_bytes, capture_output=True, timeout=30, env=env,
        )
        return proc.returncode, proc.stdout.decode("utf-8", "replace"), proc.stderr.decode("utf-8", "replace")

    def _payload(self, marker="v1") -> bytes:
        main_py = (HERE / "app" / "main.py").read_text("utf-8") + f"\n# {marker}\n"
        return json.dumps({
            "main.py": __import__("base64").b64encode(main_py.encode("utf-8")).decode(),
            "app.yaml": __import__("base64").b64encode((HERE / "app" / "app.yaml").read_bytes()).decode(),
            "icon.png": __import__("base64").b64encode((HERE / "app" / "icon.png").read_bytes()).decode(),
        }).encode("utf-8")

    def test_30_install_reinstall_status_uninstall_cycle(self):
        target = self.apps / "pineapet"
        rc, out, err = self._run_remote("install", self._payload("first"))
        self.assertEqual(rc, 0, f"{out}\n{err}")
        self.assertIn("INSTALLED pineapet", out)
        self.assertIn("# first", (target / "main.py").read_text("utf-8"))
        self.assertTrue((target / "icon.png").is_file())

        # status
        rc, out, _ = self._run_remote("status")
        self.assertEqual(rc, 0)
        self.assertIn("STATUS_JSON:", out)
        status_info = json.loads(out.split("STATUS_JSON:", 1)[1].strip())
        self.assertTrue(status_info["installed"])

        # 连续覆盖安装（同一秒内）也不冲突，旧版移入备份目录
        rc, out, err = self._run_remote("install", self._payload("second"))
        self.assertEqual(rc, 0, f"{out}\n{err}")
        self.assertIn("# second", (target / "main.py").read_text("utf-8"))
        backups = [d for d in self.backup.iterdir() if d.name.startswith("pineapet_")]
        self.assertGreaterEqual(len(backups), 1)

        # 卸载 -> 移到备份而非 rm
        rc, out, err = self._run_remote("uninstall")
        self.assertEqual(rc, 0, f"{out}\n{err}")
        self.assertFalse(target.exists())
        uninstalled = [d for d in self.backup.iterdir() if "uninstalled" in d.name]
        self.assertTrue(uninstalled)
        self.assertTrue((uninstalled[0] / "main.py").is_file())

    def test_31_busy_and_foreign_directory_protected(self):
        target = self.apps / "pineapet"
        rc, _, _ = self._run_remote("install", self._payload("orig"))
        self.assertEqual(rc, 0)

        # busy 存在 -> 拒绝安装和卸载
        self.busy.write_text("running", encoding="utf-8")
        rc, out, _ = self._run_remote("install", self._payload("busy_try"))
        self.assertNotEqual(rc, 0)
        self.assertIn("INSTALL_ERROR:", out)
        self.assertIn("# orig", (target / "main.py").read_text("utf-8"))
        rc, _, _ = self._run_remote("uninstall")
        self.assertNotEqual(rc, 0)
        self.busy.unlink()

        # 同名但属于别的应用 -> 拒绝且原样保留
        shutil.rmtree(target)
        target.mkdir()
        (target / "app.yaml").write_text("id: someone_else\n", encoding="utf-8")
        rc, out, _ = self._run_remote("install", self._payload("evil"))
        self.assertNotEqual(rc, 0)
        self.assertIn("id 不是 pineapet", out)
        self.assertTrue((target / "app.yaml").is_file())

        # 官方保护目录标记 -> 拒绝
        shutil.rmtree(target)
        target.mkdir()
        (target / "app.yaml").write_text("id: pineapet\n", encoding="utf-8")
        (target / ".modelbest_shell").write_text("1", encoding="utf-8")
        rc, out, _ = self._run_remote("install", self._payload("evil2"))
        self.assertNotEqual(rc, 0)
        self.assertIn("modelbest_shell", out)

    def test_32_refresh_failure_auto_rollback_and_payload_validation(self):
        target = self.apps / "pineapet"
        rc, _, err = self._run_remote("install", self._payload("good_old"))
        self.assertEqual(rc, 0, err)

        # 模拟 gen_app_info.py 刷新失败：新版本必须回滚成旧版本
        self.fail_flag.write_text("1", encoding="utf-8")
        rc, out, _ = self._run_remote("install", self._payload("bad_new"))
        self.assertNotEqual(rc, 0)
        self.assertIn("good_old", (target / "main.py").read_text("utf-8"))
        self.assertFalse(list(self.apps.glob(".pineapet_tmp_*")), "失败回滚后不应残留临时目录")

        # 卸载时刷新失败：目录恢复原位
        rc, out, _ = self._run_remote("uninstall")
        self.assertNotEqual(rc, 0)
        self.assertTrue(target.is_dir(), "卸载刷新失败应把目录放回原位")
        self.fail_flag.unlink()

        # 损坏包（app.yaml 非 pineapet 或 main.py 语法错误）拒绝且不动旧包
        bad_pkg = json.loads(self._payload("never").decode("utf-8"))
        import base64
        bad_pkg["app.yaml"] = base64.b64encode(b"id: evil\n").decode()
        rc, _, _ = self._run_remote("install", json.dumps(bad_pkg).encode())
        self.assertNotEqual(rc, 0)
        self.assertIn("good_old", (target / "main.py").read_text("utf-8"))

    def test_21_boot_id_change_recovers_events_and_advance_isolates_errors(self):
        from unittest import mock

        ui = pet_main.PetApp()
        # 第一代后台 boot_id=A，游标走到 15，seq 3 已被见过
        self.assertFalse(ui._handle_events_pack({"boot_id": "A", "last_seq": 15, "events": []}))
        ui.seen_event_ids.add(3)
        self.assertEqual(ui.last_seq, 15)

        # 后台重启 boot_id 变为 B 且序号回到 6：必须判定需要重拉、游标清零、去重清空
        self.assertTrue(ui._handle_events_pack({"boot_id": "B", "last_seq": 6, "events": []}))
        self.assertEqual(ui.last_seq, 0)
        self.assertFalse(3 in ui.seen_event_ids)

        # 重拉 after=0 后拿到新世代的 switch_app 事件
        self.assertFalse(ui._handle_events_pack({"boot_id": "B", "last_seq": 6, "events": [{"seq": 3, "type": "switch_app", "app_id": "device_bridge"}]}))
        self.assertEqual(ui.last_seq, 6)

        # advance 隔离异常事件，且后续 switch_app 正常生效
        ui._inbox.put(("result", "测试坏项", {"x": 1}, None))
        ui._inbox.put(("events", {"events": [{"seq": 3, "type": "switch_app", "app_id": "device_bridge"}]}))
        with mock.patch.object(ui, "_handle_result", side_effect=RuntimeError("bad item")):
            ui.advance()
        self.assertFalse(ui.fatal)
        self.assertTrue(ui.stop)
        self.assertEqual(ui.next_app, "device_bridge")

    def test_22_mic_busy_auto_retries_until_recovered(self):
        from unittest import mock

        class FlakyAudio:
            def __init__(self):
                self.calls = 0
                self.finished_failed = []

            def Recorder(self, sample_rate, channel):
                self.calls += 1
                if self.calls <= 2:
                    outer = self

                    class BadRec:
                        def volume(self, v):
                            pass

                        def reset(self, b):
                            raise RuntimeError("Device or resource busy")

                        def finish(self):
                            outer.finished_failed.append(True)

                    return BadRec()
                return SimpleNamespace(volume=lambda v: None, reset=lambda b: None, finish=lambda: None)

        ui = pet_main.PetApp()
        aud = FlakyAudio()
        with mock.patch.object(ui.voice, "start") as m_start:
            self.assertFalse(pet_main._open_microphone(aud, ui))
            self.assertIn("busy", ui.audio_error)
            self.assertEqual(aud.finished_failed, [True], "半开麦克风句柄必须释放")

            # 距下次重试时间未到，不触发打开
            ui._mic_retry_next = 100.0
            self.assertFalse(pet_main._maybe_retry_microphone(ui, aud, now=50.0))
            self.assertEqual(aud.calls, 1)

            # 第二次尝试仍失败
            ui._mic_retry_next = 0.0
            self.assertFalse(pet_main._maybe_retry_microphone(ui, aud, now=50.0))
            self.assertIn("自动重试中", ui.voice.error)
            self.assertIsNone(ui.recorder)
            m_start.assert_not_called()

            # 第三次尝试成功：清空错误并启动一次语音加载
            ui._mic_retry_next = 0.0
            self.assertTrue(pet_main._maybe_retry_microphone(ui, aud, now=60.0))
            self.assertIsNotNone(ui.recorder)
            self.assertEqual(ui.audio_error, "")
            m_start.assert_called_once_with()

            # 已打开后不再重复打开/重复 start
            self.assertFalse(pet_main._maybe_retry_microphone(ui, aud, now=100.0))
            m_start.assert_called_once_with()

    def test_20_signal_handler_requests_graceful_stop(self):
        import signal as sig_mod
        from unittest import mock

        ui = pet_main.PetApp()
        self.assertFalse(ui.stop)
        with mock.patch.object(pet_main.threading.Thread, "is_alive", return_value=True):
            pass
        # 测试主线程本身即主线程，直接 mock signal.signal 捕获注册的回调
        with mock.patch.object(pet_main.signal, "signal") as m_sig:
            pet_main._install_signal_handlers(ui)
        sigs = [c[0][0] for c in m_sig.call_args_list]
        self.assertIn(sig_mod.SIGTERM, sigs)
        self.assertIn(sig_mod.SIGINT, sigs)
        handler = m_sig.call_args_list[0][0][1]
        handler(sig_mod.SIGTERM, None)
        self.assertTrue(ui.stop)

    def test_19_photo_preview_close_not_reopened_by_late_event(self):
        from unittest import mock

        class _FakeImg:
            def width(self):
                return 320

            def height(self):
                return 240

            def resize(self, w, h):
                return self

        ui = pet_main.PetApp()
        with mock.patch.object(pet_main.M_IMG, "load", return_value=_FakeImg()):
            # HTTP 响应先返回并显示预览
            ui._load_preview("/root/devicebridge/pet/captures/photo-111.jpg")
            self.assertIsNotNone(ui.preview_img)
            # 轮询带来的重复 photo_ready 不应重复加载或打断
            self.assertFalse(ui._handle_photo_ready_event("/root/devicebridge/pet/captures/photo-111.jpg"))
            self.assertIsNotNone(ui.preview_img)
            # 用户点击右上角 × 关闭预览
            ui.handle_touch(362, 84, False, True, False)
            self.assertIsNone(ui.preview_img)
            # 稍后同一张照片的迟到事件不得把预览重新弹开
            self.assertFalse(ui._handle_photo_ready_event("/root/devicebridge/pet/captures/photo-111.jpg"))
            self.assertIsNone(ui.preview_img)
            # 但新拍的一张照片（不同 path）事件仍应正常弹出预览
            self.assertTrue(ui._handle_photo_ready_event("/root/devicebridge/pet/captures/photo-222.jpg"))
            self.assertIsNotNone(ui.preview_img)
            self.assertEqual(ui.preview_path, "/root/devicebridge/pet/captures/photo-222.jpg")

    def test_33_pack_payload_and_dry_run_cli(self):
        payload = self.installer.pack_payload()
        data = json.loads(payload.decode("utf-8"))
        self.assertTrue({"main.py", "app.yaml", "icon.png"}.issubset(set(data.keys())))
        asset_keys = [k for k in data if k.startswith("assets/")]
        self.assertIn("assets/bg.jpg", asset_keys)
        self.assertIn("assets/badge.png", asset_keys)
        for form in (1, 2, 3, 4):
            self.assertIn(f"assets/s_{form}_happy_0.jpg", asset_keys)
        # 拒绝路径穿越与任意可执行文件进入安装包
        bad = dict(data)
        import base64
        bad["assets/../../evil.py"] = base64.b64encode(b"print(1)").decode()
        rc, out, _ = self._run_remote("install", json.dumps(bad).encode("utf-8"))
        self.assertNotEqual(rc, 0)
        self.assertIn("INSTALL_ERROR:", out)
        bad2 = dict(data)
        bad2["evil.py"] = base64.b64encode(b"print(1)").decode()
        rc2, out2, _ = self._run_remote("install", json.dumps(bad2).encode("utf-8"))
        self.assertNotEqual(rc2, 0)

        # 带完整 assets 的安装包可正常远端原子安装并写入子目录
        target = self.apps / "pineapet"
        rc, out, err = self._run_remote("install", payload)
        self.assertEqual(rc, 0, f"{out}\n{err}")
        self.assertTrue((target / "assets" / "s_2_happy_0.jpg").is_file())

        cmd = self.installer.remote_command("status")
        self.assertIn("PET_INSTALL_ACTION=status", cmd)
        cfg = self.installer.resolve_config_path(None)
        self.assertTrue(cfg.endswith(".json"))

    def test_34_ui_palette_aligned_and_scene_sprites_used(self):
        self.ui = pet_main.PetApp()
        self.assertEqual(pet_main.PALETTE_RGB["bg"], (10, 17, 30))
        self.assertEqual(pet_main.PALETTE_RGB["panel"], (19, 31, 48))
        self.assertEqual(pet_main.PALETTE_RGB["mint"], (45, 212, 191))
        self.assertEqual(pet_main.PALETTE_RGB["amber"], (251, 191, 36))
        self.assertEqual(pet_main.SCENE_VIEW_X, 22)

        from unittest import mock
        dst = preview_mock.MockImageModule.Image(640, 480, preview_mock.MockImageModule.Format.FMT_RGB888)
        images = []
        orig_draw_image = preview_mock.MockImageObj.draw_image

        def spy_image(target, x, y, img, *a, **kw):
            images.append((x, y, int(img.width()), int(img.height())))
            return orig_draw_image(target, x, y, img, *a, **kw)

        for form in (1, 2, 3, 4):
            self.ui.pending = []
            self.ui.preview_img = None
            self.ui.pet.update({"form": form, "mood_face": "happy", "level": form * 6})
            images.clear()
            with mock.patch.object(preview_mock.MockImageObj, "draw_image", spy_image):
                self.ui.render(dst)
            self.assertIn((pet_main.SCENE_VIEW_X, pet_main.SCENE_VIEW_Y, 356, 204), images, f"form={form} 应使用预渲染场景精灵图")
        # 录音时切换到 listening 表情素材
        self.ui.pet["mood_face"] = "happy"
        self.ui.recording = True
        self.assertEqual(self.ui._scene_face(time.monotonic()), "listening")
        self.ui.recording = False

    def test_35_base_canvas_cache_matches_direct(self):
        from unittest import mock

        def make_ui():
            u = pet_main.PetApp()
            u.connected = True
            u.voice.state = "ready"
            u.pet.update({"resting": False, "mood_face": "happy", "mood_label": "开心", "unread": 0})
            u.title = "松果灵宠"
            u.reply = "缓存测试回复"
            u.bubble = "贴贴~"
            u.bubble_until = 9999.0
            return u

        u_direct = make_ui()
        u_cache = make_ui()

        paint_calls = []
        orig_paint = pet_main.PetApp._paint_base_canvas

        def spy_paint(self, *a, **kw):
            paint_calls.append(1)
            return orig_paint(self, *a, **kw)

        d1 = preview_mock.MockImageModule.Image(640, 480)
        c1 = preview_mock.MockImageModule.Image(640, 480)
        c1.to_jpeg = lambda *a, **kw: b""  # 模拟真机画布标识，触发缓存分支

        with mock.patch.object(pet_main.PetApp, "_paint_base_canvas", spy_paint):
            with mock.patch.object(pet_main.time, "monotonic", return_value=101.0):
                u_direct.render(d1)
                u_cache.render(c1)
                self.assertEqual(len(paint_calls), 1, "首次应绘制离屏底板")
                c1_repeat = preview_mock.MockImageModule.Image(640, 480)
                c1_repeat.to_jpeg = lambda *a, **kw: b""
                u_cache.render(c1_repeat)

            self.assertEqual(len(paint_calls), 1, "状态未变时同画布不应重绘离屏底板")
            self.assertTrue(d1._img.tobytes() == c1._img.tobytes(), "缓存首帧应与直绘逐像素一致")
            self.assertTrue(c1._img.tobytes() == c1_repeat._img.tobytes(), "复用缓存帧像素应一致")

            # 推进到呼吸第二相位（101.0*1.7=171.7 奇，101.5*1.7=172.55 偶）：底板复用，角色切换 pose 且无残影
            d2 = preview_mock.MockImageModule.Image(640, 480)
            with mock.patch.object(pet_main.time, "monotonic", return_value=101.5):
                u_direct.render(d2)
                u_cache.render(c1)  # 复用同一块 dst 画布验证无残影
            self.assertEqual(len(paint_calls), 1, "动画帧不应触发底板重绘")
            self.assertFalse(c1._img.tobytes() == c1_repeat._img.tobytes(), "角色呼吸动画仍应变化")
            self.assertTrue(d2._img.tobytes() == c1._img.tobytes(), "动画帧缓存路径应与直绘一致且无残影")

            # 修改状态字段后缓存失效重绘，且画面仍与直绘一致
            u_cache.pet["nuts"] = int(u_cache.pet.get("nuts") or 0) + 5
            u_direct.pet["nuts"] = u_cache.pet["nuts"]
            with mock.patch.object(pet_main.time, "monotonic", return_value=101.5):
                u_direct.render(d1)
                u_cache.render(c1)
            self.assertEqual(len(paint_calls), 2, "数值变化应触发一次底板重绘")
            self.assertTrue(d1._img.tobytes() == c1._img.tobytes(), "缓存刷新后应与直绘一致")


if __name__ == "__main__":
    unittest.main(verbosity=2)
