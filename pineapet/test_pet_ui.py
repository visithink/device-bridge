"""松果灵宠前台 UI、device_bridge 联动与安装脚本远端逻辑的本地测试（不连开发板）。

运行：python -B pineapet/test_pet_ui.py -v
"""
from __future__ import annotations

import base64
import importlib.util
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import types
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
# 兼容开发包布局（<ROOT>/device_bridge/app）与单仓根布局（<HERE>/app）
DB_DIR = ROOT / "device_bridge" if (ROOT / "device_bridge" / "app" / "main.py").is_file() else HERE
for _p in (str(HERE / "tools"), str(DB_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import preview_mock  # noqa: E402

PET_MAIN = (HERE / "app" / "main.py") if (HERE / "app" / "main.py").is_file() else (DB_DIR / "app" / "main.py")
spec = importlib.util.spec_from_file_location("pineapet_app_main", PET_MAIN)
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
        # 2.0：每个视图的可点热区两两不重叠；容器底板（stage/dock/chat_panel/viewfinder）不参与互斥
        containers = {"stage", "dock", "chat_panel", "viewfinder"}
        for name, (x, y, w, h) in pet_main.RECTS.items():
            self.assertGreaterEqual(x, 0, name)
            self.assertGreaterEqual(y, 0, name)
            self.assertLessEqual(x + w, pet_main.SCREEN_W, name)
            self.assertLessEqual(y + h, pet_main.SCREEN_H, name)
            # 3.5：所有视图热区都收在 y=420 之上，把底部 424–452 留给滑动指示条
            self.assertLessEqual(y + h, pet_main.SWIPE_PREV_RECT[1], f"{name} 侵入了底部滑动条区域")
        view_names = set()
        for view, keys in pet_main.VIEW_RECTS.items():
            view_names.update(keys)
            for i, k1 in enumerate(keys):
                for k2 in keys[i + 1:]:
                    self.assertFalse(rects_overlap(pet_main.RECTS[k1], pet_main.RECTS[k2]), f"[{view}] {k1} 与 {k2} 热区重叠")
        self.assertEqual(view_names | containers, set(pet_main.RECTS), "每个 RECTS 热区都应归属于某个视图或容器")

        # 3.5 底部 6 Tab 隐藏：改为左右滑动切页 + 底部指示条（圆点/当前页名/‹ › 箭头）
        self.assertFalse(hasattr(pet_main, "TAB_RECTS"), "底部 6 个 Tab 按钮已移除")
        self.assertEqual(pet_main.PAGE_ORDER, ("home", "chat", "live", "tools", "sched", "bridge"))
        self.assertEqual(pet_main.PAGE_LABELS["bridge"], "设备")
        strip = pet_main.SWIPE_STRIP_RECT
        prev_r, next_r = pet_main.SWIPE_PREV_RECT, pet_main.SWIPE_NEXT_RECT
        self.assertLessEqual(strip[1] + strip[3], pet_main.SCREEN_H)
        for label, (x, y, w, h) in (("prev", prev_r), ("next", next_r)):
            self.assertGreaterEqual(x, 0, label)
            self.assertGreaterEqual(y, strip[1] - 6, label)
            self.assertLessEqual(y + h, strip[1] + strip[3] + 6, label)
            self.assertGreaterEqual(w, 84, f"{label} 箭头热区宽度不足")
            self.assertGreaterEqual(h, 36, f"{label} 箭头热区高度不足")
            for rk, rr in pet_main.RECTS.items():
                self.assertFalse(rects_overlap((x, y, w, h), rr), f"{label} 箭头与 {rk} 重叠")
        self.assertFalse(rects_overlap(prev_r, next_r), "左右箭头热区不能重叠")

        # 陪伴页：除 收件箱/关闭预览/右上小胶囊/状态条 外，任何按钮都不压到宠物身体热区
        for k in pet_main.VIEW_RECTS["home"]:
            if k in ("inbox_btn", "close_preview", "more_btn", "dossier_btn", "stats_card"):
                continue
            self.assertFalse(rects_overlap(pet_main.PET_HIT_RECT, pet_main.RECTS[k]), f"宠物热区与 {k} 重叠")
        # 主要操作按钮高度 ≥ 46px（小屏触控可达性）：Dock 圆形照顾键 56×56、按住说话 264×56
        for k in ("feed", "play", "train", "sleep", "mic", "chat_mic", "chat_speak_bottom", "chat_latest",
                  "chip_status", "chip_photo", "chip_social", "chip_vision", "live_snap", "live_ask", "live_close",
                  "sched_chip1", "sched_chip2", "sched_chip3"):
            self.assertGreaterEqual(pet_main.RECTS[k][3], 42, k)
        for k in ("feed", "play", "train", "sleep", "mic", "chat_mic", "live_snap", "live_ask", "live_close",
                  "sched_chip1", "sched_chip2", "sched_chip3"):
            self.assertGreaterEqual(pet_main.RECTS[k][3], 46, k)
        for k in ("feed", "play", "train", "sleep"):
            self.assertGreaterEqual(pet_main.RECTS[k][2], 52, f"照顾圆键 {k} 宽度不足")
            self.assertGreaterEqual(pet_main.RECTS[k][3], 52, f"照顾圆键 {k} 高度不足")
        # 4 个照顾键 + 按住说话都收进舞台底部悬浮 Dock 内
        dx, dy, dw, dh = pet_main.RECTS["dock"]
        sx, sy, sw, sh = pet_main.RECTS["stage"]
        self.assertTrue(sx < dx and dx + dw < sx + sw and sy < dy and dy + dh < sy + sh, "Dock 应完整落在舞台卡片内")
        for k in ("feed", "play", "train", "sleep", "mic"):
            rx, ry, rw, rh = pet_main.RECTS[k]
            self.assertTrue(dx <= rx and rx + rw <= dx + dw and dy <= ry and ry + rh <= dy + dh, f"{k} 应在 Dock 内")
        for k in ("feed", "play", "train", "sleep", "mic"):
            for k2 in ("feed", "play", "train", "sleep", "mic"):
                if k < k2:
                    self.assertFalse(rects_overlap(pet_main.RECTS[k], pet_main.RECTS[k2]), f"{k} 与 {k2} 重叠")
        # 3.5 顶栏瘦身：不再有 设备桥 / 退出 两个大按钮；大「更多」键缩为舞台右上小胶囊 more_btn
        for gone_key in ("bridge", "exit", "more"):
            self.assertNotIn(gone_key, pet_main.RECTS, f"旧热区 {gone_key} 应已移除")
        self.assertIn("more_btn", pet_main.VIEW_RECTS["home"])
        self.assertIn("dossier_btn", pet_main.VIEW_RECTS["home"])
        # 3.5 移除大「更多」键：陪伴页不再直接摆 拍照/识图/串门 三个按钮（都在「更多」抽屉里）
        for gone in ("photo", "vision", "social"):
            self.assertNotIn(gone, pet_main.RECTS)
        # 舞台高度 340（原 222），场景视口居中于舞台上半区且在 Dock 之上
        self.assertEqual(pet_main.RECTS["stage"][3], 340)
        self.assertGreater(pet_main.SCENE_VIEW_X, sx)
        self.assertLess(pet_main.SCENE_VIEW_X + pet_main.SCENE_VIEW_W, sx + sw)
        self.assertGreater(pet_main.SCENE_VIEW_Y, sy)
        self.assertLess(pet_main.SCENE_VIEW_Y + pet_main.SCENE_VIEW_H, sy + sh)
        self.assertLessEqual(pet_main.SCENE_VIEW_Y + pet_main.SCENE_VIEW_H, dy, "精灵视口不能压到悬浮 Dock")
        # 状态条从 6 项（含 EXP）减为 4 项
        self.assertEqual(pet_main.RECTS["stats_card"], (14, 390, 612, 30))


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
        # 3.1 交互重设计：点 4 个照顾键只弹底部操作抽屉，不直接发请求；在抽屉里选具体动作后才执行
        for key, row_id, op in (("feed", "feed_nut", "feed"), ("play", "play_local", "play"),
                                ("train", "train_start", "train"), ("sleep", "sleep_go", "sleep")):
            self.calls.clear()
            x, y = center(pet_main.RECTS[key])
            self.ui.handle_touch(x, y, True, True, False)
            self._flush_worker()
            self.assertEqual(self.calls, [], f"{key} 点击应只弹操作抽屉，不直接发请求")
            self.assertEqual(self.ui.sheet, {"kind": key}, f"{key} 应打开对应抽屉")
            model = self.ui._sheet_model(key)
            row = next(r for r in model["rows"] if r["id"] == row_id)
            rx, ry, rw, rh = row["rect"]
            self.ui.handle_touch(rx + rw // 2, ry + rh // 2, True, True, False)
            self._flush_worker()
            self.assertIsNone(self.ui.sheet, f"{key} 选完应自动收起抽屉")
            self.assertEqual(len(self.calls), 1, key)
            self.assertEqual(self.calls[0]["op"], op, key)
            self.assertNotIn("food", self.calls[0], key)

        # 喂食抽屉里选「蜂蜜蛋糕」→ 带 food=cake
        self.calls.clear()
        self.ui.handle_touch(*center(pet_main.RECTS["feed"]), True, True, False)
        row = next(r for r in self.ui._sheet_model("feed")["rows"] if r["id"] == "feed_cake")
        self.ui.handle_touch(*center(row["rect"]), True, True, False)
        self._flush_worker()
        self.assertEqual(self.calls[0]["op"], "feed")
        self.assertEqual(self.calls[0].get("food"), "cake")

        # 睡觉时按钮变成叫醒（仍走抽屉：点「叫醒果仔」才发 wake）
        self.ui.pet["resting"] = True
        self.calls.clear()
        self.ui.handle_touch(*center(pet_main.RECTS["sleep"]), True, True, False)
        self.assertEqual(self.ui.sheet, {"kind": "sleep"})
        row = next(r for r in self.ui._sheet_model("sleep")["rows"] if r["id"] == "wake_up")
        self.ui.handle_touch(*center(row["rect"]), True, True, False)
        self._flush_worker()
        self.assertEqual(self.calls[0]["op"], "wake")
        self.ui.pet["resting"] = False

        # 点宠物本体 = 抚摸 + 爱心粒子（无需弹窗，保持直接贴贴）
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

        # 点击底层喂食按钮：被模态拦截，绝不发出 feed，也不会偷偷打开抽屉
        self.ui.handle_touch(*center(pet_main.RECTS["feed"]), True, True, False)
        time.sleep(0.05)
        self.assertEqual(self.calls, [])
        self.assertIsNone(self.ui.sheet)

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
        # 3.5 顶栏不再有「设备桥 / 退出」大按钮：设备是第 6 个滑动页（仍可语音切页），退出收进「更多」抽屉
        self.assertNotIn("bridge", pet_main.RECTS)
        self.assertNotIn("exit", pet_main.RECTS)
        self.ui.switch_view("bridge")
        self.assertEqual(self.ui.view, "bridge")
        self.assertFalse(self.ui.stop)
        self.assertIsNone(self.ui.next_app)

        # 语音「打开设备桥」同样只切页，不退出本应用
        self.ui.switch_view("home")
        self.ui.execute_intent(pet_main.parse_pet_command("打开设备桥"))
        self.assertEqual(self.ui.view, "bridge")
        self.assertFalse(self.ui.stop)
        self.assertIsNone(self.ui.next_app)

        # 退出应用：陪伴页「更多」胶囊 → 更多抽屉 → 退出应用瓦片
        ui2 = pet_main.PetApp()
        ui2.handle_touch(*center(pet_main.RECTS["more_btn"]), True, True, False)
        self.assertEqual(ui2.sheet, {"kind": "more"})
        tile = next(t for t in ui2._sheet_model("more")["tiles"] if t["id"] == "t_exit")
        ui2.handle_touch(*center(tile["rect"]), True, True, False)
        self.assertTrue(ui2.stop)
        self.assertIsNone(ui2.next_app)
        self.assertIsNone(ui2.sheet, "点退出后抽屉应收起")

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
                    px, py, pw, ph = db_app.PET_BTN_RECT
                    return (px + pw // 2, py + ph // 2, True)  # 点在 PET_BTN_RECT 内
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

        # 3.0：switch_app=device_bridge 不再跳外部应用，而是切到本应用「设备」Tab
        ui._inbox.put(("result", "测试坏项", {"x": 1}, None))
        ui._inbox.put(("events", {"events": [{"seq": 3, "type": "switch_app", "app_id": "device_bridge"}]}))
        with mock.patch.object(ui, "_handle_result", side_effect=RuntimeError("bad item")):
            ui.advance()
        self.assertFalse(ui.fatal)
        self.assertFalse(ui.stop)
        self.assertEqual(ui.view, "bridge")
        self.assertIsNone(ui.next_app)

        # 其他 app_id 的 switch_app 仍走原有外部切换
        ui._inbox.put(("events", {"events": [{"seq": 4, "type": "switch_app", "app_id": "launcher"}]}))
        ui.advance()
        self.assertTrue(ui.stop)
        self.assertEqual(ui.next_app, "launcher")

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
            # 用户点击舞台预览右上角 × 关闭预览
            cx, cy, cw, ch = pet_main.RECTS["close_preview"]
            ui.handle_touch(cx + cw // 2, cy + ch // 2, False, True, False)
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
            self.assertIn(f"assets/s_winter_day_{form}_happy_0.jpg", asset_keys)
            self.assertIn(f"assets/stage_winter_day_{form}.jpg", asset_keys)
        # 3.6 动态主题：16 套主题的舞台与精灵素材都随安装包下发
        for theme in pet_main.SCENE_THEME_KEYS:
            for form in (1, 2, 3, 4):
                self.assertIn(f"assets/stage_{theme}_{form}.jpg", asset_keys)
        self.assertIn("assets/s_spring_night_3_listening_1.jpg", asset_keys)
        self.assertEqual(len([k for k in asset_keys if k.startswith("assets/stage_")]), 64)
        self.assertEqual(len([k for k in asset_keys if k.startswith("assets/s_")]), 1152)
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
        self.assertTrue((target / "assets" / "s_winter_day_2_happy_0.jpg").is_file())
        self.assertTrue((target / "assets" / "stage_spring_night_2.jpg").is_file())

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
        self.assertEqual(pet_main.SCENE_VIEW_X, 142)
        self.assertEqual(pet_main.SCENE_VIEW_Y, 76)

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
            self.ui.pet["scene"] = {"theme_override": "winter_day", "snowman": 0}
            self.ui.pet.update({"form": form, "mood_face": "happy", "level": form * 6})
            images.clear()
            with mock.patch.object(preview_mock.MockImageObj, "draw_image", spy_image):
                self.ui.render(dst)
            self.assertIn((pet_main.SCENE_VIEW_X, pet_main.SCENE_VIEW_Y, 356, 204), images, f"form={form} 应使用预渲染场景精灵图")
            # 3.6：整块舞台铺 612×340 主题背景（当前按真实时间自动选主题，这里固定 winter_day 验证）
            self.assertIn((14, 46, 612, 340), images, f"form={form} 应绘制全舞台背景 stage_winter_day_{form}.jpg")
            stage_img = pet_main._asset_stage_bg(form, "winter_day")
            self.assertIsNotNone(stage_img, f"stage_winter_day_{form}.jpg 应存在并可加载")
            self.assertEqual((int(stage_img.width()), int(stage_img.height())), (612, 340))
        # 16 套主题 × 4 形态素材齐全，且不同主题取到不同底图
        for theme in pet_main.SCENE_THEME_KEYS:
            for form in (1, 2, 3, 4):
                img = pet_main._asset_stage_bg(form, theme)
                self.assertIsNotNone(img, f"{theme} form={form} 舞台素材缺失")
                sp = pet_main._asset_scene(form, "happy", 0, theme)
                self.assertIsNotNone(sp, f"{theme} form={form} 精灵素材缺失")
        self.ui.pet["scene"] = {"theme_override": "spring_day", "snowman": 0}
        self.assertIsNotNone(pet_main._asset_stage_bg(1, self.ui._scene_theme()))
        self.ui.pet["scene"] = {"theme_override": "winter_day", "snowman": 0}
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


# ---------------------------------------------------------------------------
# 2.0 小屏 UI / 对话 / 实时画面 / 工具 / 定时 行为测试
# ---------------------------------------------------------------------------
def _center(rect):
    x, y, w, h = rect
    return (int(x + w // 2), int(y + h // 2))


class _FakeCam:
    def __init__(self, w=480, h=320):
        self.w, self.h = w, h
        self.closed = False
        self.reads = 0

    def read(self, block=False):
        self.reads += 1
        return preview_mock.MockImageModule.Image(self.w, self.h)

    def close(self):
        self.closed = True


class SmallScreenAgentUITests(unittest.TestCase):
    def setUp(self):
        self.ui = pet_main.PetApp()
        self.ui.pet = {
            "name": "果仔", "level": 2, "xp": 10, "xp_need": 60, "xp_ratio": 0.16,
            "satiety": 70, "mood": 80, "energy": 60, "affection": 50, "nuts": 12,
            "mood_face": "happy", "mood_label": "开心", "resting": False, "form": 1,
            "stage_name": "松果崽", "top_skill": "社交 Lv.2", "next_stage": {"level": 5, "name": "松果精灵"},
            "unread": 0, "friend_count": 0,
        }
        self.ui.connected = True
        self.calls = []
        self.stub_response = {"ok": True, "reply": "好耶", "message_id": "m-default"}

        def fake_action(body, timeout=15.0):
            self.calls.append(dict(body))
            return self.stub_response

        self.ui.client.pet_action = fake_action
        self.ui.client.pet_get = lambda path, timeout=3.0: {"ok": True}
        self.ui.client.ensure_agent = lambda timeout=10.0: True

    def _flush(self, timeout=2.5):
        t0 = time.monotonic()
        while self.ui.busy_op is not None and time.monotonic() - t0 < timeout:
            self.ui.advance()
            time.sleep(0.01)
        self.ui.advance()

    def _tap(self, xy):
        x, y = xy
        self.ui.handle_touch(x, y, False, True, False)
        self.ui.handle_touch(x, y, False, False, True)

    def _render_texts(self):
        from unittest import mock
        texts = []
        orig = pet_main.draw_text

        def spy_text(dst, x, y, text, color, font="pet16"):
            texts.append(str(text))
            return orig(dst, x, y, text, color, font)

        dst = preview_mock.MockImageModule.Image(640, 480)
        with mock.patch.object(pet_main, "draw_text", side_effect=spy_text):
            self.ui.render(dst)
        return "\n".join(texts)

    # 3.5 左右滑动切页：每页选一个“非控件空白点”作为滑动起点（与真机主循环一致，按住期间 track_touch 持续记录坐标）
    SWIPE_POINTS = {
        "home": (580, 240),   # 舞台右侧留白（避开宠物身体与右上胶囊）
        "chat": (320, 160),   # 对话气泡流区域
        "live": (320, 200),   # 取景框区域
        "tools": (320, 330),  # 翻页/提示行中间空白（大卡片区域不参与滑动起手）
        "sched": (320, 305),  # 任务卡与快捷添加之间的空白
        "bridge": (320, 340), # 刷新按钮与结果卡之间的缝隙
    }

    def _swipe_step(self, step):
        view = self.ui.view
        x, y = self.SWIPE_POINTS[view]
        x2 = x - 130 * step
        self.ui.handle_touch(x, y, True, True, False)
        self.ui.track_touch(x2, y, True)
        self.ui.handle_touch(x2, y, False, False, True)
        self.ui.swipe_lock_until = 0.0  # 防误触窗口在 SwipeNavigationTests 里单独验证

    def _swipe_to(self, target):
        self.assertEqual(target in pet_main.PAGE_ORDER, True)
        for _ in range(len(pet_main.PAGE_ORDER)):
            if self.ui.view == target:
                return
            cur = pet_main.PAGE_ORDER.index(self.ui.view)
            tgt = pet_main.PAGE_ORDER.index(target)
            self._swipe_step(1 if tgt > cur else -1)
        self.assertEqual(self.ui.view, target)

    def _wait_call(self, op, timeout=2.0):
        t0 = time.monotonic()
        while time.monotonic() - t0 < timeout:
            if any(c.get("op") == op for c in self.calls):
                return True
            time.sleep(0.01)
        return False

    def test_50_tabbar_navigation_camera_lifecycle_and_render_all_views(self):
        from unittest import mock

        # 所有视图（含空数据）都能安全渲染
        for view in pet_main.PAGE_ORDER:
            self.ui.view = view
            canvas = preview_mock.MockImageModule.Image(640, 480)
            self.ui.render(canvas)
            self.assertEqual(canvas._img.size, (640, 480))

        # 左右滑动切页（3.5 底栏改为滑动）
        self.ui.view = "home"
        self._swipe_to("chat")
        self.assertEqual(self.ui.view, "chat")
        self._swipe_to("tools")
        self.assertEqual(self.ui.view, "tools")
        self.assertTrue(self._wait_call("tool_list"), "进入工具页应在后台静默拉取内建能力列表")
        self._flush()

        # 工具列表结果回填
        self.ui._inbox.put(("result", "刷新工具", {"ok": True, "tools": [{"id": "t1", "name": "查温度", "command": "echo 42"}], "builtin": [{"name": "board_shell", "label": "终端命令"}, {"name": "board_sys", "label": "系统信息"}]}, None))
        self.ui.advance()
        self.assertEqual(self.ui.builtin_tools[0]["label"], "终端命令")
        self.assertEqual(self.ui.pet["custom_tools"][0]["name"], "查温度")

        # 无摄像头模块：进入画面页显示友好错误，不崩
        with mock.patch.object(pet_main, "M_CAMERA", None):
            self._swipe_to("live")
            self.assertEqual(self.ui.view, "live")
            self.assertIsNone(self.ui.live_cam)
            self.assertTrue(self.ui.live_err)
            self.ui.render(preview_mock.MockImageModule.Image(640, 480))

        # 有摄像头：进入打 480×320，主循环抓帧；切走页面必须释放相机
        class FakeCamMod:
            made = []

            @staticmethod
            def Camera(w, h):
                cam = _FakeCam(w, h)
                FakeCamMod.made.append(cam)
                return cam

        self._swipe_to("home")
        self.assertEqual(self.ui.view, "home")
        with mock.patch.object(pet_main, "M_CAMERA", FakeCamMod):
            self._swipe_to("live")
            self.assertIsNotNone(self.ui.live_cam)
            self.assertEqual((self.ui.live_cam.w, self.ui.live_cam.h), (480, 320))
            self.ui.advance()
            self.assertIsNotNone(self.ui.live_frame)
            self.assertEqual((self.ui.live_frame.width(), self.ui.live_frame.height()), (480, 320))
            time.sleep(0.02)
            self.ui.advance()
            self.assertGreater(self.ui.live_fps, 0.0)
            cam = self.ui.live_cam
            self._swipe_to("home")
            self.assertEqual(self.ui.view, "home")
            self.assertTrue(cam.closed, "离开画面页必须关闭相机")
            self.assertIsNone(self.ui.live_frame)
            self.assertIsNone(self.ui.live_cam)

        # 480×320 打开失败时回退 640×480，帧自动缩放到 480×320 展示
        class FallbackCamMod:
            made = []

            @staticmethod
            def Camera(w, h):
                if (w, h) == (480, 320):
                    raise RuntimeError("busy")
                cam = _FakeCam(640, 480)
                FallbackCamMod.made.append(cam)
                return cam

        with mock.patch.object(pet_main, "M_CAMERA", FallbackCamMod):
            self.ui.switch_view("live")
            self.assertIsNotNone(self.ui.live_cam)
            self.assertEqual((self.ui.live_cam.w, self.ui.live_cam.h), (640, 480))
            self.ui.advance()
            self.assertEqual((self.ui.live_frame.width(), self.ui.live_frame.height()), (480, 320))
            self.assertEqual(FallbackCamMod.made[0].reads, 1)
            self.ui.switch_view("home")
            self.assertTrue(FallbackCamMod.made[0].closed)

    def test_51_chat_messages_history_scroll_clear_and_chips(self):
        self.ui.view = "chat"
        # 首次 status 里的 history 回填气泡流
        hist = [
            {"role": "user", "content": "你好呀", "ts": time.time() - 30},
            {"role": "assistant", "content": "主人你好！今天也要开心哦～", "ts": time.time() - 28},
        ]
        self.ui._inbox.put(("status", {
            "ok": True, "pet": dict(self.ui.pet), "bridge": {}, "ai": {}, "pending": [],
            "history": hist, "last_reply": None, "ts": time.time(),
        }))
        self.ui.advance()
        self.assertEqual([m["role"] for m in self.ui.chat_messages], ["user", "pet"])
        self.assertEqual(self.ui.chat_messages[1]["text"], "主人你好！今天也要开心哦～")
        # 后续 status 不再重复回填
        self.ui._inbox.put(("status", {"ok": True, "pet": dict(self.ui.pet), "bridge": {}, "ai": {}, "pending": [], "history": hist, "ts": time.time()}))
        self.ui.advance()
        self.assertEqual(len(self.ui.chat_messages), 2)

        # 追加多条长消息 → 可滚动
        for i in range(6):
            self.ui._push_chat("user", f"第 {i} 条：" + "这是一段比较长的测试消息，用来确认气泡会自动换行并且可以翻页。" * 2)
            self.ui._push_chat("pet", f"收到第 {i} 条，我来帮你看看。" + "好的，马上处理，请稍等片刻。" * (i + 1))
        items, total = self.ui._chat_layout()
        self.assertEqual(len(items), 14)
        self.assertGreater(total, 240)
        self.assertGreater(self.ui._chat_max_scroll(), 0)

        self._tap(_center(pet_main.RECTS["chat_page_up"]))
        self.assertGreater(self.ui.chat_scroll, 0)
        self._tap(_center(pet_main.RECTS["chat_latest"]))
        self.assertEqual(self.ui.chat_scroll, 0)
        self._tap(_center(pet_main.RECTS["chat_page_up"]))
        self._tap(_center(pet_main.RECTS["chat_page_down"]))
        self.assertEqual(self.ui.chat_scroll, 0)
        self.assertEqual(self.ui._last_pet_text().startswith("收到第 5 条"), True)
        self.ui.render(preview_mock.MockImageModule.Image(640, 480))

        # 清空
        self._tap(_center(pet_main.RECTS["chat_clear"]))
        self.assertEqual(self.ui.chat_messages, [])
        self.assertEqual(self.ui._chat_max_scroll(), 0)

        # 快捷指令 chips 与默认对话回路
        self._tap(_center(pet_main.RECTS["chip_status"]))
        self._flush()
        self.assertTrue(any(c.get("op") == "chat" and c.get("text") == "看看系统状态" for c in self.calls))
        self.assertEqual(self.ui.chat_messages[0], {**self.ui.chat_messages[0], "role": "user", "text": "看看系统状态"})
        self.assertEqual(self.ui.chat_messages[-1]["role"], "pet")
        self.assertEqual(self.ui.chat_messages[-1]["text"], "好耶")
        self._tap(_center(pet_main.RECTS["chip_photo"]))
        self._flush()
        self.assertTrue(any(c.get("op") == "capture" for c in self.calls))
        self._tap(_center(pet_main.RECTS["chip_social"]))
        self._flush()
        self.assertTrue(any(c.get("op") == "social" for c in self.calls))
        self._tap(_center(pet_main.RECTS["chip_vision"]))
        self._flush()
        self.assertTrue(any(c.get("op") == "vision_start" for c in self.calls))

        # 重复 message_id 不重复入气泡
        before = len(self.ui.chat_messages)
        self.ui.message_id = "dup-1"
        self.ui._handle_reply_message("只记一次", "local_reflex", "dup-1")
        self.ui._handle_reply_message("只记一次", "local_reflex", "dup-1")
        self.assertEqual(len(self.ui.chat_messages), before + 1)

    def test_52_tools_view_cards_hits_run_delete_and_pager(self):
        from unittest import mock
        tools = [
            {"id": "t1", "name": "查温度", "description": "读取 CPU 温度", "command": "cat /sys/class/thermal/thermal_zone0/temp", "run_count": 3},
            {"id": "t2", "name": "看看磁盘", "description": "", "command": "df -h /root", "run_count": 0},
            {"id": "t3", "name": "回声", "description": "重复参数", "command": "echo {args}", "run_count": 9},
        ]
        # 3.8 精简布局：旧的相邻小按钮 / 密集胶囊全部移除；新热区足够大
        for gone in ("tool_add1", "tool_add2", "tool_add3"):
            self.assertNotIn(gone, pet_main.RECTS, f"旧工具页热区 {gone} 应移除")
        self.assertEqual(set(pet_main.VIEW_RECTS["tools"]),
                         {"tools_manage", "tools_page_up", "tools_page_down", "tool_add_preset", "tools_add_ext"})
        self.assertGreaterEqual(pet_main.RECTS["tools_manage"][3], 44)
        self.assertGreaterEqual(pet_main.RECTS["tool_add_preset"][3], 52)
        self.assertGreaterEqual(pet_main.RECTS["tools_add_ext"][3], 52)
        self.assertGreaterEqual(pet_main.TOOL_CARD_H, 90, "工具卡片必须是大触控目标")
        # 大卡片区不能充当滑动起手，避免点卡片被滑动手势吞掉
        self.assertFalse(self.ui._swipe_start_allowed(300, 150))
        self.assertTrue(self.ui._swipe_start_allowed(320, 330))

        self.ui.pet["custom_tools"] = list(tools)
        self.ui.view = "tools"
        joined = self._render_texts()
        for want in ("我的工具", "管理工具", "查温度", "看看磁盘", "运行", "＋ 添加常用", "＋ 扫码加能力", "HTTP 0 · MCP 服务 0 · 手机扫码配置", "点卡片运行"):
            self.assertIn(want, joined)
        for gone in ("＋ 查温度", "＋ 磁盘占用", "＋ 进程排行", "内建能力", "对话添加", "已运行 3 次 · 整张卡片都可点") :
            if gone == "已运行 3 次 · 整张卡片都可点":
                self.assertIn(gone, joined)
            else:
                self.assertNotIn(gone, joined, f"工具页不再堆「{gone}」")

        # 点击卡片文字区域（非右下角运行按钮）也触发运行：整卡 612×96 都是热区
        self.stub_response = {
            "ok": True, "tool": "查温度", "command": "cat /sys/class/thermal/thermal_zone0/temp",
            "exit_code": 0, "stdout": "42\n", "stderr": "", "timed_out": False,
            "reply": "工具「查温度」运行成功：42", "message_id": "m-run-1", "tools": tools,
        }
        self._tap((100, 150))
        self._flush()
        run_call = [c for c in self.calls if c.get("op") == "tool_run"]
        self.assertEqual(run_call[-1].get("name"), "t1")
        self.assertTrue(any("工具「查温度」运行成功" in str(m["text"]) for m in self.ui.chat_messages))
        # 运行结果浮层：显示真实 stdout、退出码，不再静默无反馈
        res = self.ui.tool_result
        self.assertIsInstance(res, dict)
        self.assertEqual(res["title"], "运行完成 · 查温度")
        self.assertIn("退出码 0", res["meta"])
        joined = self._render_texts()
        for want in ("运行完成 · 查温度", "42", "退出码 0", "点一下关闭 · 完整结果已存到「对话」页"):
            self.assertIn(want, joined)
        # 点浮层只关闭结果，不误触底层卡片
        n_runs = len([c for c in self.calls if c.get("op") == "tool_run"])
        self._tap((320, 200))
        self.assertIsNone(self.ui.tool_result)
        self.assertEqual(len([c for c in self.calls if c.get("op") == "tool_run"]), n_runs)

        # 「管理工具」抽屉：56px 大行，点行删除；删除后回到工具页显示结果浮层
        self._tap(_center(pet_main.RECTS["tools_manage"]))
        self.assertEqual(self.ui.sheet, {"kind": "toolmgr"})
        model = self.ui._sheet_model("toolmgr")
        self.assertEqual(len(model["rows"]), 3)
        self.assertTrue(all(r["rect"][3] >= 46 for r in model["rows"]))
        self.stub_response = {"ok": True, "text": "已删除工具「看看磁盘」。", "reply": "已删除工具「看看磁盘」。",
                              "message_id": "m-del-1", "tools": [tools[0], tools[2]]}
        self._tap(_center(model["rows"][1]["rect"]))
        self._flush()
        del_call = [c for c in self.calls if c.get("op") == "tool_remove"]
        self.assertEqual(del_call[-1].get("name"), "t2")
        self.assertEqual([t["name"] for t in self.ui.pet["custom_tools"]], ["查温度", "回声"])
        self.assertEqual(self.ui.tool_result["title"], "已删除工具")
        self.assertIn("已删除工具「看看磁盘」", self.ui.tool_result["text"])

        # 翻页：恢复 3 条 → 2 页；上页不越界；第 1 页整卡点击作用于 t3
        self.ui.pet["custom_tools"] = list(tools)
        self.ui.tool_result = None
        self.ui.tool_page = 0
        self.ui.tools_page = 0
        self._tap(_center(pet_main.RECTS["tools_page_up"]))
        self.assertEqual(self.ui.tools_page, 0)
        self._tap(_center(pet_main.RECTS["tools_page_down"]))
        self.assertEqual(self.ui.tools_page, 1)
        joined = self._render_texts()
        self.assertIn("2 / 2", joined)
        self.stub_response = {"ok": True, "tool": "回声", "stdout": "hi", "exit_code": 0, "reply": "好",
                              "message_id": "m-run-3", "tools": tools}
        self._tap((300, 130))
        self._flush()
        run_call = [c for c in self.calls if c.get("op") == "tool_run"]
        self.assertEqual(run_call[-1].get("name"), "t3")
        self.ui.tool_result = None
        n_before = len(self.calls)
        self._tap((300, 254))
        self.assertEqual(len(self.calls), n_before, "第 1 页第 2 张为空，点击不应触发请求")
        self._tap(_center(pet_main.RECTS["tools_page_down"]))
        self.assertEqual(self.ui.tools_page, 1)
        self._tap(_center(pet_main.RECTS["tools_page_up"]))
        self.assertEqual(self.ui.tools_page, 0)

        # 空工具箱与外部工具计数回填
        self.ui.pet["custom_tools"] = []
        self.ui.tools_page = 0
        joined = self._render_texts()
        self.assertIn("还没有自定义小工具", joined)
        self.ui._inbox.put(("result", "刷新工具", {"ok": True, "tools": tools[:2], "external_tools": [{"name": "weather_now"}], "external_count": 1}, None))
        self.ui.advance()
        self.assertEqual(len(self.ui.external_tools), 1)
        self.assertEqual(self.ui.external_tools[0]["name"], "weather_now")
        joined = self._render_texts()
        self.assertIn("HTTP 1 · MCP 服务 0 · 手机扫码配置", joined)

    def test_77_tooladd_sheet_adds_preset_and_rejects_duplicate(self):
        existing = [{"id": "t1", "name": "查温度", "description": "读取 CPU 温度", "command": "cat /sys/class/thermal/thermal_zone0/temp", "run_count": 1}]
        self.ui.pet["custom_tools"] = list(existing)
        self.ui.view = "tools"
        self._tap(_center(pet_main.RECTS["tool_add_preset"]))
        self.assertEqual(self.ui.sheet, {"kind": "tooladd"})
        model = self.ui._sheet_model("tooladd")
        self.assertEqual(model["title"], "添加常用工具")
        self.assertEqual([r["id"] for r in model["rows"]], ["tooladd_0", "tooladd_1", "tooladd_2"])
        self.assertEqual(model["rows"][0]["tag"], "已有")
        self.assertEqual(model["rows"][1]["tag"], "添加")
        joined = self._render_texts()
        for want in ("添加常用工具", "磁盘占用", "进程排行", "添加"):
            self.assertIn(want, joined)

        new_tool = {"id": "t9", "name": "磁盘占用", "description": "查看各分区剩余空间", "command": "df -h", "run_count": 0}
        self.stub_response = {"ok": True, "tool": new_tool, "tools": existing + [new_tool],
                              "text": "做好啦！以后对我说「运行工具 磁盘占用」我就执行它。",
                              "reply": "做好啦！以后对我说「运行工具 磁盘占用」我就执行它。", "message_id": "m-add-1"}
        self._tap(_center(model["rows"][1]["rect"]))
        self._flush()
        add_call = [c for c in self.calls if c.get("op") == "tool_add"]
        self.assertEqual(len(add_call), 1)
        self.assertEqual(add_call[-1]["name"], "磁盘占用")
        self.assertEqual([t["name"] for t in self.ui.pet["custom_tools"]], ["查温度", "磁盘占用"])
        self.assertEqual(self.ui.tool_result["title"], "已添加工具")
        self.assertIn("做好啦", self.ui.tool_result["text"])
        joined = self._render_texts()
        self.assertIn("已添加工具", joined)
        self.assertIn("磁盘占用", joined)

        # 再次打开：点已有预设不会重复请求后台，而是提示已有
        self.ui.tool_result = None
        self._tap(_center(pet_main.RECTS["tool_add_preset"]))
        model = self.ui._sheet_model("tooladd")
        n_add = len([c for c in self.calls if c.get("op") == "tool_add"])
        self._tap(_center(model["rows"][0]["rect"]))
        self.assertEqual(len([c for c in self.calls if c.get("op") == "tool_add"]), n_add)
        self.assertIsNone(self.ui.sheet)
        self.assertEqual(self.ui.tool_result["title"], "已有同名工具")
        self.assertIn("查温度", self.ui.tool_result["text"])

        # 底部「扫码加能力」大按钮直达 extcap 抽屉并自动 begin
        self.ui.tool_result = None
        self.stub_response = {"ok": False, "reply": "配置页未启动"}
        self._tap(_center(pet_main.RECTS["tools_add_ext"]))
        self._flush()
        self.assertEqual(self.ui.sheet, {"kind": "extcap"})
        self.assertTrue(any(c.get("op") == "ext_setup_begin" for c in self.calls))
        self.ui._close_sheet()
        self.ui._ext_setup = None

    def test_78_tool_run_busy_overlay_confirm_and_error_feedback(self):
        from threading import Event
        t1 = {"id": "t1", "name": "查温度", "description": "读取 CPU 温度", "command": "cat temp", "run_count": 0}
        t2 = {"id": "t2", "name": "看看磁盘", "command": "df -h", "run_count": 0}
        self.ui.pet["custom_tools"] = [t1, t2]
        self.ui.view = "tools"
        gate = Event()
        orig_action = self.ui.client.pet_action

        def blocking_action(body, timeout=15.0):
            self.calls.append(dict(body))
            if body.get("op") == "tool_run":
                gate.wait(2.0)
            return self.stub_response

        self.ui.client.pet_action = blocking_action
        self.stub_response = {"ok": True, "tool": "查温度", "stdout": "42\n", "exit_code": 0,
                              "reply": "工具「查温度」运行成功：42", "message_id": "m-run-b1", "tools": [t1, t2]}
        self._tap((300, 150))
        time.sleep(0.05)
        self.assertEqual(self.ui.busy_op, "运行工具")
        self.assertEqual((self.ui._tool_running or {}).get("id"), "t1")
        joined = self._render_texts()
        self.assertIn("运行中…", joined)
        self.assertIn("正在运行「查温度」…", joined)
        # 运行中再点另一张卡：不重复发请求，改为结果浮层提示稍等
        self._tap((300, 254))
        self.assertEqual(len([c for c in self.calls if c.get("op") == "tool_run"]), 1)
        self.assertEqual((self.ui.tool_result or {}).get("title"), "稍等一下")
        self.assertIn("正在执行「运行工具」", self.ui.tool_result["text"])
        self.ui.tool_result = None
        gate.set()
        self._flush()
        self.assertEqual(self.ui.tool_result["title"], "运行完成 · 查温度")
        self.assertIsNone(self.ui._tool_running)

        # 危险工具进入屏幕确认：先显示「等待确认」，确认后把真输出回填工具页
        self.ui.tool_result = None
        self.stub_response = {"ok": True, "reply": "这个操作需要你在屏幕上确认一下。", "message_id": "m-run-c1",
                              "pending": [{"confirm_id": "c1", "title": "确认执行工具", "summary": "rm -rf /tmp/x", "risk": "danger"}],
                              "tools": [t1, t2]}
        self._tap((300, 150))
        self._flush()
        self.assertEqual(self.ui.tool_result["title"], "等待确认")
        self.assertTrue(self.ui.pending)
        self.assertIsNotNone(self.ui._tool_running)
        # 取消确认：清掉运行标记并提示已取消
        self.ui._inbox.put(("result", "取消确认", {"ok": True, "reply": "好哒，已经取消啦", "message_id": "m-cancel"}, None))
        self.ui.advance()
        self.assertIsNone(self.ui._tool_running)
        self.assertEqual(self.ui.tool_result["title"], "已取消运行")
        self.ui.pending = []  # 模拟收到 confirm_result 事件后待确认列表清空
        # 再走一遍并「确认执行」：结果嵌套在 result.result 里，也要显示 stdout
        self.ui.tool_result = None
        self._tap((300, 150))
        self._flush()
        self.ui._inbox.put(("result", "确认执行", {
            "ok": True, "reply": "执行完成", "message_id": "m-ok", "pending": [],
            "result": {"ok": True, "tool": "查温度", "stdout": "confirmed-42", "stderr": "", "exit_code": 0},
        }, None))
        self.ui.advance()
        self.assertEqual(self.ui.tool_result["title"], "运行完成 · 查温度")
        self.assertIn("confirmed-42", self.ui.tool_result["text"])
        self.assertIn("退出码 0", self.ui.tool_result["meta"])
        self.assertIsNone(self.ui._tool_running)

        # 后台异常：工具页显示失败浮层，而不是静默
        def boom(body, timeout=15.0):
            self.calls.append(dict(body))
            raise RuntimeError("连接后台超时")

        self.ui.client.pet_action = boom
        self.ui.tool_result = None
        self.ui.pending = []
        self._tap((300, 150))
        self._flush()
        self.assertEqual(self.ui.tool_result["title"], "运行工具没成功")
        self.assertFalse(self.ui.tool_result["ok"])
        self.assertIn("连接后台超时", self.ui.tool_result["text"])
        joined = self._render_texts()
        self.assertIn("运行工具没成功", joined)

        # 失败结果（ok=False）用红色样式并展示 stderr
        self.ui.client.pet_action = orig_action
        self.stub_response = {"ok": False, "tool": "查温度", "stdout": "", "stderr": "cat: temp: No such file", "exit_code": 1,
                              "reply": "工具「查温度」运行结束：cat: temp: No such file", "message_id": "m-fail-1", "tools": [t1, t2]}
        self.ui.tool_result = None
        self.ui.busy_op = None
        self._tap((300, 150))
        self._flush()
        self.assertEqual(self.ui.tool_result["title"], "运行失败 · 查温度")
        self.assertFalse(self.ui.tool_result["ok"])
        self.assertIn("No such file", self.ui.tool_result["text"])
        self.assertIn("退出码 1", self.ui.tool_result["meta"])

    def test_79_toolmgr_paging_and_empty_state(self):
        tools = [{"id": f"t{i}", "name": f"工具{i}", "description": f"说明{i}", "command": f"echo {i}", "run_count": i} for i in range(1, 6)]
        self.ui.pet["custom_tools"] = list(tools)
        self.ui.view = "tools"
        self._tap(_center(pet_main.RECTS["tools_manage"]))
        model = self.ui._sheet_model("toolmgr")
        self.assertEqual(len(model["rows"]), 5, "4 个工具行 + 1 个翻页行")
        self.assertEqual(model["rows"][-1]["id"], "toolmgr_page")
        self.assertEqual(model["rows"][-1]["title"], "下一页")
        self.assertEqual(self.ui.tool_mgr_page, 0)
        self._tap(_center(model["rows"][-1]["rect"]))
        self.assertEqual(self.ui.tool_mgr_page, 1)
        model = self.ui._sheet_model("toolmgr")
        self.assertEqual([r["id"] for r in model["rows"]], ["toolmgr_del_t5", "toolmgr_page"])
        self.assertEqual(model["rows"][-1]["title"], "回到第一页")
        self.stub_response = {"ok": True, "text": "已删除工具「工具5」。", "reply": "已删除工具「工具5」。",
                              "message_id": "m-del-5", "tools": tools[:4]}
        self._tap(_center(model["rows"][0]["rect"]))
        self._flush()
        self.assertEqual([c for c in self.calls if c.get("op") == "tool_remove"][-1]["name"], "t5")
        self.assertEqual(len(self.ui.pet["custom_tools"]), 4)
        self.assertEqual(self.ui.tool_result["title"], "已删除工具")
        self.assertIsNone(self.ui.sheet)

        # 空工具箱的管理抽屉只显示空态行，点击无副作用
        self.ui.pet["custom_tools"] = []
        self.ui.tool_result = None
        self.ui.sheet = {"kind": "toolmgr"}
        model = self.ui._sheet_model("toolmgr")
        self.assertEqual([r["id"] for r in model["rows"]], ["toolmgr_none"])
        n_calls = len(self.calls)
        self._tap(_center(model["rows"][0]["rect"]))
        self.assertEqual(len(self.calls), n_calls)
        self.assertEqual(self.ui.sheet, {"kind": "toolmgr"})

    def test_53_schedule_view_hits_quick_add_and_describe(self):
        now = time.mktime((2026, 12, 23, 7, 30, 0, 0, 0, -1))
        self.assertIn("每天 08:00", pet_main.describe_schedule_local({"kind": "daily", "time": "08:00", "next_ts": now + 1800, "enabled": True}, now=now))
        self.assertIn("每 30 分钟", pet_main.describe_schedule_local({"kind": "interval", "every_min": 30, "next_ts": now + 600, "enabled": True}, now=now))
        once_txt = pet_main.describe_schedule_local({"kind": "once", "next_ts": now + 125, "enabled": True}, now=now)
        self.assertIn("02:05 后一次", once_txt)
        self.assertTrue(pet_main.describe_schedule_local({"kind": "daily", "time": "08:00", "next_ts": now, "enabled": False}, now=now).startswith("已暂停"))

        scheds = [
            {"id": "s1", "title": "喝水", "kind": "daily", "time": "08:00", "enabled": True, "next_ts": now + 1800, "run_count": 2},
            {"id": "s2", "title": "起来活动一下", "kind": "interval", "every_min": 30, "enabled": True, "next_ts": now + 600, "run_count": 5},
            {"id": "s3", "title": "收衣服", "kind": "once", "enabled": False, "next_ts": now + 125, "run_count": 0},
            {"id": "s4", "title": "第四页", "kind": "once", "enabled": True, "next_ts": now + 125, "run_count": 0},
        ]
        self.ui.pet["schedules"] = list(scheds)
        self.ui.view = "sched"
        self.ui.render(preview_mock.MockImageModule.Image(640, 480))
        # 4 条 → 2 页
        self._tap(_center(pet_main.RECTS["sched_page_down"]))
        self.assertEqual(self.ui.sched_page, 1)
        self._tap(_center(pet_main.RECTS["sched_page_up"]))
        self.assertEqual(self.ui.sched_page, 0)

        # 第 0 张 cy=80：开关（True→False）
        self._tap(_center((398, 80 + 11, 86, 44)))
        self._flush()
        tg = [c for c in self.calls if c.get("op") == "schedule_toggle"]
        self.assertEqual((tg[-1].get("id"), tg[-1].get("enabled")), ("s1", False))
        # 第 0 张：删除
        self._tap(_center((492, 80 + 11, 50, 44)))
        self._flush()
        rm = [c for c in self.calls if c.get("op") == "schedule_remove"]
        self.assertEqual(rm[-1].get("id"), "s1")
        # 第 2 张 cy=224：开关（enabled=False → True）
        self._tap(_center((398, 224 + 11, 86, 44)))
        self._flush()
        tg = [c for c in self.calls if c.get("op") == "schedule_toggle"]
        self.assertEqual((tg[-1].get("id"), tg[-1].get("enabled")), ("s3", True))

        # 快速添加 chips
        self._tap(_center(pet_main.RECTS["sched_chip1"]))
        self._flush()
        self._tap(_center(pet_main.RECTS["sched_chip2"]))
        self._flush()
        self._tap(_center(pet_main.RECTS["sched_chip3"]))
        self._flush()
        adds = [c for c in self.calls if c.get("op") == "schedule_add"]
        self.assertEqual(len(adds), 3)
        self.assertEqual((adds[0].get("kind"), adds[0].get("time"), adds[0].get("title")), ("daily", "08:00", "每天汇报状态"))
        self.assertTrue(adds[0].get("prompt"))
        self.assertEqual((adds[1].get("kind"), adds[1].get("every_min"), adds[1].get("title")), ("interval", 30, "定时巡检"))
        self.assertTrue(adds[1].get("prompt"))
        self.assertEqual((adds[2].get("kind"), adds[2].get("time"), adds[2].get("title")), ("daily", "21:30", "提醒休息"))

        # 后台结果回写 schedules（状态轮询/操作结果即时刷新卡片）
        new_list = [dict(scheds[1], enabled=False)]
        self.ui._inbox.put(("result", "添加定时", {"ok": True, "reply": "已暂停", "schedules": new_list}, None))
        self.ui.advance()
        self.assertEqual(self.ui.pet["schedules"], new_list)

        # 空列表渲染
        self.ui.pet["schedules"] = []
        self.ui.sched_page = 0
        self.ui.render(preview_mock.MockImageModule.Image(640, 480))

    def test_54_live_snap_ask_and_close_flow(self):
        from unittest import mock

        tmp = Path(tempfile.mkdtemp(prefix="pineapet_live_"))
        self.addCleanup(lambda: shutil.rmtree(tmp, ignore_errors=True))
        self.ui.view = "live"
        self.ui.live_cam = _FakeCam(480, 320)
        self.ui.advance()
        self.assertIsNotNone(self.ui.live_frame)
        self.ui.live_cam.closed = True
        self.ui.live_cam = None  # 冻结当前帧，避免 advance 再覆盖

        with mock.patch.object(pet_main, "CAPTURE_DIR", str(tmp / "captures")):
            # 拍一张：存到本机 captures/live_<ts>.jpg，并提示
            self._tap(_center(pet_main.RECTS["live_snap"]))
            self.assertTrue(self.ui._live_snap_path.startswith(str(tmp / "captures")))
            self.assertTrue(os.path.isfile(self.ui._live_snap_path))
            raw = Path(self.ui._live_snap_path).read_bytes()
            self.assertTrue(raw[:2] == b"\xff\xd8" and raw[-2:] == b"\xff\xd9", "应保存为有效 JPEG")
            self.assertIn("已存本机", self.ui.live_note)
            self.ui.render(preview_mock.MockImageModule.Image(640, 480))

            # 问问宠物：走 vision_frame 且带上刚保存的帧路径
            self._tap(_center(pet_main.RECTS["live_ask"]))
            self._flush()
            vf = [c for c in self.calls if c.get("op") == "vision_frame"]
            self.assertEqual(len(vf), 1)
            self.assertEqual(vf[0].get("photo_path"), self.ui._live_snap_path)
            self.assertIn("question", vf[0])
            self.assertTrue(any(m["text"] == "好耶" for m in self.ui.chat_messages))

            # 无画面时点拍一张：给出提示而不是崩
            self.ui.live_frame = None
            self.ui._live_snap_path = ""
            self._tap(_center(pet_main.RECTS["live_snap"]))
            self.assertIn("还没准备好", self.ui.live_note)

        # 关闭按钮返回陪伴页
        self._tap(_center(pet_main.RECTS["live_close"]))
        self.assertEqual(self.ui.view, "home")

        # 错误态渲染
        self.ui.view = "live"
        self.ui.live_err = "摄像头暂不可用：RuntimeError（可能有别的应用在占用）"
        self.ui.render(preview_mock.MockImageModule.Image(640, 480))

    def test_55_base_cache_only_used_on_home_view(self):
        from unittest import mock

        calls = []
        orig = pet_main.PetApp._get_cached_base

        def spy(self, *a, **kw):
            calls.append(self.view)
            return orig(self, *a, **kw)

        with mock.patch.object(pet_main.PetApp, "_get_cached_base", spy):
            for view in ("home", "chat", "live", "tools", "sched", "bridge"):
                self.ui.view = view
                self.ui.live_cam = None
                self.ui.live_frame = None
                dst = preview_mock.MockImageModule.Image(640, 480)
                dst.to_jpeg = lambda *a, **kw: b""
                self.ui.render(dst)
        self.assertEqual(calls, ["home"], "离屏底板缓存只用于陪伴页，其余视图必须直绘")
        self.assertEqual(self.ui.view, "bridge")


class MergedBridgeTabTests(unittest.TestCase):
    """3.0 合并：DeviceBridge 并入松果灵宠「设备」Tab 的跨板动作、语音路由、错误格式化与渲染测试。"""

    def setUp(self):
        self.ui = pet_main.PetApp()
        self.ui.connected = True
        self.ui.pet = {
            "name": "果仔", "level": 2, "form": 1, "mood_face": "happy", "unread": 0, "nuts": 10,
            "satiety": 50, "mood": 50, "energy": 50, "affection": 50, "xp": 1, "xp_need": 60, "xp_ratio": 0.1,
        }
        self.ui.bridge = {"mode": "direct", "link_online": True, "device_id": "a", "peers": ["b"], "simulated": False}
        self.peer_calls = []
        self.ai_calls = []
        self.peer_reply = None
        self.peer_error = None
        self.status_payload = {
            "ok": True,
            "pet": dict(self.ui.pet, name="栗子", level=5),
            "bridge": {"mode": "direct", "link_online": True, "device_id": "a", "peers": ["b"]},
            "ai": {"configured": True},
            "pending": [],
        }

        def fake_call_peer(peer, tool, args, timeout=None):
            self.peer_calls.append((peer, tool, dict(args)))
            if self.peer_error is not None:
                raise self.peer_error
            if self.peer_reply is not None:
                return self.peer_reply
            if tool == "ping":
                return {"device": "b", "reply": "pong"}, 23
            if tool == "sys.info":
                return {"device": "b", "hostname": "lichee", "machine": "riscv64", "mem_total_mb": 1024,
                        "mem_available_mb": 640, "temperature_c": 48.5, "uptime_s": 3720, "python": "3.11"}, 15
            if tool == "camera.capture":
                return {"device": "b", "width": 320, "height": 240, "bytes": 1234, "image_base64": ""}, 40
            if tool == "led.set":
                return {"device": "b", "on": bool(args.get("on"))}, 9
            if tool == "ai.chat":
                return {"reply": "你好呀，我是对端板子上的 AI。"}, 30
            return {}, 1

        def fake_local_ai(message, history=None, max_tokens=None):
            self.ai_calls.append((message, list(history or [])))
            return {"reply": f"本端第 {len(self.ai_calls)} 句"}

        self.ui.client.call_peer = fake_call_peer
        self.ui.client.local_ai_chat = fake_local_ai
        self.ui.client.pet_get = lambda path, timeout=3.0: self.status_payload
        self.ui.client.health = lambda timeout=0.8: {"ok": True, "harness_tools": ["b_ping", "b_sys_info", "b_camera_capture", "b_led_set", "b_ai_chat"]}
        self.ui.client.ensure_agent = lambda timeout=10.0: {"ok": True}

    def _flush(self, timeout=2.5):
        t0 = time.monotonic()
        while self.ui.busy_op is not None and time.monotonic() - t0 < timeout:
            self.ui.advance()
            time.sleep(0.01)
        self.ui.advance()

    def _tap(self, xy):
        x, y = xy
        self.ui.handle_touch(x, y, False, True, False)
        self.ui.handle_touch(x, y, False, False, True)

    def test_60_bridge_tab_ping_info_led_capture_ai_and_refresh(self):
        from unittest import mock

        self.ui.switch_view("bridge")
        self.assertEqual(self.ui.view, "bridge")

        # 测试连通（ping）
        self._tap(_center(pet_main.RECTS["b_ping"]))
        self._flush()
        self.assertEqual(self.peer_calls[-1], ("b", "ping", {"message": "pineapet"}))
        self.assertTrue(self.ui.bridge_result["ok"])
        self.assertIn("对端 b 在线", self.ui.bridge_result["title"])
        self.assertIn("23 ms", self.ui.bridge_result["body"])
        self.assertTrue(any(m.get("title") == "设备桥" for m in self.ui.chat_messages))

        # 系统信息（sys.info）
        self._tap(_center(pet_main.RECTS["b_info"]))
        self._flush()
        self.assertEqual(self.peer_calls[-1][:2], ("b", "sys.info"))
        self.assertIn("系统信息", self.ui.bridge_result["title"])
        self.assertIn("lichee", self.ui.bridge_result["body"])
        self.assertIn("48.5℃", self.ui.bridge_result["body"])
        self.assertIn("1小时2分", self.ui.bridge_result["body"])

        # 补光灯乐观切换：点下即亮，确认后保持
        self.assertFalse(self.ui.led_on)
        self._tap(_center(pet_main.RECTS["b_led"]))
        self.assertTrue(self.ui.led_on)
        self._flush()
        self.assertEqual(self.peer_calls[-1], ("b", "led.set", {"on": True}))
        self.assertTrue(self.ui.led_on)
        self.assertIn("已打开", self.ui.bridge_result["title"])

        # 对端不可用：回滚乐观切换并显示可读错误
        self.peer_error = pet_main.PeerError("ERROR[unavailable]: peer unreachable")
        self._tap(_center(pet_main.RECTS["b_led"]))
        self.assertFalse(self.ui.led_on)
        self._flush()
        self.assertTrue(self.ui.led_on, "对端调用失败必须回滚乐观切换")
        self.assertFalse(self.ui.bridge_result["ok"])
        self.assertEqual(self.ui.bridge_result["title"], "对端未连通")
        self.peer_error = None

        # 对端拍照：回传内联 JPEG → 落盘 → 复用陪伴页预览并切回陪伴页
        tmp = Path(tempfile.mkdtemp(prefix="pet-bridge-"))
        try:
            jpg_path = tmp / "peer.jpg"
            preview_mock.MockImageModule.Image(32, 24, preview_mock.MockImageModule.Format.FMT_RGB888).save(str(jpg_path))
            raw = jpg_path.read_bytes()
            self.peer_reply = ({"device": "b", "width": 320, "height": 240, "bytes": len(raw),
                                "image_base64": base64.b64encode(raw).decode("ascii")}, 55)
            target = tmp / "peer_preview.jpg"
            with mock.patch.object(pet_main, "BRIDGE_PREVIEW_PATH", str(target)):
                self._tap(_center(pet_main.RECTS["b_capture"]))
                self._flush()
                self.assertEqual(self.ui.view, "home", "对端照片回来后应切到陪伴页预览")
                self.assertEqual(self.ui.preview_path, str(target))
                self.assertIsNotNone(self.ui.preview_img)
                self.assertTrue(target.is_file())
                self.assertIn("拍照成功", self.ui.bridge_result["title"])
                texts = []
                orig_draw_text = pet_main.draw_text

                def spy_text(dst, x, y, text, color, font="pet16"):
                    texts.append(str(text))
                    return orig_draw_text(dst, x, y, text, color, font)

                with mock.patch.object(pet_main, "draw_text", spy_text):
                    self.ui.render(preview_mock.MockImageModule.Image(640, 480))
                self.assertIn("对端照片 · 未上传", texts)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)
        self.peer_reply = None

        # 回到设备页：问对端 AI
        self.ui.switch_view("bridge")
        self.assertEqual(self.ui.view, "bridge")
        self._tap(_center(pet_main.RECTS["b_ai_chat"]))
        self._flush()
        self.assertEqual(self.peer_calls[-1][:2], ("b", "ai.chat"))
        self.assertIn("介绍一下你自己", self.peer_calls[-1][2]["message"])
        self.assertIn("对端 b 的 AI 回复", self.ui.bridge_result["title"])
        self.assertIn("你好呀", self.ui.bridge_result["body"])

        # AI 互聊：本端 AI 与对端 AI 各 2 轮
        before = len(self.peer_calls)
        self._tap(_center(pet_main.RECTS["b_ai_auto"]))
        self._flush()
        self.assertEqual(len(self.ai_calls), 2)
        self.assertEqual(len(self.peer_calls) - before, 2)
        self.assertTrue(all(c[1] == "ai.chat" for c in self.peer_calls[before:]))
        self.assertIn("AI 互聊完成", self.ui.bridge_result["title"])
        self.assertIn("本端第 1 句", self.ui.bridge_result["body"])

        # 刷新状态：拉 /pet/status 并回填宠物与链路
        self._tap(_center(pet_main.RECTS["b_refresh"]))
        self._flush()
        self.assertEqual(self.ui.pet["name"], "栗子")
        self.assertEqual(self.ui.pet["level"], 5)
        self.assertIn("状态已刷新", self.ui.bridge_result["title"])
        self.assertIn("可调用 5 项", self.ui.bridge_result["body"])

    def test_61_voice_intents_route_to_bridge_and_stay_in_app(self):
        cases = [
            ("测试连通", "ping"),
            ("链路测试一下", "ping"),
            ("对端系统信息", "info"),
            ("看看对端的设备状态", "info"),
            ("对端拍照", "capture"),
            ("给对端拍张照片", "capture"),
            ("打开对端补光灯", "led_toggle"),
            ("关掉对端的灯", "led_toggle"),
            ("AI互聊", "ai_auto"),
            ("让对端AI和我聊天", "ai_auto"),
        ]
        for phrase, action in cases:
            with self.subTest(phrase=phrase):
                it = pet_main.parse_pet_command(phrase)
                self.assertEqual((it["kind"], it.get("action")), ("bridge", action), phrase)
        it = pet_main.parse_pet_command("问对端AI：今天北京天气怎么样")
        self.assertEqual((it["kind"], it.get("action"), it["text"]), ("bridge", "ai_chat", "今天北京天气怎么样"))
        it2 = pet_main.parse_pet_command("问问对端的AI助手 你好呀")
        self.assertEqual((it2["kind"], it2.get("action"), it2["text"]), ("bridge", "ai_chat", "你好呀"))
        # 不与已有意图混淆
        self.assertEqual(pet_main.parse_pet_command("设备桥状态怎么样")["kind"], "chat")
        self.assertEqual(pet_main.parse_pet_command("让对端查一下温度")["kind"], "delegate")
        self.assertEqual(pet_main.parse_pet_command("拍照")["kind"], "photo")

        # 语音意图通过 execute_intent 触发桥接动作，不退出应用
        self.ui.execute_intent(pet_main.parse_pet_command("问对端AI：你好"))
        self._flush()
        self.assertEqual(self.peer_calls[-1][:2], ("b", "ai.chat"))
        self.assertEqual(self.peer_calls[-1][2]["message"], "你好")
        self.ui.execute_intent(pet_main.parse_pet_command("测试连通"))
        self._flush()
        self.assertEqual(self.peer_calls[-1][:2], ("b", "ping"))
        self.assertFalse(self.ui.stop)
        self.assertIsNone(self.ui.next_app)

    def test_62_peer_error_formatting_and_bridge_view_render(self):
        from unittest import mock

        self.assertEqual(pet_main.peer_tool_alias("b", "camera.capture"), "b_camera_capture")
        self.assertEqual(pet_main.format_peer_error(pet_main.PeerError("ERROR[unavailable]: x"), "direct")[0], "对端未连通")
        self.assertEqual(pet_main.format_peer_error("ERROR[timeout]: x", "direct")[0], "对端响应超时")
        self.assertEqual(pet_main.format_peer_error("ERROR[unknown_tool]: x", "direct")[0], "对端工具未配置")
        self.assertEqual(pet_main.format_peer_error("ERROR[ai_auth]: bad", "hub")[0], "AI 服务鉴权失败")
        t, b = pet_main.format_peer_error(pet_main.AppError("本机 Agent 未配置对端 b 的工具 b_ping"), "direct")
        self.assertEqual(t, "无法执行")
        self.assertIn("b_ping", b)
        self.assertIn("本端 AI 未配置", pet_main.local_ai_error_text("ERROR[ai_config]: no key"))
        self.assertIn("个人 API Key", pet_main.local_ai_error_text("ERROR[ai_config]: "))

        # 设备页渲染：成功 / 失败 / 忙碌 / 长文本都不崩，且底部 6 个 Tab 全部绘制
        self.ui.view = "bridge"
        for res, busy in (
            ({"title": "对端 b 在线", "body": "同步调用往返正常 · 耗时 23 ms", "ok": True}, None),
            ({"title": "对端未连通", "body": "请确认两块板在同一 Wi-Fi/热点、对端 Agent 在线，并已运行 direct-setup 同步地址。" * 2, "ok": False}, "桥·AI 互聊"),
        ):
            self.ui.bridge_result = res
            self.ui.busy_op = busy
            self.ui.busy_label = busy or ""
            texts = []
            orig_draw_text = pet_main.draw_text

            def spy_text(dst, x, y, text, color, font="pet16"):
                texts.append(str(text))
                return orig_draw_text(dst, x, y, text, color, font)

            with mock.patch.object(pet_main, "draw_text", spy_text):
                self.ui.render(preview_mock.MockImageModule.Image(640, 480))
            # 3.5 底部 Tab 按钮已隐藏为滑动指示条：只画当前页名 + 圆点 + 左右矢量箭头（3.7.1 起箭头用折线绘制）
            self.assertIn("设备", texts)
            for gone in ("陪伴", "对话", "画面", "工具", "定时"):
                self.assertNotIn(gone, texts, "底部 6 Tab 按钮已移除，只显示当前页名与圆点")
            self.assertIn(res["title"], texts)
        self.ui.busy_op = None


class HomeDrawerSheetTests(unittest.TestCase):
    """3.1 陪伴页交互重设计：4 个照顾键 + 更多 + 档案全部走底部操作抽屉，其它入口收进二级弹窗。"""

    def setUp(self):
        self.ui = pet_main.PetApp()
        self.ui.pet = {
            "name": "果仔", "level": 3, "xp": 20, "xp_need": 80, "xp_ratio": 0.25,
            "satiety": 70, "mood": 80, "energy": 60, "affection": 50, "nuts": 12,
            "mood_face": "happy", "mood_label": "开心", "resting": False, "form": 1,
            "stage_name": "松果崽", "top_skill": "社交 Lv.2", "next_stage": {"level": 5, "name": "松果精灵"},
            "unread": 0, "friend_count": 1, "memory_count": 4, "badges": ["初次贴贴"],
            "skills": {"shell": {"label": "命令", "lv": 3}, "social": {"label": "社交", "lv": 2}},
            "inbox": [],
        }
        self.ui.bridge = {"peers": ["b"], "link_online": True, "mode": "direct"}
        self.ui.target_peer = "b"
        self.ui.connected = True
        self.ui.reply = "最近的一句话"
        self.calls = []
        self.stub_response = {"ok": True, "reply": "好耶", "message_id": "m-sheet"}

        def fake_action(body, timeout=15.0):
            self.calls.append(dict(body))
            return self.stub_response

        self.ui.client.pet_action = fake_action
        self.ui.client.pet_get = lambda path, timeout=3.0: {"ok": True}
        self.ui.client.ensure_agent = lambda timeout=10.0: True

    def _flush(self, timeout=2.5):
        t0 = time.monotonic()
        while self.ui.busy_op is not None and time.monotonic() - t0 < timeout:
            self.ui.advance()
            time.sleep(0.01)
        self.ui.advance()

    def _tap(self, xy):
        x, y = xy
        self.ui.handle_touch(x, y, False, True, False)
        self.ui.handle_touch(x, y, False, False, True)

    def _row_center(self, kind, rid):
        model = self.ui._sheet_model(kind)
        row = next(r for r in (model.get("rows") or []) if r["id"] == rid)
        return center(row["rect"])

    def _tile_center(self, kind, tid):
        model = self.ui._sheet_model(kind)
        tile = next(t for t in (model.get("tiles") or []) if t["id"] == tid)
        return center(tile["rect"])

    def test_63_sheet_geometry_all_kinds_inside_panel_and_touchable(self):
        for kind in pet_main.SHEET_KINDS:
            with self.subTest(kind=kind):
                model = self.ui._sheet_model(kind)
                self.assertIsNotNone(model)
                px, py, pw, ph = model["panel"]
                self.assertEqual(px, pet_main.SHEET_X)
                self.assertEqual(pw, pet_main.SHEET_W)
                self.assertEqual(py + ph, pet_main.SHEET_BOTTOM)
                self.assertGreaterEqual(py, 60, "抽屉顶部不能盖住顶栏")
                self.assertLessEqual(py + ph, pet_main.SCREEN_H)
                cx, cy, cw, ch = model["close"]
                self.assertTrue(px <= cx and cx + cw <= px + pw and py <= cy and cy + ch <= py + ph)
                rects = [r["rect"] for r in model.get("rows") or []] + [t["rect"] for t in model.get("tiles") or []]
                for rect in rects:
                    rx, ry, rw, rh = rect
                    self.assertGreaterEqual(rh, 46, "抽屉选项触控高度 ≥46")
                    self.assertGreaterEqual(rx, px)
                    self.assertLessEqual(rx + rw, px + pw)
                    self.assertGreaterEqual(ry, py + 60)
                    self.assertLessEqual(ry + rh, py + ph)
                for i, r1 in enumerate(rects):
                    for r2 in rects[i + 1:]:
                        self.assertFalse(rects_overlap(r1, r2), f"{kind} 选项重叠")
        # 4 个照顾抽屉与「更多」抽屉的选项集合
        self.assertEqual([r["id"] for r in self.ui._sheet_model("feed")["rows"]], ["feed_nut", "feed_cake"])
        self.assertEqual([r["id"] for r in self.ui._sheet_model("play")["rows"]], ["play_pat", "play_local", "play_peer"])
        self.assertEqual([r["id"] for r in self.ui._sheet_model("train")["rows"]], ["train_start", "train_delegate"])
        self.assertEqual([r["id"] for r in self.ui._sheet_model("sleep")["rows"]], ["sleep_go", "wake_up"])
        self.assertEqual([r["id"] for r in self.ui._sheet_model("more")["rows"]], ["t_call", "t_ai", "t_remote"])
        self.assertEqual([t["id"] for t in self.ui._sheet_model("more")["tiles"]],
                         ["t_photo", "t_vision", "t_social", "t_inbox", "t_delegate", "t_aiscene", "t_speak", "t_exit"])
        self.assertEqual([r["id"] for r in self.ui._sheet_model("ai")["rows"]], ["ai_begin", "ai_clear"])
        self.assertEqual([r["id"] for r in self.ui._sheet_model("remote")["rows"]], ["remote_begin", "remote_clear"])
        # 训练抽屉附带本领熟练度横条；睡觉抽屉按状态切换 primary 高亮
        tr = self.ui._sheet_model("train")
        self.assertIn("extra", tr)
        ex, ey, ew, eh = tr["extra"]["rect"]
        self.assertLessEqual(ex + ew, 10 + 620)
        self.assertLessEqual(ey + eh, 474)
        sl = self.ui._sheet_model("sleep")
        self.assertTrue(next(r for r in sl["rows"] if r["id"] == "sleep_go")["primary"])
        self.ui.pet["resting"] = True
        sl = self.ui._sheet_model("sleep")
        self.assertTrue(next(r for r in sl["rows"] if r["id"] == "wake_up")["primary"])
        # 松果币不足时蛋糕标签提示不足；对端离线时跨板动作标签提示离线
        self.ui.pet["nuts"] = 3
        cake = next(r for r in self.ui._sheet_model("feed")["rows"] if r["id"] == "feed_cake")
        self.assertEqual(cake["tag"], "松果币不足")
        self.ui.bridge["link_online"] = False
        peer_row = next(r for r in self.ui._sheet_model("play")["rows"] if r["id"] == "play_peer")
        self.assertEqual(peer_row["tag"], "对端离线")
        # 未读为 0 时来信抽屉没有「全部已读」按钮
        self.assertIsNone(self.ui._sheet_model("inbox")["action_rect"])
        self.ui.pet["unread"] = 2
        self.assertIsNotNone(self.ui._sheet_model("inbox")["action_rect"])
        self.assertIsNone(self.ui._sheet_model("nope"))

    def test_64_sheet_open_close_navigation_and_dispatch(self):
        # 点面板外（舞台上方）关闭；点面板内空白不关闭；点 × 关闭
        self._tap(center(pet_main.RECTS["feed"]))
        self.assertEqual(self.ui.sheet, {"kind": "feed"})
        self._tap((320, 100))
        self.assertIsNone(self.ui.sheet)
        self.assertEqual(self.calls, [])
        self._tap(center(pet_main.RECTS["feed"]))
        py = self.ui._sheet_model("feed")["panel"][1]
        self._tap((320, py + 26))
        self.assertEqual(self.ui.sheet, {"kind": "feed"})
        cx, cy, cw, ch = self.ui._sheet_model("feed")["close"]
        self._tap((cx + cw // 2, cy + ch // 2))
        self.assertIsNone(self.ui.sheet)
        self.assertEqual(self.calls, [])

        # 抽屉打开时是模态的：点面板内标题空白处不关闭；点抽屉覆盖的其他位置也只会落到抽屉选项，不会切页
        self._tap(center(pet_main.RECTS["feed"]))
        self._tap((320, py + 26))
        self.assertEqual(self.ui.sheet, {"kind": "feed"})
        self.assertEqual(self.calls, [])
        self._tap((320, 453))  # 原底部 Tab 所在位置，现在被抽屉第二行盖住
        self._flush()
        self.assertEqual(self.ui.view, "home", "抽屉打开时点该区域不会切页")
        self.assertEqual((self.calls[-1]["op"], self.calls[-1].get("food")), ("feed", "cake"))
        self.assertIsNone(self.ui.sheet)
        self.calls.clear()

        # 玩耍 → 贴贴 / 找对端玩
        self._tap(center(pet_main.RECTS["play"]))
        self._tap(self._row_center("play", "play_pat"))
        self._flush()
        self.assertEqual(self.calls[-1]["op"], "pat")
        self._tap(center(pet_main.RECTS["play"]))
        self._tap(self._row_center("play", "play_peer"))
        self._flush()
        self.assertEqual((self.calls[-1]["op"], self.calls[-1]["kind"]), ("social", "play"))
        self.assertEqual(self.calls[-1]["peer"], "b")

        # 训练 → 对端陪练出题（delegate_peer）
        self._tap(center(pet_main.RECTS["train"]))
        self._tap(self._row_center("train", "train_delegate"))
        self._flush()
        self.assertEqual(self.calls[-1]["op"], "delegate_peer")
        self.assertIn("训练", self.calls[-1]["task"])

        # 睡觉：点「盖被子睡觉」回来后立刻回填 resting/四维，不等下一轮状态轮询
        self.stub_response = {"ok": True, "reply": "晚安 Zzz", "care": {"ok": True, "action": "sleep", "text": "晚安 Zzz", "effect": {"anim": "sleep"}, "energy": 9, "satiety": 88, "mood": 77, "nuts": 5}}
        self._tap(center(pet_main.RECTS["sleep"]))
        self._tap(self._row_center("sleep", "sleep_go"))
        self._flush()
        self.assertEqual(self.calls[-1]["op"], "sleep")
        self.assertTrue(self.ui.pet.get("resting"), "睡觉回来应立即置 resting=True")
        self.assertEqual((self.ui.pet.get("energy"), self.ui.pet.get("satiety"), self.ui.pet.get("mood"), self.ui.pet.get("nuts")), (9, 88, 77, 5))
        self._tap(center(pet_main.RECTS["sleep"]))
        sl = self.ui._sheet_model("sleep")
        self.assertEqual([r["id"] for r in sl["rows"] if r.get("primary")], ["wake_up"], "立即打开抽屉就应高亮叫醒")
        self.stub_response = {"ok": True, "reply": "伸个大懒腰", "care": {"ok": True, "action": "wake", "text": "伸个大懒腰", "effect": {"anim": "wake"}, "mood": 81}}
        self._tap(self._row_center("sleep", "wake_up"))
        self._flush()
        self.assertEqual(self.calls[-1]["op"], "wake")
        self.assertFalse(self.ui.pet.get("resting"), "叫醒回来应立即置 resting=False")
        self.stub_response = {"ok": True, "reply": "好耶", "message_id": "m-sheet"}

    def test_65_more_sheet_hidden_entries_and_sub_sheets(self):
        # 更多 → 拍照 / 识图 / 朗读
        self._tap(center(pet_main.RECTS["more_btn"]))
        self.assertEqual(self.ui.sheet, {"kind": "more"})
        self._tap(self._tile_center("more", "t_photo"))
        self._flush()
        self.assertEqual(self.calls[-1]["op"], "capture")
        self._tap(center(pet_main.RECTS["more_btn"]))
        self._tap(self._tile_center("more", "t_vision"))
        self._flush()
        self.assertEqual(self.calls[-1]["op"], "vision_start")
        self._tap(center(pet_main.RECTS["more_btn"]))
        self._tap(self._tile_center("more", "t_speak"))
        self._flush()
        self.assertEqual(self.calls[-1]["op"], "tts")

        # 更多 → 串门社交（二级抽屉原地切换）→ 送礼 / 串门 / 夸夸 / 一起玩
        self._tap(center(pet_main.RECTS["more_btn"]))
        self._tap(self._tile_center("more", "t_social"))
        self.assertEqual(self.ui.sheet, {"kind": "social"})
        self._tap(self._row_center("social", "social_gift"))
        self._flush()
        self.assertEqual((self.calls[-1]["op"], self.calls[-1]["kind"], self.calls[-1]["nuts"]), ("social", "gift", 10))
        for rid, sk in (("social_visit", "visit"), ("social_praise", "praise"), ("social_play", "play")):
            self._tap(center(pet_main.RECTS["more_btn"]))
            self._tap(self._tile_center("more", "t_social"))
            self._tap(self._row_center("social", rid))
            self._flush()
            self.assertEqual((self.calls[-1]["op"], self.calls[-1]["kind"]), ("social", sk), rid)

        # 更多 → 委派对端（二级抽屉）→ 讲个笑话
        self._tap(center(pet_main.RECTS["more_btn"]))
        self._tap(self._tile_center("more", "t_delegate"))
        self.assertEqual(self.ui.sheet, {"kind": "delegate"})
        self._tap(self._row_center("delegate", "del_joke"))
        self._flush()
        self.assertEqual(self.calls[-1]["op"], "delegate_peer")
        self.assertIn("笑话", self.calls[-1]["task"])

        # 更多 → 好友来信（空信箱渲染不崩、无「全部已读」）→ 有未读时点「全部已读」发 read_inbox 并回填 pet
        self._tap(center(pet_main.RECTS["more_btn"]))
        self._tap(self._tile_center("more", "t_inbox"))
        self.assertEqual(self.ui.sheet, {"kind": "inbox"})
        self.ui.render(preview_mock.MockImageModule.Image(640, 480))
        self.ui.pet.update({
            "unread": 2,
            "inbox": [{"from_pet": "栗栗", "kind": "gift", "text": "送你 10 枚松果币！", "read": False}],
        })
        self.stub_response = {"ok": True, "pet": dict(self.ui.pet, unread=0), "inbox": []}
        model = self.ui._sheet_model("inbox")
        self._tap(center(model["action_rect"]))
        self._flush()
        self.assertEqual(self.calls[-1]["op"], "read_inbox")
        self.assertEqual(self.ui.pet["unread"], 0, "已读结果应回填未读数")
        self.stub_response = {"ok": True, "reply": "好耶", "message_id": "m-sheet2"}

        # 舞台「档案」胶囊 → 档案抽屉；点「换个名字」→ cycle_name
        self._tap(center(pet_main.RECTS["dossier_btn"]))
        self.assertEqual(self.ui.sheet, {"kind": "dossier"})
        rr = self.ui._sheet_model("dossier")["rename_rect"]
        self.stub_response = {"ok": True, "reply": "以后我就叫「松松」啦", "name": "松松", "old_name": "果仔", "message_id": "m-rename"}
        self._tap(center(rr))
        self._flush()
        self.assertEqual(self.calls[-1]["op"], "cycle_name")
        self.assertEqual(self.ui.pet.get("name"), "松松", "改名结果应立即回填档案/首页名称，不等下一轮轮询")
        self.stub_response = {"ok": True, "reply": "好耶", "message_id": "m-sheet2"}

    def test_66_voice_open_sheet_and_home_render_sheet_states(self):
        from unittest import mock
        # 语音/文本：打开档案 / 更多；不影响原有意图
        self.assertEqual(pet_main.parse_pet_command("打开档案"), {"kind": "open_sheet", "sheet": "dossier"})
        self.assertEqual(pet_main.parse_pet_command("灵宠档案"), {"kind": "open_sheet", "sheet": "dossier"})
        self.assertEqual(pet_main.parse_pet_command("更多功能"), {"kind": "open_sheet", "sheet": "more"})
        self.assertEqual(pet_main.parse_pet_command("更多操作"), {"kind": "open_sheet", "sheet": "more"})
        self.assertEqual(pet_main.parse_pet_command("打开AI设置"), {"kind": "open_sheet", "sheet": "ai"})
        self.assertEqual(pet_main.parse_pet_command("配置API Key"), {"kind": "open_sheet", "sheet": "ai"})
        self.assertEqual(pet_main.parse_pet_command("扫码配对"), {"kind": "open_sheet", "sheet": "ai"})
        self.assertEqual(pet_main.parse_pet_command("远端配置"), {"kind": "open_sheet", "sheet": "remote"})
        self.assertEqual(pet_main.parse_pet_command("打开远端设置"), {"kind": "open_sheet", "sheet": "remote"})
        self.assertEqual(pet_main.parse_pet_command("配置远端服务器"), {"kind": "open_sheet", "sheet": "remote"})
        self.assertEqual(pet_main.parse_pet_command("打电话"), {"kind": "call"})
        self.assertEqual(pet_main.parse_pet_command("我们语音通话吧"), {"kind": "call"})
        self.assertEqual(pet_main.parse_pet_command("喂食")["kind"], "care")
        self.assertEqual(pet_main.parse_pet_command("拍照")["kind"], "photo")
        self.assertEqual(pet_main.parse_pet_command("今天天气怎么样")["kind"], "chat")
        self.ui.view = "chat"
        self.ui.execute_intent(pet_main.parse_pet_command("灵宠档案"))
        self.assertEqual(self.ui.view, "home", "在别的 Tab 说「打开档案」应切回陪伴页并弹出抽屉")
        self.assertEqual(self.ui.sheet, {"kind": "dossier"})
        # 其他语音指令会先收起抽屉
        self.ui.execute_intent(pet_main.parse_pet_command("喂食"))
        self.assertIsNone(self.ui.sheet)
        self._flush()

        # 渲染：每个抽屉都能安全画出来，且关键文案出现
        texts = []
        orig_draw_text = pet_main.draw_text

        def spy_text(dst, x, y, text, color, font="pet16"):
            texts.append(str(text))
            return orig_draw_text(dst, x, y, text, color, font)

        self.ui.pet.update({"nuts": 12, "unread": 1, "inbox": [{"from_pet": "栗栗", "kind": "message", "text": "来串门呀", "read": False}],
                            "scene": {"theme_override": "winter_day", "snowman": 0}})
        expected = {
            "feed": ["喂食", "松子", "蜂蜜蛋糕"],
            "play": ["玩耍", "贴贴 · 摸摸头", "堆雪人", "打雪仗 · 联机", "冬季限定"],
            "train": ["训练", "开始特训", "本领熟练度", "命令 Lv.3"],
            "sleep": ["睡觉", "盖被子睡觉", "叫醒果仔"],
            "more": ["更多操作", "AI 设置", "远端配置", "拍照", "识图", "串门社交", "好友来信", "委派对端", "朗读", "退出应用"],
            "social": ["串门社交", "去串门", "一起玩", "送松果礼", "夸夸对端"],
            "delegate": ["委派对端", "问问对端在干嘛", "让对端讲个笑话", "求一句鼓励"],
            "dossier": ["灵宠档案", "本领熟练度", "距进化", "换个名字", "初次贴贴"],
            "inbox": ["好友来信", "全部已读", "栗栗 · 传话"],
            "ai": ["AI 设置", "等待生成二维码", "生成配对二维码", "清除 API Key", "全链路自检"],
            "remote": ["远端配置", "尚未配置远端", "生成配置二维码", "清除远端配置"],
            "extcap": ["添加能力", "等待生成二维码", "生成配置二维码", "关闭配置页"],
            "tooladd": ["添加常用工具", "查温度", "磁盘占用", "进程排行", "添加"],
            "toolmgr": ["管理工具", "还没有自定义工具"],
            "diary": ["今日与我", "写今天的日记"],
            "achv": ["成就图鉴", "刷新进度"],
            "report": ["成长周报", "导出成长档案"],
            "aiscene": ["AI 场景导演", "AI 场景", "本地"],
        }
        for kind in pet_main.SHEET_KINDS:
            texts.clear()
            self.ui.sheet = {"kind": kind}
            dst = preview_mock.MockImageModule.Image(640, 480, preview_mock.MockImageModule.Format.FMT_RGB888)
            with mock.patch.object(pet_main, "draw_text", side_effect=spy_text):
                self.ui.render(dst)
            joined = "\n".join(texts)
            for want in expected[kind]:
                self.assertIn(want, joined, f"{kind} 抽屉应绘制「{want}」")
        self.ui.sheet = None

        # 陪伴页本体渲染（3.5 简化版）：Dock 4 个圆形照顾键 + 按住说话长条 + 右上「更多 / 档案」小胶囊 + 4 项状态条
        texts.clear()
        dst = preview_mock.MockImageModule.Image(640, 480, preview_mock.MockImageModule.Format.FMT_RGB888)
        with mock.patch.object(pet_main, "draw_text", side_effect=spy_text):
            self.ui.render(dst)
        joined = "\n".join(texts)
        for want in ("喂食", "玩耍", "训练", "睡觉", "更多", "按住说话", "档案",
                     "饱食", "70", "心情", "80", "精力", "60", "亲密", "50"):
            self.assertIn(want, joined, f"陪伴页应绘制「{want}」")
        for gone in ("拍照", "识图", "串门", "EXP", "设备桥", "退出"):
            self.assertNotIn(gone, texts, f"陪伴页不再直接摆「{gone}」")
        self.assertNotIn("全权限 Agent", texts, "舞台不再堆「全权限 Agent」静态胶囊")
        self.assertNotIn("距进化", texts, "舞台不再堆「距进化」静态文案")
        # 缓存路径下抽屉也要画出来（真机走 to_jpeg 画布缓存）
        texts.clear()
        cache_canvas = preview_mock.MockImageModule.Image(640, 480)
        cache_canvas.to_jpeg = lambda *a, **kw: b""
        self.ui.sheet = {"kind": "more"}
        with mock.patch.object(pet_main, "draw_text", side_effect=spy_text):
            self.ui.render(cache_canvas)
        self.assertIn("更多操作", "\n".join(texts), "缓存底板路径下抽屉也应被绘制")
        self.ui.sheet = None

    def _qr_rows_33(self):
        return ["".join("1" if (r + c) % 2 == 0 else "0" for c in range(33)) for r in range(33)]

    def _ai_begin_response(self, configured=False):
        return {
            "ok": True, "active": True, "code": "123456", "host": "10.0.0.5", "port": 45678,
            "url": "http://10.0.0.5:45678/ai-setup?code=123456", "expires_in": 300,
            "qr_size": 33, "qr_rows": self._qr_rows_33(),
            "ai": {"configured": configured, "enabled": True, "model": "MiniCPM5-1B",
                   "endpoint": "https://api.modelbest.cn/v1", "note": ""},
            "reply": "配对页已开启",
        }

    def _remote_begin_response(self):
        return {
            "ok": True, "active": True, "code": "654321", "host": "10.0.0.5", "port": 45679,
            "url": "http://10.0.0.5:45679/remote-setup?code=654321", "expires_in": 300,
            "qr_size": 33, "qr_rows": self._qr_rows_33(),
            "remote": {"configured": False, "server": "", "device_id": "a", "device_name": "果仔-a",
                       "registered": False, "online": False, "last_error": "", "last_error_code": ""},
            "reply": "远端配置页已开启",
        }

    def _ext_begin_response(self):
        return {
            "ok": True, "active": True, "code": "135790", "host": "10.0.0.5", "port": 45680,
            "url": "http://10.0.0.5:45680/ext-setup?code=135790", "expires_in": 300,
            "qr_size": 33, "qr_rows": self._qr_rows_33(),
            "snapshot": {"http_count": 1, "mcp_count": 1, "mcp_servers": [{"name": "demo", "url": "http://10.0.0.9/mcp", "enabled": True, "tools": ["w1"], "error": "", "has_token": False}]},
            "reply": "能力配置页已开启",
        }

    def _render_texts(self):
        texts = []
        orig = pet_main.draw_text

        def spy(dst, x, y, text, color, font="pet16"):
            texts.append(str(text))
            return orig(dst, x, y, text, color, font)

        dst = preview_mock.MockImageModule.Image(640, 480, preview_mock.MockImageModule.Format.FMT_RGB888)
        with mock.patch.object(pet_main, "draw_text", side_effect=spy):
            self.ui.render(dst)
        return "\n".join(texts)

    def _wait_call(self, op, timeout=1.5):
        t0 = time.monotonic()
        while time.monotonic() - t0 < timeout:
            if any(c.get("op") == op for c in self.calls):
                return True
            time.sleep(0.01)
        return any(c.get("op") == op for c in self.calls)

    def test_67_ai_sheet_auto_begin_qr_render_and_close_cancels(self):
        self.ui.ai_info = {"configured": False, "enabled": True, "model": "MiniCPM5-1B", "endpoint": "https://api.modelbest.cn/v1"}
        self.stub_response = self._ai_begin_response()
        # 更多 → AI 设置（顶部整行入口）：未配置时自动请求生成二维码
        self._tap(center(pet_main.RECTS["more_btn"]))
        self.assertEqual(self.ui.sheet, {"kind": "more"})
        self._tap(self._row_center("more", "t_ai"))
        self.assertEqual(self.ui.sheet, {"kind": "ai"})
        self._flush()
        self.assertEqual(self.calls[-1]["op"], "ai_setup_begin")
        setup = self.ui._ai_setup
        self.assertIsInstance(setup, dict)
        self.assertTrue(setup["active"])
        self.assertEqual(setup["code"], "123456")
        self.assertEqual(len(setup["qr_rows"]), 33)
        self.assertGreater(setup["deadline"], time.monotonic())

        # 二维码视图文案 + 渲染不崩
        ai_model = self.ui._sheet_model("ai")
        self.assertEqual(ai_model["rows"][0]["tag"], "待扫码")
        self.assertEqual(ai_model["rows"][0]["title"], "重新生成二维码")
        joined = self._render_texts()
        for want in ("AI 设置", "等待扫码", "配对码 123456", "重新生成二维码", "清除 API Key", "10.0.0.5:45678"):
            self.assertIn(want, joined)
        self.assertTrue(any(t.startswith("剩余 ") for t in joined.split("\n")), "应显示配对倒计时")

        # 重新生成二维码：再次下发 ai_setup_begin
        before = len(self.calls)
        self._tap(self._row_center("ai", "ai_begin"))
        self._flush()
        self.assertEqual(len(self.calls), before + 1)
        self.assertEqual(self.calls[-1]["op"], "ai_setup_begin")

        # 关闭抽屉（×）应清空会话并通知后台取消，避免临时端口残留
        cx, cy, cw, ch = self.ui._sheet_model("ai")["close"]
        self._tap((cx + cw // 2, cy + ch // 2))
        self.assertIsNone(self.ui.sheet)
        self.assertIsNone(self.ui._ai_setup)
        self.assertTrue(self._wait_call("ai_setup_cancel"), "关闭 AI 抽屉应调用 ai_setup_cancel")

    def test_68_ai_sheet_connected_clear_and_event_refresh(self):
        self.ui.ai_info = {"configured": True, "enabled": True, "model": "gpt-4o-mini",
                           "endpoint": "https://api.openai.com/v1", "note": ""}
        # 已配置时打开抽屉不自动生成二维码
        self.ui.execute_intent({"kind": "open_sheet", "sheet": "ai"})
        self.assertEqual(self.ui.sheet, {"kind": "ai"})
        self._flush()
        self.assertEqual(self.calls, [])
        joined = self._render_texts()
        for want in ("AI 设置", "云端已连接", "云端模型已连接，可直接对话", "重新生成二维码", "清除 API Key",
                     "gpt-4o-mini", "api.openai.com/v1", "权限 0600"):
            self.assertIn(want, joined)
        self.assertNotIn("配对码", joined)

        # 清除 API Key：结果回填 ai_info，抽屉内状态变为未配置（仅本地规则模式）
        self.stub_response = {
            "ok": True, "cleared": True, "reply": "已清除本机 AI Key：未配置 Key 时仅走本地规则模式（离线可用）。",
            "ai": {"configured": False, "enabled": True, "model": "gpt-4o-mini",
                   "endpoint": "https://api.openai.com/v1", "note": "尚未配置个人 API Key"},
        }
        self._tap(self._row_center("ai", "ai_clear"))
        self._flush()
        self.assertEqual(self.calls[-1]["op"], "ai_clear_key")
        self.assertFalse(self.ui.ai_info.get("configured"))
        self.assertIsNone(self.ui._ai_setup)
        joined = self._render_texts()
        for want in ("仅本地规则", "等待生成二维码", "生成配对二维码", "当前未配置 API Key"):
            self.assertIn(want, joined)

        # 再点生成二维码 → 收到 ai_config_changed 事件后立刻切回已连接态
        self.stub_response = self._ai_begin_response()
        self._tap(self._row_center("ai", "ai_begin"))
        self._flush()
        self.assertTrue(self.ui._ai_setup["active"])
        self.ui._handle_event({"type": "ai_config_changed", "configured": True, "model": "deepseek-chat",
                               "endpoint": "https://api.deepseek.com/v1"})
        self.assertIsNone(self.ui._ai_setup)
        self.assertTrue(self.ui.ai_info.get("configured"))
        self.assertEqual(self.ui.ai_info.get("model"), "deepseek-chat")
        self.assertTrue(self.ui.chat_messages and "云端模型已连接" in self.ui.chat_messages[-1]["text"])
        joined = self._render_texts()
        self.assertIn("云端模型已连接", joined)
        self.assertIn("deepseek-chat", joined)
        self.assertIn("api.deepseek.com/v1", joined)

    def test_69_ai_expired_render_and_late_begin_cancel(self):
        self.ui.ai_info = {"configured": False, "enabled": True, "model": "MiniCPM5-1B", "endpoint": "https://api.modelbest.cn/v1"}
        # 已过期的二维码：显示过期卡片与「重新生成二维码」
        self.ui.sheet = {"kind": "ai"}
        self.ui._ai_setup = {
            "active": True, "code": "123456", "url": "http://10.0.0.5:45678/ai-setup?code=123456",
            "port": 45678, "qr_size": 33, "qr_rows": self._qr_rows_33(),
            "deadline": time.monotonic() - 3, "expires_in": 300,
        }
        joined = self._render_texts()
        for want in ("二维码已过期", "重新生成二维码", "已过期"):
            self.assertIn(want, joined)
        row = self.ui._sheet_model("ai")["rows"][0]
        self.assertEqual(row["tag"], "已过期")
        # 生成请求晚到但抽屉已关闭：不应保留本地会话，并通知后台取消
        self.ui.sheet = None
        self.ui._ai_setup = None
        self.ui._handle_ai_result("AI配对", self._ai_begin_response(), None)
        self.assertIsNone(self.ui._ai_setup)
        self.assertTrue(self._wait_call("ai_setup_cancel"))
        # 错误结果提示
        self.ui._handle_ai_result("AI配对", None, RuntimeError("连接后台超时"))
        self.assertEqual(self.ui.title, "AI 设置没成功")
        self.assertIn("连接后台超时", self.ui.reply)

    def test_70_remote_sheet_auto_begin_qr_render_and_close_cancels(self):
        self.ui.remote_info = {"configured": False, "server": "", "device_id": "a", "device_name": "果仔-a",
                               "registered": False, "online": False}
        self.stub_response = self._remote_begin_response()
        # 更多 → 远端配置：未配置时自动请求生成二维码
        self._tap(center(pet_main.RECTS["more_btn"]))
        self.assertEqual(self.ui.sheet, {"kind": "more"})
        self._tap(self._row_center("more", "t_remote"))
        self.assertEqual(self.ui.sheet, {"kind": "remote"})
        self._flush()
        self.assertEqual(self.calls[-1]["op"], "remote_setup_begin")
        setup = self.ui._remote_setup
        self.assertIsInstance(setup, dict)
        self.assertTrue(setup["active"])
        self.assertEqual(setup["code"], "654321")
        self.assertEqual(len(setup["qr_rows"]), 33)
        self.assertGreater(setup["deadline"], time.monotonic())

        remote_model = self.ui._sheet_model("remote")
        self.assertEqual(remote_model["rows"][0]["tag"], "待扫码")
        self.assertEqual(remote_model["rows"][0]["title"], "重新生成二维码")
        more_model = self.ui._sheet_model("more")
        self.assertEqual(next(r for r in more_model["rows"] if r["id"] == "t_remote")["tag"], "待扫码")
        joined = self._render_texts()
        for want in ("远端配置", "待扫码", "配置码 654321", "重新生成二维码", "清除远端配置", "尚未配置远端服务器"):
            self.assertIn(want, joined)

        # 关闭抽屉：清本地会话并通知后台取消临时配置服务
        cx, cy, cw, ch = remote_model["close"]
        self._tap((cx + cw // 2, cy + ch // 2))
        self.assertIsNone(self.ui.sheet)
        self.assertIsNone(self.ui._remote_setup)
        self.assertTrue(self._wait_call("remote_setup_cancel"), "关闭远端配置抽屉应调用 remote_setup_cancel")

        # 生成请求晚到但抽屉已关闭：不保留本地会话，并取消后台会话
        self.calls.clear()
        self.ui.sheet = None
        self.ui._remote_setup = None
        self.ui._handle_remote_result("远端配置码", self._remote_begin_response(), None)
        self.assertIsNone(self.ui._remote_setup)
        self.assertTrue(self._wait_call("remote_setup_cancel"))
        # 错误结果提示
        self.ui._handle_remote_result("远端配置码", None, RuntimeError("连接后台超时"))
        self.assertEqual(self.ui.title, "远端配置没成功")
        self.assertIn("连接后台超时", self.ui.reply)

    def test_71_remote_sheet_connected_error_event_and_clear(self):
        registered_remote = {
            "configured": True, "server": "https://bridge.example.com:17900", "device_id": "a",
            "device_name": "果仔-a", "registered": True, "online": True, "last_error": "", "last_error_code": "",
        }
        self.ui.remote_info = dict(registered_remote)
        # 已配置时打开抽屉不自动生成二维码
        self.ui.execute_intent({"kind": "open_sheet", "sheet": "remote"})
        self.assertEqual(self.ui.sheet, {"kind": "remote"})
        self._flush()
        self.assertEqual(self.calls, [])
        joined = self._render_texts()
        for want in ("远端配置", "已注册在线", "bridge.example.com:17900", "ID a · 果仔-a",
                     "设备 果仔-a", "重新生成二维码", "清除远端配置"):
            self.assertIn(want, joined)
        more_model = self.ui._sheet_model("more")
        self.assertEqual(next(r for r in more_model["rows"] if r["id"] == "t_remote")["tag"], "已注册")

        # 清除远端配置
        self.ui.remote_info = {
            "configured": True, "server": "https://bridge.example.com:17900", "device_id": "a",
            "device_name": "果仔-a", "registered": True, "online": True,
        }
        self.stub_response = {
            "ok": True,
            "remote": {"configured": False, "server": "", "device_id": "a", "device_name": "果仔-a",
                       "registered": False, "online": False},
            "reply": "已清除远端配置，板子不再向远端服务器注册。",
        }
        self._tap(self._row_center("remote", "remote_clear"))
        self._flush()
        self.assertEqual(self.calls[-1]["op"], "remote_clear")
        self.assertEqual(self.ui.title, "远端配置")
        self.assertFalse(self.ui.remote_info.get("configured"))
        self.ui.sheet = {"kind": "remote"}
        joined = self._render_texts()
        for want in ("尚未配置远端", "生成配置二维码"):
            self.assertIn(want, joined)

        # 手机页保存成功后后台推送 remote_changed 事件：更新状态并清掉二维码会话
        self.ui._remote_setup = {"active": True, "code": "654321", "qr_rows": self._qr_rows_33(),
                                 "deadline": time.monotonic() + 200}
        self.ui._handle_event({"type": "remote_changed", "remote": registered_remote})
        self.assertIsNone(self.ui._remote_setup)
        self.assertEqual(self.ui.remote_info.get("server"), "https://bridge.example.com:17900")
        self.assertTrue(self.ui.chat_messages and "已连接到远端服务器" in self.ui.chat_messages[-1]["text"])

        # 名称冲突重试态：展示错误码与错误文案
        self.ui.remote_info = {
            "configured": True, "server": "http://10.0.0.2:17900", "device_id": "a", "device_name": "果仔-a",
            "registered": False, "online": False, "last_error": "设备名称已被占用",
            "last_error_code": "name_conflict",
        }
        joined = self._render_texts()
        for want in ("重试中", "尚未注册成功", "设备名称已被占用", "错误码 name_conflict"):
            self.assertIn(want, joined)

        # 二维码过期状态（未配置远端时展示过期卡片）
        self.ui.remote_info = {"configured": False, "server": "", "device_id": "a", "device_name": "果仔-a",
                               "registered": False, "online": False}
        self.ui._remote_setup = {"active": True, "code": "654321", "qr_rows": self._qr_rows_33(),
                                 "deadline": time.monotonic() - 2}
        joined = self._render_texts()
        for want in ("二维码已过期", "重新生成二维码", "已过期"):
            self.assertIn(want, joined)

    def test_72_poller_seq_zero_does_not_skip_first_event(self):
        ui = pet_main.PetApp()
        ui.client.ensure_agent = lambda timeout=10.0: True
        ui.client.pet_get = lambda path, timeout=3.0: {"ok": True}
        polls = {"events": 0}
        remote_snap = {
            "configured": True, "server": "https://bridge.example.com:17900", "device_id": "a",
            "device_name": "果仔-a", "registered": True, "online": True,
        }

        def fake_get(path, timeout=3.0):
            if path.startswith("/pet/status"):
                return {"ok": True, "pet": {"name": "果仔"}, "bridge": {}, "ai": {}, "remote": {}, "history": []}
            if "after=999999999" in path:
                # 首次同步时后台还没有任何事件，last_seq 合法地等于 0
                return {"events": [], "last_seq": 0, "boot_id": "B1"}
            if path.startswith("/pet/events"):
                polls["events"] += 1
                if polls["events"] == 1:
                    return {"events": [], "last_seq": 0, "boot_id": "B1"}
                return {"events": [{"seq": 1, "type": "remote_changed", "remote": remote_snap}],
                        "last_seq": 1, "boot_id": "B1"}
            return {}

        ui.client.pet_get = fake_get
        ui._remote_setup = {"active": True, "code": "654321", "qr_rows": self._qr_rows_33(),
                            "deadline": time.monotonic() + 100}
        ui._start_poller()
        try:
            t0 = time.monotonic()
            while time.monotonic() - t0 < 3.0 and not ui.remote_info.get("registered"):
                ui.advance()
                time.sleep(0.05)
            ui.advance()
        finally:
            ui._poller_stop.set()
        self.assertEqual(ui.remote_info.get("server"), "https://bridge.example.com:17900")
        self.assertIsNone(ui._remote_setup, "remote_changed 事件应取消本地二维码会话")
        self.assertTrue(any("已连接到远端服务器" in str(m.get("text")) for m in ui.chat_messages))
        self.assertGreaterEqual(polls["events"], 2, "last_seq=0 初始化后应继续拉取新事件")

    def test_73_clear_event_does_not_kill_new_qr_session(self):
        ui = pet_main.PetApp()
        ui.sheet = {"kind": "remote"}
        ui._remote_setup = {"active": True, "code": "512340", "qr_rows": self._qr_rows_33(),
                            "deadline": time.monotonic() + 100}
        # 上一轮清除留下的 remote_changed（未配置/未注册）晚到，不能清掉刚自动生成的新二维码
        ui._handle_event({"type": "remote_changed", "remote": {
            "configured": False, "server": "", "device_id": "a", "device_name": "果仔-a",
            "registered": False, "online": False,
        }})
        self.assertTrue((ui._remote_setup or {}).get("active"), "未注册的旧事件不应取消新二维码")
        self.assertEqual((ui._remote_setup or {}).get("code"), "512340")
        # 真正注册成功的 remote_changed 仍应收掉二维码
        ui._handle_event({"type": "remote_changed", "remote": {
            "configured": True, "server": "https://bridge.example.com:17900", "device_id": "a",
            "device_name": "果仔-a", "registered": True, "online": True,
        }})
        self.assertIsNone(ui._remote_setup)

    def test_74_tools_add_ext_button_and_voice_open_extcap_auto_begin(self):
        self.assertEqual(pet_main.parse_pet_command("添加能力"), {"kind": "open_sheet", "sheet": "extcap"})
        self.assertEqual(pet_main.parse_pet_command("扫码加能力"), {"kind": "open_sheet", "sheet": "extcap"})
        self.assertEqual(pet_main.parse_pet_command("能力管理"), {"kind": "open_sheet", "sheet": "extcap"})
        # 工具页：可绘制「＋ 扫码加能力」按钮，点击直接打开能力配置抽屉并自动生成二维码
        self.stub_response = self._ext_begin_response()
        self.ui.view = "tools"
        self.ui.sheet = None
        joined = self._render_texts()
        self.assertIn("＋ 扫码加能力", joined)
        self.calls.clear()
        self._tap(_center(pet_main.RECTS["tools_add_ext"]))
        self.assertEqual(self.ui.sheet, {"kind": "extcap"})
        self._flush()
        self.assertEqual(self.calls[-1]["op"], "ext_setup_begin")
        setup = self.ui._ext_setup
        self.assertIsInstance(setup, dict)
        self.assertTrue(setup["active"])
        self.assertEqual(setup["code"], "135790")
        self.assertEqual(len(setup["qr_rows"]), 33)
        self.assertEqual(len(self.ui.external_servers), 1, "begin 返回的 snapshot 应回填 MCP 服务数")
        model = self.ui._sheet_model("extcap")
        self.assertEqual(model["rows"][0]["tag"], "待扫码")
        self.assertEqual(model["rows"][0]["title"], "重新生成二维码")
        joined = self._render_texts()
        for want in ("添加能力", "等待扫码", "配置码 135790", "重新生成二维码", "关闭配置页",
                     "HTTP 0 个 · MCP 服务 1 个", "10.0.0.5:45680", "扫码加能力"):
            if want == "扫码加能力":
                continue
            self.assertIn(want, joined)
        self.assertTrue(any(t.startswith("剩余 ") for t in joined.split("\n")), "应显示配置页倒计时")

        # 重新生成二维码：再次请求 ext_setup_begin
        before = len(self.calls)
        self._tap(self._row_center("extcap", "extcap_begin"))
        self._flush()
        self.assertEqual(len(self.calls), before + 1)
        self.assertEqual(self.calls[-1]["op"], "ext_setup_begin")

        # 关闭抽屉（×）应清空会话并通知后台取消临时配置页
        cx, cy, cw, ch = model["close"]
        self._tap((cx + cw // 2, cy + ch // 2))
        self.assertIsNone(self.ui.sheet)
        self.assertIsNone(self.ui._ext_setup)
        self.assertTrue(self._wait_call("ext_setup_cancel"), "关闭能力配置抽屉应调用 ext_setup_cancel")

    def test_75_extcap_expired_render_close_row_and_late_result(self):
        self.ui.sheet = {"kind": "extcap"}
        self.ui._ext_setup = {
            "active": True, "code": "135790", "url": "http://10.0.0.5:45680/ext-setup?code=135790",
            "port": 45680, "qr_size": 33, "qr_rows": self._qr_rows_33(),
            "deadline": time.monotonic() - 3, "expires_in": 300,
        }
        joined = self._render_texts()
        for want in ("二维码已过期", "重新生成二维码", "添加能力"):
            self.assertIn(want, joined)
        self.assertEqual(self.ui._sheet_model("extcap")["rows"][0]["tag"], "已过期")

        # 「关闭配置页」行：关闭抽屉并取消
        self.stub_response = self._ext_begin_response()
        self.ui.sheet = {"kind": "extcap"}
        self.ui._ext_setup = {
            "active": True, "code": "135790", "qr_rows": self._qr_rows_33(),
            "deadline": time.monotonic() + 200,
        }
        self._tap(self._row_center("extcap", "extcap_close"))
        self.assertIsNone(self.ui.sheet)
        self.assertIsNone(self.ui._ext_setup)
        self.assertTrue(self._wait_call("ext_setup_cancel"))

        # 生成请求晚到但抽屉已关闭：不保留本地会话，并通知后台取消
        self.calls.clear()
        self.ui.sheet = None
        self.ui._ext_setup = None
        self.ui._handle_ext_setup_result("能力配置码", self._ext_begin_response(), None)
        self.assertIsNone(self.ui._ext_setup)
        self.assertTrue(self._wait_call("ext_setup_cancel"))
        # 错误结果提示
        self.ui._handle_ext_setup_result("能力配置码", None, RuntimeError("连接后台超时"))
        self.assertEqual(self.ui.title, "能力配置没启动")
        self.assertIn("连接后台超时", self.ui.reply)

    def test_76_tool_changed_event_refreshes_tool_list(self):
        self.ui.external_servers = []
        self.stub_response = {
            "ok": True, "tools": [], "external_tools": [{"id": "ext_demo_w1", "name": "w1", "kind": "mcp", "server": "demo"}],
            "external_servers": [{"name": "demo", "url": "http://10.0.0.9/mcp", "enabled": True, "tools": ["w1"], "error": "", "has_token": False}],
            "external_http_count": 0, "external_mcp_count": 1, "external_errors": [],
        }
        self.ui.view = "tools"
        self.ui._handle_event({"type": "tool_changed"})
        self.assertTrue(self._wait_call("tool_list"), "tool_changed 事件应触发 tool_list 刷新")
        t0 = time.monotonic()
        while time.monotonic() - t0 < 1.5 and not self.ui.external_servers:
            self.ui.advance()
            time.sleep(0.01)
        self.assertEqual(len(self.ui.external_servers), 1)
        self.assertEqual(len(self.ui.external_tools), 1)
        joined = self._render_texts()
        self.assertIn("HTTP 0 · MCP 服务 1 · 手机扫码配置", joined)
        self.assertIn("＋ 扫码加能力", joined)


class RealtimeCallUITests(unittest.TestCase):
    """3.4 实时 AI 通话：更多抽屉入口、整屏模态、挂断/静音热区、事件回填与半双工送麦。"""

    def setUp(self):
        self.ui = pet_main.PetApp()
        self.ui.pet = {
            "name": "果仔", "level": 3, "xp": 20, "xp_need": 80, "xp_ratio": 0.25,
            "satiety": 70, "mood": 80, "energy": 60, "affection": 50, "nuts": 12,
            "mood_face": "happy", "mood_label": "开心", "resting": False, "form": 1,
            "stage_name": "松果崽", "top_skill": "社交 Lv.2", "next_stage": {"level": 5, "name": "松果精灵"},
            "unread": 0, "friend_count": 1, "memory_count": 4, "badges": [],
            "skills": {}, "inbox": [],
        }
        self.ui.connected = True
        self.ui.ai_info = {"configured": True, "model": "MiniCPM-o-5.5"}
        self.calls = []
        self.take_events = []
        self.feed_gate = threading.Event()

        def fake_action(body, timeout=15.0):
            self.calls.append(dict(body))
            op = body.get("op")
            if op == "call_start":
                return {"ok": True, "state": "listening"}
            if op == "call_take":
                events, self.take_events = self.take_events, []
                return {"ok": True, "state": "speaking" if events else "listening", "events": events}
            if op == "call_feed":
                self.feed_gate.set()
                return {"ok": True}
            if op == "call_stop":
                return {"ok": True}
            return {"ok": True, "reply": "好耶", "message_id": "m-call"}

        self.ui.client.pet_action = fake_action
        self.ui.client.pet_get = lambda path, timeout=3.0: {"ok": True}
        self.ui.client.ensure_agent = lambda timeout=10.0: True
        self.ui.recorder = FakeRecorder()

    def tearDown(self):
        self.ui._call_stop.set()
        self.ui.end_call()

    def _tap(self, xy):
        x, y = xy
        self.ui.handle_touch(x, y, False, True, False)
        self.ui.handle_touch(x, y, False, False, True)

    def _wait(self, cond, timeout=2.5):
        t0 = time.monotonic()
        while time.monotonic() - t0 < timeout:
            if cond():
                return True
            time.sleep(0.01)
        return False

    def _calls(self, op):
        return [c for c in self.calls if c.get("op") == op]

    def test_70_more_sheet_has_call_entry(self):
        model = self.ui._sheet_model("more")
        ids = [r["id"] for r in model["rows"]]
        self.assertEqual(ids[0], "t_call", "AI 通话放在更多抽屉第一行")
        call_row = model["rows"][0]
        self.assertEqual(call_row["icon"], "call")
        self.assertTrue(call_row["primary"], "已配 AI 时通话是主推操作")

    def test_71_start_call_opens_modal_and_reaches_listening(self):
        self.ui.sheet = {"kind": "more"}
        self.ui.start_call()
        self.assertTrue(self.ui.call["on"])
        self.assertEqual(self.ui.sheet, None, "开机通话应关掉抽屉")
        self.assertTrue(self._wait(lambda: self.ui.call["state"] == "listening"))
        self.assertEqual(len(self._calls("call_start")), 1, "只发一次 call_start")

        # 模态期间点底层滑动箭头不切页，点静音只切开关
        self._tap(_center(pet_main.SWIPE_NEXT_RECT))
        self.assertEqual(self.ui.view, "home")
        self._tap(_center(pet_main.CALL_RECT_MUTE))
        self.assertTrue(self.ui.call["muted"])
        self._tap(_center(pet_main.CALL_RECT_MUTE))
        self.assertFalse(self.ui.call["muted"])

        # 整屏模态可安全渲染
        canvas = preview_mock.MockImageModule.Image(640, 480)
        self.ui.render(canvas)
        self.assertEqual(canvas._img.size, (640, 480))

    def test_72_take_events_fill_text_and_audio_then_hangup(self):
        self.ui.start_call()
        self.assertTrue(self._wait(lambda: self.ui.call["state"] == "listening"))
        import struct
        pcm = struct.pack("<5h", 100, -100, 300, -300, 500)
        self.take_events = [
            {"type": "text", "text": "我在呢"},
            {"type": "audio", "pcm_b64": base64.b64encode(pcm).decode("ascii")},
            {"type": "turn_end", "text": "我在呢，今天想玩点啥？"},
        ]
        self.assertTrue(self._wait(lambda: "今天想玩点啥" in str(self.ui.call["text"])))
        self.assertTrue(
            any("今天想玩点啥" in str(m.get("text") or "") for m in self.ui.chat_messages),
            "一轮说完要写进对话历史",
        )
        self._tap(_center(pet_main.CALL_RECT_HANG))
        self.assertFalse(self.ui.call["on"])
        self.assertEqual(self.ui.call["state"], "closed")
        self.assertTrue(self._wait(lambda: bool(self._calls("call_stop")), ), "挂断应通知后台停会话")
        # 收尾后不再继续 take，避免空转打后台
        n = len(self._calls("call_take"))
        time.sleep(0.4)
        self.assertLessEqual(len(self._calls("call_take")), n + 3)

    def test_73_call_requires_ai_key(self):
        self.ui.ai_info = {"configured": False}
        self.ui.start_call()
        self.assertFalse(self.ui.call["on"], "没配 Key 不进通话")
        self.assertIn("AI", str(self.ui.title))
        self.assertEqual(self._calls("call_start"), [])


class AgentVoiceQueueTests(unittest.TestCase):
    """回归：语音 Agent 不再吞话 —— 忙时排队、忙完自动接上；ASR 空文本给出提示；忙时也允许先录音。"""

    def setUp(self):
        self.ui = pet_main.PetApp()
        self.ui.pet = {
            "name": "果仔", "level": 3, "mood_face": "happy", "form": 1, "stage_name": "松果崽",
            "satiety": 70, "mood": 80, "energy": 60, "affection": 50, "nuts": 12,
            "xp": 20, "xp_need": 80, "xp_ratio": 0.25,
        }
        self.ui.connected = True
        self.calls = []

        def fake_action(body, timeout=15.0):
            self.calls.append(dict(body))
            return {"ok": True, "reply": "好嘞，已经处理～", "message_id": "m-queue-%d" % len(self.calls), "mode": "reflex"}

        self.ui.client.pet_action = fake_action
        self.ui.client.pet_get = lambda path, timeout=3.0: {"ok": True}
        self.ui.client.ensure_agent = lambda timeout=10.0: True

    def _wait_idle(self, timeout=2.5):
        t0 = time.monotonic()
        while self.ui.busy_op is not None and time.monotonic() - t0 < timeout:
            self.ui.advance()
            time.sleep(0.01)
        self.ui.advance()

    def test_74_busy_chat_is_queued_then_runs_after_previous_op(self):
        self.ui.busy_op = "思考与执行"   # 上一条语音还在思考/上一步还没结束
        self.ui.busy_label = "思考与执行"
        self.ui.busy_since = time.monotonic()
        self.ui.execute_intent({"kind": "chat", "text": "设置定时任务,每天早上7点闹钟"}, from_voice=True)
        self.assertEqual(self.calls, [], "忙的时候不能并发发请求")
        self.assertEqual(self.ui.queued_chat, "设置定时任务,每天早上7点闹钟", "忙的时候必须排队而不是丢弃")
        self.assertIn("忙", self.ui.reply)
        # 上一件事结束（busy 清空）后的下一帧 advance 自动接上排队的话
        self.ui.busy_op = None
        self.ui.busy_label = ""
        self.ui.advance()
        t0 = time.monotonic()
        while not self.calls and time.monotonic() - t0 < 2.0:
            self.ui.advance()
            time.sleep(0.01)
        self.assertTrue(self.calls, "上一件事结束后应自动发出排队的对话请求")
        self.assertEqual(self.calls[-1].get("op"), "chat")
        self.assertEqual(self.calls[-1].get("text"), "设置定时任务,每天早上7点闹钟")
        self.assertEqual(self.ui.queued_chat, "")
        self._wait_idle()
        self.assertEqual(self.ui.reply, "好嘞，已经处理～")
        self.assertNotEqual(self.ui.bubble, "思考中…", "回复到达后占位气泡必须被替换")
        self.assertTrue(self.ui.bubble.startswith("好嘞"))

    def test_78_stale_thinking_bubble_replaced_by_reply_event(self):
        self.ui.bubble = "思考中…"
        self.ui.bubble_until = time.monotonic() + 30.0
        self.ui._handle_reply_message("定好啦！每天 07:00 提醒你「闹钟响啦」", mode="reflex", message_id="m-ev-1")
        self.assertNotEqual(self.ui.bubble, "思考中…")
        self.assertTrue(self.ui.bubble.startswith("定好啦"))
        self.assertEqual(self.ui.title, "松果灵宠")

    def test_75_queued_chat_keeps_latest_only(self):
        self.ui.busy_op = "思考与执行"
        self.ui.busy_since = time.monotonic()
        self.ui.execute_intent({"kind": "chat", "text": "第一条"}, from_voice=True)
        self.ui.execute_intent({"kind": "chat", "text": "打开应用商店"}, from_voice=True)
        self.assertEqual(self.ui.queued_chat, "打开应用商店", "连说多句时只留最新一句，避免执行过时指令")
        self.ui.busy_op = None
        self.ui.advance()
        t0 = time.monotonic()
        while not self.calls and time.monotonic() - t0 < 2.0:
            self.ui.advance()
            time.sleep(0.01)
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(self.calls[0].get("text"), "打开应用商店")
        self._wait_idle()

    def test_76_empty_asr_text_prompts_instead_of_silent_drop(self):
        self.ui.execute_intent = mock.Mock()
        self.ui._inbox.put(("asr_done", "   "))
        self.ui.advance()
        self.ui.execute_intent.assert_not_called()
        self.assertEqual(self.ui.title, "没听清")
        self.assertIn("再说一次", self.ui.reply)

    def test_77_can_start_recording_while_busy(self):
        class FakeRecorder:
            def reset(self, flag):
                pass

            def record(self, ms):
                return b"\x00\x00" * 160 if ms > 0 else b""

            def finish(self):
                pass

        self.ui.recorder = FakeRecorder()
        self.ui.voice.state = "ready"
        self.ui.busy_op = "行动"   # 例如上一件事 / 语音朗读还在忙
        self.ui.busy_since = time.monotonic()
        self.ui.start_recording()
        self.assertTrue(self.ui.recording, "忙的时候也应能按住说话（松手后自动排队）")
        self.ui.recording = False
        self.ui._rec_stop.set()


class GrowthAndProactiveLifeUITests(unittest.TestCase):
    """3.4 主动性 + 成长沉淀：life 事件驱动表演、气泡排队、档案里的日记/成就/周报入口、AI 全链路自检。"""

    def setUp(self):
        self.ui = pet_main.PetApp()
        self.ui.pet = {
            "name": "果仔", "level": 3, "xp": 20, "xp_need": 80, "xp_ratio": 0.25,
            "satiety": 70, "mood": 80, "energy": 60, "affection": 50, "nuts": 12,
            "mood_face": "happy", "mood_label": "开心", "resting": False, "form": 1,
            "stage_name": "松果崽", "top_skill": "社交 Lv.2",
            "unread": 0, "friend_count": 1, "memory_count": 4, "badges": [],
            "diary_count": 3, "streak": 2, "achievement_got": 4, "achievement_total": 10,
            "skills": {}, "inbox": [],
        }
        self.ui.bridge = {"peers": [], "link_online": False, "mode": "direct"}
        self.ui.connected = True
        self.calls = []
        self.stub = {"ok": True, "reply": "好耶"}

        def fake_action(body, timeout=15.0):
            self.calls.append(dict(body))
            return dict(self.stub)

        self.ui.client.pet_action = fake_action
        self.ui.client.pet_get = lambda path, timeout=3.0: {"ok": True}
        self.ui.client.ensure_agent = lambda timeout=10.0: True

    def _flush(self, timeout=2.5):
        t0 = time.monotonic()
        while self.ui.busy_op is not None and time.monotonic() - t0 < timeout:
            self.ui.advance()
            time.sleep(0.01)
        self.ui.advance()

    def _tap(self, xy):
        x, y = xy
        self.ui.handle_touch(x, y, False, True, False)
        self.ui.handle_touch(x, y, False, False, True)

    def _render_texts(self):
        texts = []
        orig = pet_main.draw_text

        def spy(dst, x, y, text, color, font="pet16"):
            texts.append(str(text))
            return orig(dst, x, y, text, color, font)

        dst = preview_mock.MockImageModule.Image(640, 480, preview_mock.MockImageModule.Format.FMT_RGB888)
        with mock.patch.object(pet_main, "draw_text", side_effect=spy):
            self.ui.render(dst)
        return texts

    def test_80_life_event_sets_scene_action_and_speaks(self):
        self.ui._handle_event({"seq": 1, "type": "life", "act": "stroll", "face": "curious",
                               "text": "我在这儿溜达一下～", "reason": "idle"})
        self.assertEqual(self.ui.life["act"], "stroll")
        self.assertEqual(self.ui.life["face"], "calm", "curious 应映射到现有表情集")
        self.assertGreater(self.ui.life["until"], time.monotonic() - 0.001)
        self.assertIn("溜达", self.ui.bubble)
        self.assertTrue(any(p["kind"] == "spark" for p in self.ui.particles))
        # 舞台表情被 life.face 覆盖，且动画在持续时间内有效
        now = time.monotonic()
        self.assertEqual(self.ui._scene_face(now + 1.0), "calm")
        self.assertNotIn(self.ui._scene_face(self.ui.life["until"] + 5.0), ("calm",), "过期后回到情绪表情")
        self.assertEqual(self.ui._scene_face(now), self.ui._scene_face(now), "同一时刻表情稳定")

    def test_81_silent_life_does_not_speak(self):
        self.ui.bubble = ""
        self.ui.bubble_until = 0.0
        self.ui._handle_event({"seq": 1, "type": "life", "act": "hum", "face": "happy",
                               "text": "", "silent": True})
        self.assertEqual(self.ui.life["act"], "hum")
        self.assertEqual(self.ui.bubble, "", "静音时段只做动作不说话")

    def test_82_bubble_queue_keeps_order_and_caps_three(self):
        self.ui.bubble = ""
        self.ui.bubble_until = 0.0
        for i in range(5):
            self.ui.say(f"第{i}句", 0.01)
        self.assertEqual(self.ui.bubble, "第0句")
        self.assertEqual([t for t, _ in self.ui.bubble_q], ["第1句", "第2句", "第3句"], "最多排队 3 句")
        self.ui.bubble_until = time.monotonic() - 1
        self.ui._pump_bubble()
        self.assertEqual(self.ui.bubble, "第1句")
        self.assertEqual(len(self.ui.bubble_q), 2)

    def test_83_dossier_exposes_growth_entries_and_opens_sub_sheets(self):
        model = self.ui._sheet_model("dossier")
        for key in ("rename_rect", "diary_rect", "achv_rect", "report_rect"):
            self.assertIn(key, model)
        # 四个按钮互不重叠且都在面板内
        rects = [model[k] for k in ("rename_rect", "diary_rect", "achv_rect", "report_rect")]
        px, py, pw, ph = model["panel"]
        for r in rects:
            self.assertGreaterEqual(r[0], px)
            self.assertLessEqual(r[0] + r[2], px + pw)
            self.assertLessEqual(r[1] + r[3], py + ph)
        for i, r1 in enumerate(rects):
            for r2 in rects[i + 1:]:
                self.assertFalse(rects_overlap(r1, r2), "档案抽屉按钮重叠")
        self.ui.sheet = {"kind": "dossier"}
        self._tap(center(model["diary_rect"]))
        self.assertEqual(self.ui.sheet, {"kind": "diary"})
        self._flush()
        self.assertEqual(self.calls[-1]["op"], "diary_list")
        self.ui.sheet = {"kind": "dossier"}
        self._tap(center(model["achv_rect"]))
        self.assertEqual(self.ui.sheet, {"kind": "achv"})
        self._flush()
        self.assertEqual(self.calls[-1]["op"], "achievements")
        self.ui.sheet = {"kind": "dossier"}
        self._tap(center(model["report_rect"]))
        self.assertEqual(self.ui.sheet, {"kind": "report"})
        self._flush()
        self.assertEqual(self.calls[-1]["op"], "growth_report")

    def test_84_growth_actions_call_ops_and_fill_caches(self):
        self.ui.sheet = {"kind": "diary"}
        model = self.ui._sheet_model("diary")
        self.stub = {"ok": True, "entry": {"day": "2026-12-23", "text": "今天陪主人改代码啦"},
                     "diary": [{"day": "2026-12-23", "text": "今天陪主人改代码啦"}], "reply": "日记写好啦"}
        self._tap(center(model["write_rect"]))
        self.assertEqual(self.calls[-1]["op"], "diary_write")
        self._flush()
        self.assertTrue(self.ui.diary, "写完后本地日记缓存应更新")
        self.assertIn("改代码", self.ui.diary[0]["text"])

        self.ui.sheet = {"kind": "report"}
        self.stub = {"ok": True, "path": "/root/pet/exports/growth.json", "reply": "成长档案已导出到本机宠物目录。"}
        self._tap(center(self.ui._sheet_model("report")["export_rect"]))
        self.assertEqual(self.calls[-1]["op"], "export")
        self._flush()
        self.assertIsNone(self.ui.sheet, "导出会先收起抽屉")

    def test_85_ai_sheet_probe_button_runs_full_chain_check(self):
        self.ui.sheet = {"kind": "ai"}
        self.stub = {"ok": True, "configured": True, "checks": [
            {"id": "chat", "label": "对话", "state": "ok", "detail": "收到回复"},
            {"id": "tts", "label": "朗读", "state": "ok", "detail": "合成成功"},
            {"id": "vision", "label": "识图", "state": "manual", "detail": "配置就绪，按需确认"},
        ]}
        model = self.ui._sheet_model("ai")
        self._tap(center(model["probe_rect"]))
        self.assertEqual(self.calls[-1]["op"], "ai_probe")
        self._flush()
        self.assertIsNotNone(self.ui.probe)
        self.assertEqual(self.ui.probe["checks"][0]["state"], "ok")

    def test_86_diary_achv_report_render_real_values(self):
        self.ui.diary = [{"day": "2026-12-23", "text": "今天被摸头三次，很满足", "stats": {"xp": 12}}]
        self.ui.achv = {"achievements": [
            {"id": "care_50", "name": "被照顾 50 次", "desc": "累计被照顾次数", "got": True,
             "cur": 50, "target": 50, "reward": 20},
            {"id": "xp_1000", "name": "累计 1000 EXP", "desc": "长期陪伴", "got": False,
             "cur": 320, "target": 1000, "reward": 60},
        ], "got": 1, "total": 2}
        self.ui.report = {
            "ok": True, "days": 7, "xp": 210, "care": 18, "tasks": 4, "social": 3, "chats": 26,
            "diary_days": 5, "active_days": 5, "streak": 2, "level": 3, "stage_name": "松果崽",
            "total_xp": 640, "top_skill": "社交 Lv.2", "achievements": ["被照顾 50 次"],
            "series": [{"day": f"2026-12-{17 + i:02d}", "xp": 10 + i * 5} for i in range(7)],
        }
        self.ui.sheet = {"kind": "diary"}
        joined = "\n".join(self._render_texts())
        self.assertIn("今天被摸头三次", joined)
        self.assertIn("12-23", joined)
        self.ui.sheet = {"kind": "achv"}
        joined = "\n".join(self._render_texts())
        self.assertIn("被照顾 50 次", joined)
        self.assertIn("320/1000", joined)
        self.ui.sheet = {"kind": "report"}
        joined = "\n".join(self._render_texts())
        for want in ("210", "18", "连续 2 天", "被照顾 50 次"):
            self.assertIn(want, joined)
        self.ui.sheet = None

    def test_87_header_drops_exp_capsule_keeps_essentials(self):
        self.ui.sheet = None
        texts = self._render_texts()
        self.assertFalse([t for t in texts if t.startswith("EXP ") and t.endswith("%")],
                         "顶栏不再画经验百分比胶囊（收进档案）")
        for keep in ("果仔", "Lv.3", "松果崽"):
            self.assertIn(keep, texts)
        # 3.5 顶栏瘦身：设备桥/退出大按钮已移出顶栏；EXP 也不再占状态条（经验改为舞台底缘细线）
        for gone in ("设备桥", "退出", "EXP"):
            self.assertNotIn(gone, texts, f"顶栏/状态条不应再出现「{gone}」")
        # 状态条只剩 4 项四维
        for keep in ("饱食", "心情", "精力", "亲密"):
            self.assertIn(keep, texts)
        self.assertLess(len(texts), 40, "陪伴页文字元素应明显少于旧版（旧版因 6 Tab + 大按钮超过 45 项）")


class ScheduleUITests(unittest.TestCase):
    """定时任务页：上次执行要看得见；后台不在时要明确提示（别让人以为任务丢了）。"""

    def setUp(self):
        self.ui = pet_main.PetApp()
        self.ui.pet = {
            "name": "果仔", "level": 3, "xp": 20, "xp_need": 80, "xp_ratio": 0.25,
            "satiety": 70, "mood": 80, "energy": 60, "affection": 50, "nuts": 12,
            "mood_face": "happy", "mood_label": "开心", "resting": False, "form": 1,
            "stage_name": "松果崽", "top_skill": "社交 Lv.2", "skills": {}, "inbox": [],
            "schedules": [], "custom_tools": [],
        }
        self.ui.bridge = {"peers": [], "link_online": False, "mode": "direct"}
        self.ui.connected = True
        self.ui.client.pet_action = lambda body, timeout=15.0: {"ok": True}
        self.ui.client.pet_get = lambda path, timeout=3.0: {"ok": True}
        self.ui.client.ensure_agent = lambda timeout=10.0: True

    def _render_texts(self):
        texts = []
        orig = pet_main.draw_text

        def spy(dst, x, y, text, color, font="pet16"):
            texts.append(str(text))
            return orig(dst, x, y, text, color, font)

        dst = preview_mock.MockImageModule.Image(640, 480, preview_mock.MockImageModule.Format.FMT_RGB888)
        with mock.patch.object(pet_main, "draw_text", side_effect=spy):
            self.ui.render(dst)
        return texts

    def test_88_schedule_line_shows_last_result(self):
        now = time.time()
        ok_txt = pet_main.describe_schedule_local(
            {"kind": "daily", "time": "07:00", "next_ts": now + 3600, "enabled": True,
             "last_ts": now - 600, "last_ok": True}, now=now)
        self.assertIn("上次", ok_txt)
        self.assertIn("成功", ok_txt)
        bad_txt = pet_main.describe_schedule_local(
            {"kind": "interval", "every_min": 30, "next_ts": now + 600, "enabled": True,
             "last_ts": now - 60, "last_ok": False}, now=now)
        self.assertIn("失败", bad_txt)
        never_txt = pet_main.describe_schedule_local(
            {"kind": "daily", "time": "07:00", "next_ts": now + 3600, "enabled": True}, now=now)
        self.assertNotIn("上次", never_txt, "从没跑过的任务不该显示上次")

    def test_89_schedule_view_renders_last_status_and_offline_warning(self):
        now = time.time()
        self.ui.pet["schedules"] = [
            {"id": "sch_a", "title": "闹钟响啦", "kind": "daily", "time": "07:00", "enabled": True,
             "next_ts": now + 3600, "last_ts": now - 600, "last_ok": True, "run_count": 1, "last_result": ""},
            {"id": "sch_b", "title": "定时巡检", "kind": "interval", "every_min": 30, "enabled": True,
             "next_ts": now + 60, "last_ts": now - 60, "last_ok": False, "run_count": 2,
             "last_result": "云端暂不可用，只送到提醒：定时巡检"},
        ]
        self.ui.view = "sched"
        joined = "\n".join(self._render_texts())
        self.assertIn("闹钟响啦", joined)
        self.assertIn("上次", joined)
        # 任务记录第三行：上次结果摘要要直接显示在任务卡片上（正常巡检不进对话也能看到）
        self.assertIn("云端暂不可用", joined)
        self.assertIn("正常只记任务行", joined)
        self.assertNotIn("后台 Agent 未运行", joined, "在线时不该报警")

        self.ui.connected = False
        joined_off = "\n".join(self._render_texts())
        self.assertIn("后台 Agent 未运行", joined_off)
        self.ui.connected = True


class BusyClaimTests(unittest.TestCase):
    """摄像头独占标记：上次被杀留下的残留不能把宠物永久挡在门外。"""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="pineapet-busy-"))
        self.busy = self.tmp / "busy"
        self._orig = pet_main.BUSY_PATH
        pet_main.BUSY_PATH = self.busy

    def tearDown(self):
        pet_main.BUSY_PATH = self._orig
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_90_stale_busy_is_taken_over(self):
        self.busy.write_text("999999", encoding="utf-8")  # 早已不存在的进程
        ui = pet_main.PetApp()
        ui.claim_busy()
        self.assertTrue(ui.busy_claimed)
        self.assertEqual(self.busy.read_text(encoding="utf-8").strip(), str(os.getpid()))
        ui.release_busy()
        self.assertFalse(self.busy.exists())

    def test_91_live_busy_still_blocks(self):
        live = os.getppid() or 1  # 父进程一定还活着
        self.busy.write_text(str(live), encoding="utf-8")
        ui = pet_main.PetApp()
        with self.assertRaises(pet_main.AppError):
            ui.claim_busy()
        self.assertFalse(ui.busy_claimed)
        self.assertEqual(self.busy.read_text(encoding="utf-8").strip(), str(live), "别人的标记不能动")


if __name__ == "__main__":
    unittest.main(verbosity=2)


class SwipeNavigationTests(unittest.TestCase):
    """3.5 小屏滑动分页：左右滑动切页、边界不循环、防误触、箭头辅助、滑动条渲染。"""

    POINTS = {
        "home": (580, 240),   # 舞台右侧留白（避开宠物身体与右上胶囊）
        "chat": (320, 160),   # 对话气泡流
        "live": (320, 200),   # 取景框
        "tools": (320, 330),  # 翻页/提示行中间空白（大卡片区域不参与滑动起手）
        "sched": (320, 305),  # 任务卡与快捷添加之间的空白
        "bridge": (320, 340), # 刷新按钮与结果卡之间的缝隙
    }

    def setUp(self):
        self.ui = pet_main.PetApp()
        self.ui.pet = {
            "name": "果仔", "level": 3, "xp": 20, "xp_need": 80, "xp_ratio": 0.25,
            "satiety": 70, "mood": 80, "energy": 60, "affection": 50, "nuts": 12,
            "mood_face": "happy", "mood_label": "开心", "resting": False, "form": 1,
            "stage_name": "松果崽", "top_skill": "社交 Lv.2", "skills": {}, "inbox": [],
            "schedules": [], "custom_tools": [],
        }
        self.ui.bridge = {"peers": ["b"], "link_online": True, "mode": "direct"}
        self.ui.connected = True
        self.calls = []

        def fake_action(body, timeout=15.0):
            self.calls.append(dict(body))
            return {"ok": True, "reply": "好耶", "message_id": "m-swipe"}

        self.ui.client.pet_action = fake_action
        self.ui.client.pet_get = lambda path, timeout=3.0: {"ok": True}
        self.ui.client.ensure_agent = lambda timeout=10.0: True

    def _swipe(self, x0, y0, x1, y1, release_xy=None):
        """模拟真机：按下 → 按住期间多帧 track_touch → 松手。"""
        self.ui.handle_touch(x0, y0, True, True, False)
        self.ui.track_touch((x0 + x1) // 2, (y0 + y1) // 2, True)
        self.ui.track_touch(x1, y1, True)
        rx, ry = release_xy if release_xy is not None else (x1, y1)
        self.ui.handle_touch(rx, ry, False, False, True)

    def _swipe_next(self):
        x, y = self.POINTS[self.ui.view]
        self._swipe(x, y, x - 130, y)

    def _swipe_prev(self):
        x, y = self.POINTS[self.ui.view]
        self._swipe(x, y, x + 130, y)

    def _tap(self, xy):
        x, y = xy
        self.ui.handle_touch(x, y, False, True, False)
        self.ui.handle_touch(x, y, False, False, True)

    def test_92_swipe_order_boundaries_and_reverse(self):
        from unittest import mock

        self.assertEqual(self.ui.view, "home")
        with mock.patch.object(pet_main, "M_CAMERA", None):
            for expect in pet_main.PAGE_ORDER[1:]:
                self._swipe_next()
                self.assertEqual(self.ui.view, expect, f"左滑应依次进入 {expect}")
                self.ui.swipe_lock_until = 0.0
            # bridge 是最后一页，再左滑不循环
            self._swipe_next()
            self.assertEqual(self.ui.view, "bridge")
            self.ui.swipe_lock_until = 0.0
            # 右滑依次返回
            for expect in reversed(pet_main.PAGE_ORDER[:-1]):
                self._swipe_prev()
                self.assertEqual(self.ui.view, expect, f"右滑应回到 {expect}")
                self.ui.swipe_lock_until = 0.0
        # 首页继续右滑不越界
        self._swipe_prev()
        self.assertEqual(self.ui.view, "home")
        self.ui.swipe_lock_until = 0.0
        # 长距离一划也只走一页
        self._swipe(580, 240, 240, 240)
        self.assertEqual(self.ui.view, "chat")

    def test_93_swipe_thresholds_and_release_coordinate_fallback(self):
        # 位移不足 56px 不翻页
        self._swipe(580, 240, 540, 240)
        self.assertEqual(self.ui.view, "home")
        self.ui.swipe_lock_until = 0.0
        # 纵向位移占优（|dx| <= 1.5|dy|）不翻页
        self._swipe(580, 240, 460, 150)
        self.assertEqual(self.ui.view, "home")
        self.ui.swipe_lock_until = 0.0
        # 按住超过 1.2s 视为长按，不翻页
        self.ui.handle_touch(580, 240, True, True, False)
        self.ui._swipe_from = (580, 240, time.monotonic() - 2.0)
        self.ui.track_touch(440, 240, True)
        self.ui.handle_touch(440, 240, False, False, True)
        self.assertEqual(self.ui.view, "home")
        self.ui.swipe_lock_until = 0.0
        # 真机松手帧坐标可能归零/抖动：以按住期间 track_touch 记录的最后一帧为准
        self._swipe(580, 240, 420, 240, release_xy=(0, 0))
        self.assertEqual(self.ui.view, "chat")

    def test_94_swipe_does_not_steal_button_taps_and_locks_200ms(self):
        # 按下落在控件上（喂食圆键）：即便横向拖动也只触发控件（弹喂食抽屉），不切页
        fx, fy = center(pet_main.RECTS["feed"])
        self._swipe(fx, fy, fx - 130, fy)
        self.assertEqual(self.ui.view, "home")
        self.assertEqual(self.ui.sheet, {"kind": "feed"})
        self.ui.sheet = None
        # 按下落在宠物身体上 = 抚摸，不触发滑动
        self.calls.clear()
        self._swipe(320, 180, 190, 180)
        self.assertEqual(self.ui.view, "home")
        self.assertEqual([c["op"] for c in self.calls], ["pat"])
        # 切页后 200ms 内屏蔽点按，防止抬手误触新页按钮
        self.ui.chat_messages = [{"role": "user", "text": "保留", "ts": time.time()}]
        self._swipe(580, 240, 420, 240)
        self.assertEqual(self.ui.view, "chat")
        self._tap(center(pet_main.RECTS["chat_clear"]))
        self.assertEqual(len(self.ui.chat_messages), 1, "切页后 200ms 内点按应被屏蔽")
        self.ui.swipe_lock_until = 0.0
        self._tap(center(pet_main.RECTS["chat_clear"]))
        self.assertEqual(self.ui.chat_messages, [], "防误触窗口过后按钮恢复正常")

    def test_95_arrow_taps_and_swipe_bar_render(self):
        from unittest import mock

        # 首页点左箭头无效；点右箭头切下一页；点左箭头切回
        self._tap(center(pet_main.SWIPE_PREV_RECT))
        self.assertEqual(self.ui.view, "home")
        self._tap(center(pet_main.SWIPE_NEXT_RECT))
        self.assertEqual(self.ui.view, "chat")
        self.ui.swipe_lock_until = 0.0
        self._tap(center(pet_main.SWIPE_PREV_RECT))
        self.assertEqual(self.ui.view, "home")
        self.ui.swipe_lock_until = 0.0

        texts = []
        line_calls = []
        orig_draw_text = pet_main.draw_text
        orig_draw_line = preview_mock.MockImageObj.draw_line

        def spy_text(dst, x, y, text, color, font="pet16"):
            texts.append(str(text))
            return orig_draw_text(dst, x, y, text, color, font)

        def spy_line(dst, x1, y1, x2, y2, color, thickness=1):
            line_calls.append((x1, y1, x2, y2))
            return orig_draw_line(dst, x1, y1, x2, y2, color, thickness)

        dst = preview_mock.MockImageModule.Image(640, 480, preview_mock.MockImageModule.Format.FMT_RGB888)
        with mock.patch.object(pet_main, "draw_text", spy_text), mock.patch.object(preview_mock.MockImageObj, "draw_line", spy_line):
            self.ui.render(dst)
        self.assertIn("陪伴", texts, "滑动指示条应画当前页名")
        # 3.7.1：左右箭头改为矢量折线，垂直中心必须落在条带中线（此前用 pet20 字形，墨迹明显偏上 8px）
        sx, sy, sw, sh = pet_main.SWIPE_STRIP_RECT
        cy = sy + sh // 2
        arrows = []
        for x1, y1, x2, y2 in line_calls:
            if sy <= min(y1, y2) and max(y1, y2) <= sy + sh:
                mid_x = (x1 + x2) / 2.0
                if abs(mid_x - (sx + 40)) <= 8 or abs(mid_x - (sx + sw - 40)) <= 8:
                    arrows.append((x1, y1, x2, y2))
        self.assertEqual(len(arrows), 4, "左右各两条折线组成箭头")
        for side_x in (sx + 40, sx + sw - 40):
            ys = [y for x1, y1, x2, y2 in arrows if abs((x1 + x2) / 2.0 - side_x) <= 8 for y in (y1, y2)]
            self.assertTrue(ys)
            self.assertEqual(min(ys) + max(ys), 2 * cy, "左右箭头应垂直居中于滑动指示条")
        for gone in ("对话", "画面", "工具", "定时", "设备"):
            self.assertNotIn(gone, texts, "底部只显示当前页名，不再平铺 6 个 Tab")
        # 切到第 6 页「设备」后指示条当前页名同步更新
        self.ui.view = "bridge"
        texts.clear()
        with mock.patch.object(pet_main, "draw_text", spy_text):
            self.ui.render(dst)
        self.assertIn("设备", texts)
        self.assertNotIn("陪伴", texts)
class SceneThemeV36Tests(unittest.TestCase):
    """3.6 动态场景：时间/季节主题引擎、季节玩耍抽屉、雪人/打雪仗特效与 scene 事件。"""

    def setUp(self):
        self.ui = pet_main.PetApp()
        self.ui.pet = {
            "name": "果仔", "level": 3, "xp": 20, "xp_need": 80, "xp_ratio": 0.25,
            "satiety": 70, "mood": 80, "energy": 60, "affection": 50, "nuts": 12,
            "mood_face": "happy", "mood_label": "开心", "resting": False, "form": 2,
            "stage_name": "松果精灵", "top_skill": "社交 Lv.2", "next_stage": {"level": 5, "name": "松果精灵"},
            "unread": 0, "friend_count": 1, "memory_count": 4, "badges": ["初次贴贴"],
            "skills": {"shell": {"label": "命令", "lv": 3}, "social": {"label": "社交", "lv": 2}},
            "inbox": [],
            "scene": {"theme_override": "winter_day", "snowman": 0, "last_event": "", "updated_ts": 0},
        }
        self.ui.bridge = {"peers": ["b"], "link_online": True, "mode": "direct"}
        self.ui.target_peer = "b"
        self.ui.connected = True
        self.ui.reply = "最近的一句话"
        self.calls = []
        self.stub_response = {
            "ok": True, "reply": "好耶", "message_id": "m-scene",
            "care": {"ok": True, "action": "play", "mood": 92, "energy": 55, "affection": 53, "nuts": 13},
            "scene": {"theme_override": "winter_day", "snowman": 0, "auto_theme": "winter_day",
                      "theme": "winter_day", "label": "冬·白天", "snowman_visible": False},
        }

        def fake_action(body, timeout=15.0):
            self.calls.append(dict(body))
            return self.stub_response

        self.ui.client.pet_action = fake_action
        self.ui.client.pet_get = lambda path, timeout=3.0: {"ok": True}
        self.ui.client.ensure_agent = lambda timeout=10.0: True

    def _flush(self, timeout=2.5):
        t0 = time.monotonic()
        while self.ui.busy_op is not None and time.monotonic() - t0 < timeout:
            self.ui.advance()
            time.sleep(0.01)
        self.ui.advance()

    def _tap(self, xy):
        x, y = xy
        self.ui.handle_touch(x, y, False, True, False)
        self.ui.handle_touch(x, y, False, False, True)

    def _row_center(self, kind, rid):
        model = self.ui._sheet_model(kind)
        row = next(r for r in (model.get("rows") or []) if r["id"] == rid)
        return center(row["rect"])

    def _render(self):
        dst = preview_mock.MockImageModule.Image(640, 480, preview_mock.MockImageModule.Format.FMT_RGB888)
        self.ui.render(dst)
        return dst

    def test_101_scene_time_mapping_and_resolve(self):
        self.assertEqual(pet_main.scene_season_for_month(3), "spring")
        self.assertEqual(pet_main.scene_season_for_month(5), "spring")
        self.assertEqual(pet_main.scene_season_for_month(6), "summer")
        self.assertEqual(pet_main.scene_season_for_month(8), "summer")
        self.assertEqual(pet_main.scene_season_for_month(9), "autumn")
        self.assertEqual(pet_main.scene_season_for_month(11), "autumn")
        for m in (12, 1, 2):
            self.assertEqual(pet_main.scene_season_for_month(m), "winter")
        self.assertEqual(pet_main.scene_daypart_for_hour(4), "night")
        self.assertEqual(pet_main.scene_daypart_for_hour(5), "morning")
        self.assertEqual(pet_main.scene_daypart_for_hour(9), "morning")
        self.assertEqual(pet_main.scene_daypart_for_hour(10), "day")
        self.assertEqual(pet_main.scene_daypart_for_hour(15), "day")
        self.assertEqual(pet_main.scene_daypart_for_hour(16), "dusk")
        self.assertEqual(pet_main.scene_daypart_for_hour(18), "dusk")
        self.assertEqual(pet_main.scene_daypart_for_hour(19), "night")
        self.assertEqual(pet_main.scene_daypart_for_hour(0), "night")
        # 用户举例：冬天早上 9 点 → winter_morning（素材为近白冷晨光）
        ts_winter_9 = time.mktime((2026, 12, 24, 9, 0, 0, 0, 0, -1))
        self.assertEqual(pet_main.auto_scene_theme(ts_winter_9), "winter_morning")
        ts_summer_21 = time.mktime((2026, 7, 10, 21, 0, 0, 0, 0, -1))
        self.assertEqual(pet_main.auto_scene_theme(ts_summer_21), "summer_night")
        self.assertEqual(len(pet_main.SCENE_THEME_KEYS), 16)
        self.assertEqual(pet_main.SCENE_THEME_LABELS["winter_night"], "冬·夜晚")
        # 手动覆盖优先；非法/空回退自动
        self.assertEqual(pet_main.resolve_scene_theme("spring_dusk", ts_winter_9), "spring_dusk")
        self.assertEqual(pet_main.resolve_scene_theme("", ts_winter_9), "winter_morning")
        self.assertEqual(pet_main.resolve_scene_theme("bogus", ts_winter_9), "winter_morning")
        self.assertEqual(pet_main.resolve_scene_theme(None, ts_summer_21), "summer_night")

    def test_102_play_sheet_seasonal_labels_keep_row_ids(self):
        self.ui.pet["energy"] = 60
        cases = {
            "winter_day": ("堆雪人", "打雪仗 · 联机", "冬季限定"),
            "spring_day": ("追花瓣", "找对端小伙伴玩", "春季限定"),
            "summer_day": ("追蝴蝶", "找对端小伙伴玩", "夏季限定"),
            "summer_night": ("扑萤火虫", "找对端小伙伴玩", "夏夜限定"),
            "autumn_dusk": ("扫落叶", "找对端小伙伴玩", "秋季限定"),
        }
        for theme, (local_title, peer_title, tag) in cases.items():
            with self.subTest(theme=theme):
                self.ui.pet["scene"] = {"theme_override": theme, "snowman": 0}
                model = self.ui._sheet_model("play")
                rows = model["rows"]
                self.assertEqual([r["id"] for r in rows], ["play_pat", "play_local", "play_peer"])
                self.assertEqual(rows[1]["title"], local_title)
                self.assertEqual(rows[1]["tag"], tag)
                self.assertEqual(rows[2]["title"], peer_title)
                self.assertIn(pet_main.SCENE_THEME_LABELS[theme], model.get("subtitle", ""))
                # 文案与布局都能安全渲染
                dst = preview_mock.MockImageModule.Image(640, 480)
                self.ui.render(dst)

    def test_103_winter_play_local_builds_snowman_after_care_success(self):
        self.ui.pet["scene"] = {"theme_override": "winter_day", "snowman": 0}
        self._tap(center(pet_main.RECTS["play"]))
        self._tap(self._row_center("play", "play_local"))
        self._flush()
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(self.calls[0]["op"], "play")
        self.assertNotIn("scene_action", self.calls[0], "后台兼容：play 仍走原 op，不带额外字段")
        self.assertIsNotNone(self.ui.scene_fx)
        self.assertEqual(self.ui.scene_fx["kind"], "snowman_build")
        self.assertGreater(float(self.ui.pet["scene"].get("snowman") or 0), 0)
        self.assertTrue(self.ui._snowman_built("winter_day"))
        self.assertFalse(self.ui._snowman_built("spring_day"))
        # 堆建中不同阶段与完成后都能安全绘制
        now = time.monotonic()
        for age in (0.0, 0.9, 1.8, 2.6, 3.5):
            self.ui.scene_fx = {"kind": "snowman_build", "start": now - age, "dur": 3.2}
            self._render()
        # 切到春天：雪人隐藏但记录仍在；切回冬天又出现
        self.ui.pet["scene"]["theme_override"] = "spring_day"
        self.assertFalse(self.ui._snowman_built())
        self.ui.pet["scene"]["theme_override"] = "winter_night"
        self.assertTrue(self.ui._snowman_built())
        self._render()

    def test_104_play_local_failure_does_not_build_snowman(self):
        self.ui.pet["scene"] = {"theme_override": "winter_day", "snowman": 0}
        self.stub_response = {"ok": False, "reply": "没力气啦", "care": {"ok": False, "action": "play"}}
        self._tap(center(pet_main.RECTS["play"]))
        self._tap(self._row_center("play", "play_local"))
        self._flush()
        self.assertIsNone(self.ui.scene_fx)
        self.assertEqual(float(self.ui.pet["scene"].get("snowman") or 0), 0)

    def test_105_play_peer_sends_snowball_in_winter_only(self):
        self.ui.pet["scene"] = {"theme_override": "winter_day", "snowman": 0}
        self._tap(center(pet_main.RECTS["play"]))
        self._tap(self._row_center("play", "play_peer"))
        self._flush()
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(self.calls[0]["op"], "social")
        self.assertEqual(self.calls[0]["kind"], "play")
        self.assertEqual(self.calls[0]["peer"], "b")
        self.assertEqual(self.calls[0]["text"], "来打雪仗！")
        self.assertEqual(self.ui.scene_fx["kind"], "snowball_throw")
        now = time.monotonic()
        for age in (0.1, 0.5, 0.9):
            self.ui.scene_fx = {"kind": "snowball_throw", "start": now - age, "dur": 1.1}
            self._render()
        # 非冬季：不触发雪球特效，文本为空
        self.calls.clear()
        self.ui.scene_fx = None
        self.ui.pet["scene"] = {"theme_override": "spring_day", "snowman": 0}
        self._tap(center(pet_main.RECTS["play"]))
        self._tap(self._row_center("play", "play_peer"))
        self._flush()
        self.assertEqual(self.calls[0]["op"], "social")
        self.assertEqual(self.calls[0]["kind"], "play")
        self.assertEqual(self.calls[0]["text"], "")
        self.assertIsNone(self.ui.scene_fx)

    def test_106_scene_events_and_social_snowball(self):
        # 后台广播换主题
        self.ui._handle_event({"seq": 1, "type": "scene", "action": "theme", "theme": "spring_night",
                               "override": "spring_night", "text": "场景换成「春·夜晚」啦～"})
        self.assertEqual(self.ui.pet["scene"]["theme_override"], "spring_night")
        self.assertEqual(self.ui._scene_theme(), "spring_night")
        # 后台广播堆雪人（语音/工具触发）
        self.ui._handle_event({"seq": 2, "type": "scene", "action": "snowman", "ts": 1234.5,
                               "theme": "winter_day", "text": "雪人堆好啦！"})
        self.assertEqual(float(self.ui.pet["scene"]["snowman"]), 1234.5)
        self.assertEqual(self.ui.scene_fx["kind"], "snowman_build")
        # 后台广播回自动主题（override 为空串）：清除手动主题，不能误当成手动 winter_day
        self.ui._handle_event({"seq": 21, "type": "scene", "action": "theme", "theme": "winter_day",
                               "override": "", "text": "场景回到自动啦"})
        self.assertEqual(self.ui.pet["scene"]["theme_override"], "")
        self.ui.pet["scene"]["theme_override"] = "autumn_dusk"
        self.ui._handle_event({"seq": 22, "type": "scene", "action": "theme", "theme": "autumn_dusk",
                               "override": "autumn_dusk"})
        self.assertEqual(self.ui.pet["scene"]["theme_override"], "autumn_dusk")
        # 后台广播清雪人（语音/工具触发）：立即清除
        self.ui._handle_event({"seq": 20, "type": "scene", "action": "snowman_clear", "theme": "winter_day"})
        self.assertEqual(float(self.ui.pet["scene"]["snowman"]), 0.0)
        self.assertFalse(self.ui._snowman_built("winter_day"))
        # 收到打雪仗事件 / 对端 play 文本：被雪球击中
        self.ui._handle_event({"seq": 3, "type": "scene", "action": "snowball_recv"})
        self.assertEqual(self.ui.scene_fx["kind"], "snowball_hit")
        self.ui.scene_fx = None
        self.ui.pet["scene"] = {"theme_override": "winter_day", "snowman": 0}
        self.ui._handle_event({"seq": 4, "type": "social_recv", "kind": "play", "from_pet": "栗栗",
                               "reply": "来打雪仗！", "text": "来打雪仗！", "effect": {"anim": "play"}})
        self.assertEqual(self.ui.scene_fx["kind"], "snowball_hit")
        # 对端发来「堆雪人」→ 本机也出现雪人
        self.ui.pet["scene"] = {"theme_override": "winter_day", "snowman": 0}
        self.ui._handle_event({"seq": 5, "type": "social_recv", "kind": "play", "from_pet": "栗栗",
                               "reply": "我也堆了个雪人", "text": "我也堆了个雪人", "effect": {"anim": "play"}})
        self.assertGreater(float(self.ui.pet["scene"].get("snowman") or 0), 0)
        self.assertEqual(self.ui.scene_fx["kind"], "snowman_build")
        # 返回结果里的 scene 快照回填
        self.stub_response = {"ok": True, "reply": "好", "message_id": "m-scene2",
                              "scene": {"theme_override": "autumn_dusk", "snowman": 88.0, "theme": "autumn_dusk"}}
        self.ui._do_care("pat", "nut", "抚摸 · 贴贴")
        self._flush()
        self.assertEqual(self.ui.pet["scene"]["theme_override"], "autumn_dusk")
        self.assertEqual(float(self.ui.pet["scene"]["snowman"]), 88.0)
        # 换主题会让静态底板签名失效（触发重绘）
        sig1 = self.ui._base_signature(100.0)
        self.ui.pet["scene"]["theme_override"] = "summer_day"
        self.assertNotEqual(sig1, self.ui._base_signature(100.0))

    def test_107_all_themes_and_scene_fx_render_with_weather(self):
        now = time.monotonic()
        self.ui.pet["scene"] = {"theme_override": "winter_day", "snowman": 777.0}
        for theme in pet_main.SCENE_THEME_KEYS:
            with self.subTest(theme=theme):
                self.ui.pet["scene"] = {"theme_override": theme, "snowman": 777.0 if theme.startswith("winter_") else 0}
                self.ui.scene_fx = None
                # 环境粒子每个主题都应绘制（雪/花瓣/萤火虫·蝴蝶/落叶）
                dst = preview_mock.MockImageModule.Image(640, 480)
                calls = []
                orig = preview_mock.MockImageObj.draw_circle

                def spy(target, cx, cy, r, color, thickness=1):
                    calls.append((int(cx), int(cy)))
                    return orig(target, cx, cy, r, color, thickness)

                with mock.patch.object(preview_mock.MockImageObj, "draw_circle", spy):
                    pal = pet_main.pal()
                    self.ui._render_scene_weather(dst, pal, 1.25, theme)
                self.assertGreater(len(calls), 0, f"{theme} 应有环境粒子")
                sx, sy, sw, sh = pet_main.RECTS["stage"]
                for cx, cy in calls:
                    self.assertTrue(sx <= cx <= sx + sw and sy <= cy <= sy + sh - 20, f"{theme} 粒子跑到舞台外/被 Dock 挡住: {(cx, cy)}")
        # 所有互动特效在进度中段可绘制
        fx_list = [
            ("snowball_throw", 1.1, 0.5), ("snowball_hit", 0.9, 0.4), ("petals", 2.6, 0.5),
            ("fireflies", 2.8, 0.5), ("leaves", 2.4, 0.5), ("butterflies", 2.4, 0.5),
            ("snowman_build", 3.2, 1.2),
        ]
        self.ui.pet["scene"] = {"theme_override": "winter_day", "snowman": 777.0}
        for kind, dur, age in fx_list:
            with self.subTest(fx=kind):
                self.ui.scene_fx = {"kind": kind, "start": now - age, "dur": dur}
                self._render()
        # 特效表情：扔雪球开心、被击中疲惫
        self.ui.scene_fx = {"kind": "snowball_hit", "start": now, "dur": 0.9}
        self.assertEqual(self.ui._scene_face(now + 0.2), "tired")
        self.ui.scene_fx = {"kind": "snowball_throw", "start": now, "dur": 1.1}
        self.assertEqual(self.ui._scene_face(now + 0.2), "excited")


class AiSceneV37Tests(unittest.TestCase):
    """3.7 云端 AI 场景导演：抽屉入口/状态、场景意图、事件处理、全幅覆盖渲染、排队与过期回退。"""

    def setUp(self):
        self.ui = pet_main.PetApp()
        self.ui.pet = {
            "name": "果仔", "level": 3, "xp": 20, "xp_need": 80, "xp_ratio": 0.25,
            "satiety": 70, "mood": 80, "energy": 60, "affection": 50, "nuts": 12,
            "mood_face": "happy", "mood_label": "开心", "resting": False, "form": 2,
            "stage_name": "松果精灵", "top_skill": "社交 Lv.2", "next_stage": {"level": 5, "name": "松果精灵"},
            "unread": 0, "friend_count": 1, "memory_count": 4, "badges": ["初次贴贴"],
            "skills": {"shell": {"label": "命令", "lv": 3}, "social": {"label": "社交", "lv": 2}},
            "inbox": [],
            "scene": {"theme_override": "winter_day", "snowman": 0, "last_event": "", "updated_ts": 0},
        }
        self.ui.bridge = {"peers": ["b"], "link_online": True, "mode": "direct"}
        self.ui.target_peer = "b"
        self.ui.connected = True
        self.ui.ai_info = {"configured": True, "model": "MiniCPM5-1B", "image_model": "seedream-3.0"}
        self.calls = []
        self.stub_response = {
            "ok": True, "reply": "好呀，正在用云端 AI 画新场景…", "message_id": "m-ai-scene",
            "pending": [], "ai": {"pending": True},
            "scene": {"theme_override": "winter_day", "snowman": 0, "auto_theme": "winter_day",
                      "theme": "winter_day", "label": "冬·白天", "snowman_visible": False,
                      "ai": {"status": "generating", "active": False, "id": "s1", "idea": "雪夜", "remaining": 9, "daily_cap": 10}},
        }

        def fake_action(body, timeout=15.0):
            self.calls.append(dict(body))
            return self.stub_response

        self.ui.client.pet_action = fake_action
        self.ui.client.pet_get = lambda path, timeout=3.0: {"ok": True}
        self.ui.client.ensure_agent = lambda timeout=10.0: True

    def _flush(self, timeout=2.5):
        t0 = time.monotonic()
        while self.ui.busy_op is not None and time.monotonic() - t0 < timeout:
            self.ui.advance()
            time.sleep(0.01)
        self.ui.advance()

    def _tap(self, xy):
        x, y = xy
        self.ui.handle_touch(x, y, False, True, False)
        self.ui.handle_touch(x, y, False, False, True)

    def _model_center(self, model, rid):
        for bucket in ("rows", "tiles"):
            for item in (model.get(bucket) or []):
                if item.get("id") == rid:
                    return center(item["rect"])
        raise AssertionError(f"找不到控件 {rid}")

    def _render(self):
        dst = preview_mock.MockImageModule.Image(640, 480, preview_mock.MockImageModule.Format.FMT_RGB888)
        self.ui.render(dst)
        return dst

    def _make_png(self, directory):
        from PIL import Image
        path = os.path.join(directory, "ai_scene_test.png")
        Image.new("RGB", (64, 36), (120, 170, 220)).save(path)
        return path

    def test_108_more_entry_and_aiscene_sheet_states(self):
        # 「更多」抽屉新增 AI 场景磁贴，且仍保持 4 列 2 行不增高
        self.ui.sheet = {"kind": "more"}
        model = self.ui._sheet_model("more")
        ids = [t["id"] for t in model["tiles"]]
        self.assertIn("t_aiscene", ids)
        self.assertEqual(len(model["tiles"]), 8)
        # 点击磁贴进入 AI 场景导演抽屉
        self._tap(self._model_center(model, "t_aiscene"))
        self.assertEqual(self.ui.sheet.get("kind"), "aiscene")

        # 未配置 Key：引导去 AI 设置
        self.ui.ai_info = {"configured": False}
        model = self.ui._sheet_model("aiscene")
        self.assertEqual([r["id"] for r in model["rows"]], ["aiscene_ai_settings", "aiscene_close"])
        self.assertIn("AI 设置", model["subtitle"])
        self._tap(self._model_center(model, "aiscene_ai_settings"))
        self.assertEqual(self.ui.sheet.get("kind"), "ai")

        # 已配置对话模型但缺生图模型：同样引导去设置
        self.ui.ai_info = {"configured": True, "model": "m", "image_model": ""}
        self.ui.sheet = {"kind": "aiscene"}
        model = self.ui._sheet_model("aiscene")
        self.assertEqual([r["id"] for r in model["rows"]], ["aiscene_ai_settings", "aiscene_close"])
        self.assertIn("生图模型", model["subtitle"])

        # 已就绪且空闲：即兴 + 3 个预设 + 关闭
        self.ui.ai_info = {"configured": True, "model": "m", "image_model": "seedream-3.0"}
        self.ui.pet["scene"]["ai"] = {"status": "idle", "active": False, "remaining": 8, "daily_cap": 10}
        model = self.ui._sheet_model("aiscene")
        self.assertEqual([r["id"] for r in model["rows"]],
                         ["aiscene_random", "aiscene_preset_snow", "aiscene_preset_spring", "aiscene_preset_night", "aiscene_clear"])
        self.assertIn("8/10", model["subtitle"])
        self._render()

        # 绘制中：显示进行中卡片，不再重复触发
        self.ui.pet["scene"]["ai"] = {"status": "generating", "active": False, "idea": "雪夜小木屋", "remaining": 9, "daily_cap": 10}
        model = self.ui._sheet_model("aiscene")
        self.assertEqual(model["rows"][0]["id"], "aiscene_busy")
        self.assertIn("正在画", model["subtitle"])
        self._render()

        # 展示中：描述与按钮文案变化
        self.ui.pet["scene"]["ai"] = {"status": "ready", "active": True, "path": "/tmp/none.png", "title": "雪夜小木屋",
                                      "remaining_s": 3600, "remaining": 9, "daily_cap": 10}
        model = self.ui._sheet_model("aiscene")
        self.assertIn("展示中", model["subtitle"])
        self.assertIn("收起 AI 场景", [r["title"] for r in model["rows"]])
        self._render()

    def test_109_aiscene_rows_dispatch_scene_intent(self):
        self.ui.sheet = {"kind": "aiscene"}
        self.ui.pet["scene"]["ai"] = {"status": "idle", "active": False, "remaining": 8, "daily_cap": 10}
        # 即兴一张
        self._tap(self._model_center(self.ui._sheet_model("aiscene"), "aiscene_random"))
        self._flush()
        self.assertEqual(self.calls[-1]["op"], "scene")
        self.assertEqual(self.calls[-1]["action"], "ai_scene")
        self.assertEqual(self.calls[-1].get("idea", ""), "")
        self.assertEqual(self.calls[-1]["source"], "drawer")
        self.assertIsNone(self.ui.sheet)
        # 预设灵感：带画面描述
        self.ui.sheet = {"kind": "aiscene"}
        self._tap(self._model_center(self.ui._sheet_model("aiscene"), "aiscene_preset_snow"))
        self._flush()
        self.assertEqual(self.calls[-1]["action"], "ai_scene")
        self.assertIn("雪", self.calls[-1]["idea"])
        # 收起 AI 场景
        self.ui.pet["scene"]["ai"] = {"status": "ready", "active": True, "path": "/tmp/none.png", "remaining": 8, "daily_cap": 10}
        self.ui.sheet = {"kind": "aiscene"}
        self._tap(self._model_center(self.ui._sheet_model("aiscene"), "aiscene_clear"))
        self._flush()
        self.assertEqual(self.calls[-1]["action"], "clear_ai")
        # 未配置时点「先不用」仅关闭抽屉，不发请求
        self.ui.ai_info = {"configured": False}
        self.ui.sheet = {"kind": "aiscene"}
        before = len(self.calls)
        self._tap(self._model_center(self.ui._sheet_model("aiscene"), "aiscene_close"))
        self._flush()
        self.assertEqual(len(self.calls), before)

    def test_110_ai_scene_events_render_image_and_pill(self):
        texted = []
        orig_text = pet_main.draw_text

        def spy_text(dst, x, y, text, color, font="pet16"):
            texted.append(str(text))
            return orig_text(dst, x, y, text, color, font)

        tmp = tempfile.mkdtemp(prefix="ai_scene_ui_")
        try:
            path = self._make_png(tmp)
            # 1) 生成中事件：状态切 generating，气泡提示
            self.ui._handle_scene_event({"action": "ai_generating", "id": "s1", "idea": "雪夜小木屋", "source": "drawer",
                                         "text": "正在用云端 AI 画「雪夜小木屋」…"})
            self.assertEqual(self.ui.pet["scene"]["ai"]["status"], "generating")
            self.assertIn("正在画", self.ui.bubble)
            self.assertFalse(self.ui._ai_scene_active())
            texted.clear()
            with mock.patch.object(pet_main, "draw_text", side_effect=spy_text):
                self._render()
            self.assertIn("AI 绘制中…", "\n".join(texted))

            # 2) 完成事件：ready + active，写回 pid，清缓存
            now_ts = time.time()
            self.ui._handle_scene_event({
                "action": "ai_scene", "id": "s1", "path": path, "title": "雪夜小木屋", "caption": "炉火暖暖的，我在雪地里打滚",
                "director": "cloud", "source": "drawer", "ts": now_ts, "expires_ts": now_ts + 3600,
                "scene": {"theme_override": "winter_day", "snowman": 0, "ai": {"status": "ready", "active": True, "id": "s1",
                          "path": path, "title": "雪夜小木屋", "remaining_s": 3600, "remaining": 9, "daily_cap": 10}},
            })
            self.assertTrue(self.ui._ai_scene_active())
            self.assertEqual(self.ui.pet["scene"]["ai"]["title"], "雪夜小木屋")
            self.assertIn("炉火", self.ui.bubble)
            self.assertEqual(self.ui.title, "AI 场景 · 雪夜小木屋")
            img = self.ui._ai_scene_image()
            self.assertIsNotNone(img)
            self.assertEqual(self.ui._ai_scene_img_key, path)
            # 渲染时绘整幅 AI 图 + 「AI 场景」胶囊，且跳过本地天气/精灵动态层
            texted.clear()
            with mock.patch.object(pet_main, "draw_text", side_effect=spy_text), \
                 mock.patch.object(self.ui, "_render_scene_weather", wraps=self.ui._render_scene_weather) as m_weather, \
                 mock.patch.object(pet_main, "_asset_scene", wraps=pet_main._asset_scene) as m_sprite:
                self._render()
                self.assertGreaterEqual(m_weather.call_count, 0)
                self.assertEqual(m_weather.call_count, 0)
                self.assertEqual(m_sprite.call_count, 0)
            joined = "\n".join(texted)
            self.assertIn("AI 场景", joined)
            self.assertIn("炉火暖暖的", joined)

            # 3) 过期：自动回退本地场景（active=False，取图返回 None）
            self.ui.pet["scene"]["ai"]["expires_ts"] = time.time() - 5
            self.assertFalse(self.ui._ai_scene_active())
            self.assertIsNone(self.ui._ai_scene_image())
            with mock.patch.object(self.ui, "_render_scene_weather", wraps=self.ui._render_scene_weather) as m_weather:
                self._render()
                self.assertGreaterEqual(m_weather.call_count, 1)

            # 4) 失败事件：清路径回退本地并给出提示
            self.ui._handle_scene_event({"action": "ai_scene_error", "id": "s1", "text": "HTTP 404 image model not found"})
            ai = self.ui._scene_ai()
            self.assertEqual(ai["status"], "error")
            self.assertFalse(ai["active"])
            self.assertEqual(ai["path"], "")
            self.assertIn("没画成", self.ui.title)
            self.assertIn("本地季节", self.ui.reply)

            # 5) 本地主题切换时后端静默清理事件：静默回本地不覆盖对话
            self.ui.pet["scene"]["ai"] = {"status": "ready", "active": True, "path": path, "expires_ts": time.time() + 3600, "title": "x"}
            self.ui.title = "保持不动"
            self.ui._handle_scene_event({"action": "ai_scene_clear", "silent": True,
                                         "scene": {"theme_override": "spring_day", "ai": {"status": "idle", "active": False, "path": ""}}})
            self.assertEqual(self.ui._scene_ai()["status"], "idle")
            self.assertEqual(self.ui.title, "保持不动")
            self.assertEqual(self.ui.pet["scene"]["theme_override"], "spring_day")
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_111_ai_scene_image_load_failure_falls_back_locally(self):
        bad = os.path.join(tempfile.gettempdir(), "not_exist_ai_scene_9f8e7d.png")
        self.ui.pet["scene"]["ai"] = {"status": "ready", "active": True, "path": bad, "expires_ts": time.time() + 3600}
        self.assertIsNone(self.ui._ai_scene_image())
        # 失败后在冷却窗口内不反复尝试加载
        self.assertEqual(self.ui._ai_scene_img_tried_path, bad)
        # 本地新图路径写入后缓存重置
        self.ui._patch_scene_ai({"path": bad + "2"})
        self.assertEqual(self.ui._ai_scene_img_tried_path, "")
        # 渲染仍能回退本地季节场景不报错
        with mock.patch.object(self.ui, "_render_scene_weather", wraps=self.ui._render_scene_weather) as m_weather:
            self._render()
            self.assertGreaterEqual(m_weather.call_count, 1)

    def test_112_scene_tool_driven_home_and_voice_intent_execute_scene(self):
        # execute_intent(kind="scene") 走 scene 协议（AI 语音工具 / 经 LLM 工具调用回来也走这条）
        self.ui.execute_intent({"kind": "scene", "action": "ai_scene", "idea": "樱花树下野餐", "source": "voice"})
        self._flush()
        self.assertEqual(self.calls[-1]["op"], "scene")
        self.assertEqual(self.calls[-1]["action"], "ai_scene")
        self.assertEqual(self.calls[-1]["idea"], "樱花树下野餐")
        self.assertEqual(self.calls[-1]["source"], "voice")
        self.ui.execute_intent({"kind": "scene", "action": "clear_ai"})
        self._flush()
        self.assertEqual(self.calls[-1]["action"], "clear_ai")
