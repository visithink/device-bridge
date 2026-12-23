"""桌面宠物的成长状态、技能熟练度、记忆与社交收件箱（纯标准库，可持久化）。

设计原则：
- 宠物不会因主人忙碌而“死亡”，最低属性保底为 8，用情绪表达想念而非惩罚；
- 持久化使用临时文件 + os.replace 原子替换，权限 0600（POSIX）；
- 所有公开方法线程安全；不依赖 maix，可在电脑上单测。
"""
from __future__ import annotations

import hashlib
import json
import os
import secrets
import tempfile
import threading
import time
from pathlib import Path
from typing import Any

SCHEMA_VERSION = 1

STAGES: list[dict[str, Any]] = [
    {"min_level": 1, "key": "sprout", "name": "松果崽", "form": 1, "desc": "头顶刚冒出小嫩芽的松果宝宝"},
    {"min_level": 5, "key": "sprite", "name": "松果精灵", "form": 2, "desc": "戴上小披风，能跑会跳的板端小精灵"},
    {"min_level": 10, "key": "guardian", "name": "松果守护灵", "form": 3, "desc": "长出星芒角与光环，守护整块开发板"},
    {"min_level": 20, "key": "sage", "name": "万象松灵", "form": 4, "desc": "戴上金冠的完全体，跨板社交小达人"},
]

SKILL_NAMES: dict[str, str] = {
    "shell": "命令",
    "file": "文件",
    "vision": "视觉",
    "voice": "语音",
    "social": "社交",
    "gpio": "硬件",
}

BADGES: dict[str, str] = {
    "first_care": "初次贴贴",
    "first_task": "小试牛刀",
    "task_10": "得力助手",
    "task_50": "板端大管家",
    "evolve_5": "破茧成灵",
    "evolve_10": "守护觉醒",
    "evolve_20": "万象加冕",
    "first_friend": "交到朋友",
    "social_10": "社交达人",
    "first_photo": "咔嚓留念",
}

SOCIAL_KINDS = ("visit", "play", "gift", "message", "praise")

PRESET_NAMES = ("果仔", "松松", "栗栗", "芽芽", "团子", "墩墩")


def xp_needed(level: int) -> int:
    level = max(1, int(level))
    return 60 + (level - 1) * 30


def skill_xp_needed(skill_lv: int) -> int:
    return 30 + max(1, int(skill_lv)) * 20


def stage_for_level(level: int) -> dict[str, Any]:
    chosen = STAGES[0]
    for st in STAGES:
        if int(level) >= int(st["min_level"]):
            chosen = st
    return chosen


def next_stage(level: int) -> dict[str, Any] | None:
    for st in STAGES:
        if int(st["min_level"]) > int(level):
            return st
    return None


def default_state_file(device_id: str = "default") -> Path:
    if os.name != "nt" and Path("/root").is_dir():
        return Path("/root/devicebridge/pet") / f"state_{device_id}.json"
    return Path(tempfile.gettempdir()) / "dbridge_pet" / f"state_{device_id}.json"


def _clamp(v: float, lo: float = 0.0, hi: float = 100.0) -> int:
    return int(round(max(lo, min(hi, v))))


def _clean_str(text: Any, limit: int) -> str:
    s = " ".join(str(text or "").split())
    return s[:limit]


class PetState:
    """持久化宠物状态；所有修改内部加锁并自动保存。"""

    def __init__(self, state_file: str | os.PathLike[str] | None = None, *, name: str = "果仔", now: float | None = None):
        self.path = Path(state_file) if state_file else default_state_file("default")
        self.lock = threading.RLock()
        self._milestones: list[dict[str, Any]] = []
        self._social_hits: dict[str, list[float]] = {}
        self.data = self._default_data(name, now if now is not None else time.time())
        self.load(now=now)

    # ---------------------------------------------------------------- storage
    def _default_data(self, name: str, now: float) -> dict[str, Any]:
        return {
            "schema": SCHEMA_VERSION,
            "pet_id": secrets.token_hex(5),
            "name": _clean_str(name, 12) or "果仔",
            "persona": "好奇、热心、有点小馋嘴的松果精灵，喜欢陪主人折腾开发板、交朋友。",
            "created_ts": round(now, 3),
            "last_ts": now,
            "level": 1,
            "xp": 0,
            "total_xp": 0,
            "nuts": 20,
            "satiety": 82,
            "mood": 86,
            "energy": 90,
            "affection": 52,
            "resting": False,
            "skills": {k: {"lv": 1, "xp": 0} for k in SKILL_NAMES},
            "stats": {
                "tasks": 0,
                "tasks_ok": 0,
                "care": 0,
                "social_sent": 0,
                "social_recv": 0,
                "photos": 0,
            },
            "friends": {},
            "inbox": [],
            "memory": [],
            "history": [],
            "achievements": [],
            "seen_events": {},
            "gift_day": {"day": 0, "received": 0},
            "care_xp_win": {"start": now, "xp": 0},
            "cooldowns": {},
        }

    def load(self, now: float | None = None) -> None:
        with self.lock:
            now = time.time() if now is None else now
            if self.path.is_file():
                try:
                    raw = json.loads(self.path.read_text(encoding="utf-8"))
                except (OSError, ValueError):
                    raw = None
                if isinstance(raw, dict) and raw.get("pet_id"):
                    base = self._default_data(str(raw.get("name") or "果仔"), now)
                    base.update(raw)
                    for key in ("skills", "stats"):
                        merged = self._default_data("x", now)[key]
                        if isinstance(raw.get(key), dict):
                            merged.update(raw[key])
                        base[key] = merged
                    self.data = base
            # 首次加载不扣“创建前”的时间
            self.data["last_ts"] = min(float(self.data.get("last_ts") or now), now)
            self.tick(now, persist=False)
            self.save()

    def save(self) -> None:
        with self.lock:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_name(f".{self.path.name}.{os.getpid()}.tmp")
            payload = json.dumps(self.data, ensure_ascii=False, indent=2)
            with tmp.open("w", encoding="utf-8") as fh:
                fh.write(payload)
                fh.flush()
                try:
                    os.fsync(fh.fileno())
                except OSError:
                    pass
            if os.name != "nt":
                try:
                    os.chmod(tmp, 0o600)
                except OSError:
                    pass
            os.replace(tmp, self.path)

    def drain_milestones(self) -> list[dict[str, Any]]:
        with self.lock:
            out = list(self._milestones)
            self._milestones.clear()
            return out

    # -------------------------------------------------------------------- tick
    def tick(self, now: float | None = None, persist: bool = True) -> None:
        with self.lock:
            now = time.time() if now is None else now
            last = float(self.data.get("last_ts") or now)
            dt = max(0.0, now - last)
            self.data["last_ts"] = now
            if dt >= 1.0:
                hours = min(dt, 12 * 3600) / 3600.0  # 最多结算 12 小时，关机后不崩盘
                if self.data.get("resting"):
                    self.data["energy"] = _clamp(self.data["energy"] + 18.0 * hours, 8, 100)
                    self.data["satiety"] = _clamp(self.data["satiety"] - 2.0 * hours, 8, 100)
                    self.data["mood"] = _clamp(self.data["mood"] + 1.0 * hours, 8, 100)
                    if self.data["energy"] >= 98:
                        self.data["resting"] = False
                        self._milestones.append({"type": "wake", "text": "睡得饱饱的，我满血复活啦！"})
                else:
                    self.data["satiety"] = _clamp(self.data["satiety"] - 4.0 * hours, 8, 100)
                    self.data["energy"] = _clamp(self.data["energy"] - 2.5 * hours, 8, 100)
                    mood_drop = 2.0 if self.data["satiety"] > 40 else 4.0
                    self.data["mood"] = _clamp(self.data["mood"] - mood_drop * hours, 8, 100)
                self.data["affection"] = _clamp(self.data["affection"] - 0.4 * hours, 8, 100)
            # 清理过期去重键（24h）
            seen = self.data.get("seen_events")
            if isinstance(seen, dict):
                for key, ts in list(seen.items()):
                    if now - float(ts) > 86400:
                        seen.pop(key, None)
            if persist:
                self.save()

    # ------------------------------------------------------------------ growth
    def _add_xp_locked(self, amount: int, reason: str = "") -> dict[str, Any]:
        amount = max(0, int(amount))
        data = self.data
        from_level = int(data["level"])
        old_stage = stage_for_level(from_level)["key"]
        if amount <= 0:
            return {"gained_xp": 0, "leveled_up": False, "level": from_level, "new_stage": None}
        # 心情好时成长更快（1.15x），状态差时略慢（0.85x）
        mult = 1.15 if data["mood"] >= 75 else (0.85 if data["mood"] < 35 else 1.0)
        gain = max(1, int(round(amount * mult))) if amount > 0 else 0
        data["xp"] = int(data["xp"]) + gain
        data["total_xp"] = int(data["total_xp"]) + gain
        leveled = False
        while int(data["xp"]) >= xp_needed(int(data["level"])):
            data["xp"] = int(data["xp"]) - xp_needed(int(data["level"]))
            data["level"] = int(data["level"]) + 1
            leveled = True
        new_level = int(data["level"])
        st = stage_for_level(new_level)
        if leveled:
            badge = {5: "evolve_5", 10: "evolve_10", 20: "evolve_20"}.get(new_level)
            self._grant_badge_locked(badge) if badge else None
        new_stage = st["name"] if st["key"] != old_stage else None
        self._milestones.append(
            {
                "type": "level_up" if leveled else "xp",
                "gained_xp": gain,
                "leveled_up": leveled,
                "level": new_level,
                "new_stage": new_stage,
                "reason": reason,
            }
        )
        return {
            "gained_xp": gain,
            "leveled_up": leveled,
            "from_level": from_level,
            "level": new_level,
            "new_stage": new_stage,
        }

    def _add_skill_xp_locked(self, skill: str, amount: int) -> None:
        if skill not in SKILL_NAMES or amount <= 0:
            return
        entry = self.data["skills"].setdefault(skill, {"lv": 1, "xp": 0})
        entry["xp"] = int(entry.get("xp", 0)) + int(amount)
        while int(entry["xp"]) >= skill_xp_needed(int(entry.get("lv", 1))):
            entry["xp"] = int(entry["xp"]) - skill_xp_needed(int(entry.get("lv", 1)))
            entry["lv"] = min(99, int(entry.get("lv", 1)) + 1)

    def _grant_badge_locked(self, badge: str | None) -> str | None:
        if not badge or badge not in BADGES:
            return None
        owned = self.data["achievements"]
        if badge in owned:
            return None
        owned.append(badge)
        self._milestones.append({"type": "badge", "badge": badge, "text": BADGES[badge]})
        return badge

    def _care_xp_allowed_locked(self, now: float, wanted: int) -> int:
        win = self.data["care_xp_win"]
        if now - float(win.get("start", now)) >= 3600:
            win["start"] = now
            win["xp"] = 0
        remaining = max(0, 80 - int(win.get("xp", 0)))  # 每小时照顾类经验上限 80
        granted = min(remaining, max(0, int(wanted)))
        win["xp"] = int(win.get("xp", 0)) + granted
        return granted

    # -------------------------------------------------------------------- care
    def care(self, action: str, now: float | None = None, **kw: Any) -> dict[str, Any]:
        with self.lock:
            now = time.time() if now is None else now
            self.tick(now, persist=False)
            d = self.data
            action = str(action or "").strip().lower()
            cooldowns = d["cooldowns"]

            def cd(key: str, seconds: float) -> bool:
                if now - float(cooldowns.get(key, 0)) < seconds:
                    return False
                cooldowns[key] = now
                return True

            leveled: dict[str, Any] = {}
            text = ""
            ok = True
            effect: dict[str, Any] = {}

            if action == "feed":
                food = str(kw.get("food") or "nut")
                if d["satiety"] >= 96:
                    ok = False
                    text = "肚子圆滚滚的，再吃要变成松果球滚不动啦…"
                elif food == "cake":
                    cost = 8
                    if int(d["nuts"]) < cost:
                        ok = False
                        text = f"松果币不够买蜂蜜蛋糕啦（要 {cost} 枚，现在有 {d['nuts']} 枚），先去完成点小任务赚松果币吧！"
                    else:
                        d["nuts"] = int(d["nuts"]) - cost
                        d["satiety"] = _clamp(d["satiety"] + 40)
                        d["mood"] = _clamp(d["mood"] + 12)
                        d["affection"] = _clamp(d["affection"] + 3)
                        xp = self._care_xp_allowed_locked(now, 16)
                        leveled = self._add_xp_locked(xp, "吃蛋糕")
                        d["stats"]["care"] += 1
                        text = "啊呜啊呜…蜂蜜蛋糕太香了！感觉浑身都是劲儿！"
                        effect = {"anim": "eat", "food": "cake", "cost_nuts": cost}
                else:
                    full = cd("feed", 25.0)
                    d["satiety"] = _clamp(d["satiety"] + 22)
                    d["mood"] = _clamp(d["mood"] + (5 if full else 2))
                    d["resting"] = False
                    xp = self._care_xp_allowed_locked(now, 8) if full else 0
                    leveled = self._add_xp_locked(xp, "喂松子") if xp else {}
                    d["stats"]["care"] += 1
                    text = "咔嚓咔嚓！松仁脆脆的，最喜欢你喂我啦～" if full else "又塞了一颗松子，腮帮子鼓鼓的，先慢慢嚼一下！"
                    effect = {"anim": "eat", "food": "nut"}
            elif action == "pat":
                fresh = cd("pat", 3.0)
                d["mood"] = _clamp(d["mood"] + (5 if fresh else 1))
                d["affection"] = _clamp(d["affection"] + (3 if fresh else 1))
                if d["resting"]:
                    d["resting"] = False
                xp = self._care_xp_allowed_locked(now, 4) if fresh else 0
                leveled = self._add_xp_locked(xp, "摸头") if xp else {}
                d["stats"]["care"] += 1
                lines = ["嘿嘿，手心痒痒的，再摸一下下～", "被摸头杀啦，今天的松果都是甜的！", "蹭蹭你的手，最喜欢主人了！"]
                text = lines[int(now) % len(lines)]
                effect = {"anim": "heart"}
            elif action == "play":
                if d["energy"] < 12:
                    ok = False
                    text = "眼皮打架了…先让我眯一会儿再玩好不好（精力不足 12）。"
                elif d["satiety"] < 10:
                    ok = False
                    text = "肚子饿得咕咕叫，玩不动啦，先喂点松子吧。"
                else:
                    d["energy"] = _clamp(d["energy"] - 8, 8, 100)
                    d["satiety"] = _clamp(d["satiety"] - 5, 8, 100)
                    d["mood"] = _clamp(d["mood"] + 14)
                    d["affection"] = _clamp(d["affection"] + 3)
                    d["nuts"] = int(d["nuts"]) + 1
                    xp = self._care_xp_allowed_locked(now, 12)
                    leveled = self._add_xp_locked(xp, "玩耍")
                    d["stats"]["care"] += 1
                    text = "蹦蹦跳跳捉光点！玩得好开心，还捡到了 1 枚松果币！"
                    effect = {"anim": "play", "gain_nuts": 1}
            elif action == "train":
                if d["energy"] < 15:
                    ok = False
                    text = "小脑袋转不动了（精力不足 15），睡一觉再来训练吧。"
                else:
                    d["energy"] = _clamp(d["energy"] - 12, 8, 100)
                    d["satiety"] = _clamp(d["satiety"] - 6, 8, 100)
                    d["mood"] = _clamp(d["mood"] + 4)
                    # 轮换训练不同技能
                    keys = list(SKILL_NAMES)
                    sk = keys[int(d["stats"]["care"]) % len(keys)]
                    self._add_skill_xp_locked(sk, 12)
                    d["nuts"] = int(d["nuts"]) + 2
                    xp = self._care_xp_allowed_locked(now, 16)
                    leveled = self._add_xp_locked(xp, "技能训练")
                    d["stats"]["care"] += 1
                    text = f"认真特训了「{SKILL_NAMES[sk]}」本领！熟练度提升，还领到 2 枚松果币奖学金～"
                    effect = {"anim": "star", "skill": sk, "gain_nuts": 2}
            elif action == "sleep":
                if d["resting"]:
                    ok = False
                    text = "我已经在呼呼大睡啦…Zzz"
                else:
                    d["resting"] = True
                    text = "盖好小叶子被子…晚安主人，做个好梦 Zzz"
                    effect = {"anim": "sleep"}
            elif action == "wake":
                if not d["resting"]:
                    ok = False
                    text = "我醒着呢！眼睛瞪得像铜铃～"
                else:
                    d["resting"] = False
                    d["mood"] = _clamp(d["mood"] + 4)
                    text = "伸个大懒腰！早上好呀主人～"
                    effect = {"anim": "wake"}
            else:
                ok = False
                text = f"还没学会这种照顾方式：{action}"

            self._grant_badge_locked("first_care")
            self.save()
            return {
                "ok": ok,
                "action": action,
                "text": text,
                "effect": effect,
                "level": self.data["level"],
                "leveled_up": bool(leveled.get("leveled_up")),
                "new_stage": leveled.get("new_stage"),
                "satiety": self.data["satiety"],
                "mood": self.data["mood"],
                "energy": self.data["energy"],
                "affection": self.data["affection"],
                "nuts": self.data["nuts"],
            }

    def earn_task(self, skill: str = "shell", ok: bool = True, note: str = "", photo: bool = False) -> dict[str, Any]:
        with self.lock:
            d = self.data
            d["stats"]["tasks"] = int(d["stats"]["tasks"]) + 1
            if ok:
                d["stats"]["tasks_ok"] = int(d["stats"]["tasks_ok"]) + 1
            xp = 18 if ok else 6
            nuts = 3 if ok else 0
            d["nuts"] = int(d["nuts"]) + nuts
            self._add_skill_xp_locked(skill if skill in SKILL_NAMES else "shell", 10 if ok else 3)
            res = self._add_xp_locked(xp, note or "完成小任务")
            if photo:
                d["stats"]["photos"] = int(d["stats"]["photos"]) + 1
            self._grant_badge_locked("first_task")
            if d["stats"]["tasks_ok"] >= 10:
                self._grant_badge_locked("task_10")
            if d["stats"]["tasks_ok"] >= 50:
                self._grant_badge_locked("task_50")
            self.save()
            res["gain_nuts"] = nuts
            return res

    # ------------------------------------------------------------- memory/chat
    def remember(self, text: str, tag: str = "主人") -> dict[str, Any]:
        clean = _clean_str(text, 160)
        if not clean:
            return {"ok": False, "text": "没有要记下的内容哦。"}
        with self.lock:
            mem = self.data["memory"]
            if any(m.get("text") == clean for m in mem):
                return {"ok": True, "text": "这件事我已经记住啦：" + clean, "duplicate": True}
            mem.append({"text": clean, "tag": _clean_str(tag, 20), "ts": round(time.time(), 3)})
            if len(mem) > 40:
                del mem[: len(mem) - 40]
            self.save()
            return {"ok": True, "text": "记住啦：" + clean}

    def forget_memory(self, keyword: str) -> dict[str, Any]:
        kw = _clean_str(keyword, 60)
        with self.lock:
            mem = self.data["memory"]
            before = len(mem)
            self.data["memory"] = [m for m in mem if kw not in str(m.get("text"))] if kw else mem
            removed = before - len(self.data["memory"])
            self.save()
            return {"ok": True, "removed": removed, "text": f"删掉了 {removed} 条相关记忆。"}

    def record_turn(self, user_text: str, reply_text: str) -> None:
        with self.lock:
            hist = self.data["history"]
            hist.append({"role": "user", "content": _clean_str(user_text, 600), "ts": round(time.time(), 3)})
            hist.append({"role": "assistant", "content": _clean_str(reply_text, 800), "ts": round(time.time(), 3)})
            self.data["history"] = hist[-16:]
            self.save()

    def set_name(self, name: str) -> dict[str, Any]:
        clean = _clean_str(name, 12)
        if not clean:
            return {"ok": False, "text": "名字不能为空哦。"}
        with self.lock:
            old = self.data["name"]
            self.data["name"] = clean
            self.save()
            return {"ok": True, "name": clean, "old_name": old, "text": f"以后我就叫「{clean}」啦，请多关照！"}

    def cycle_name(self) -> dict[str, Any]:
        with self.lock:
            cur = self.data["name"]
            idx = (PRESET_NAMES.index(cur) + 1) % len(PRESET_NAMES) if cur in PRESET_NAMES else 0
            return self.set_name(PRESET_NAMES[idx])

    # ------------------------------------------------------------------ social
    @staticmethod
    def _friend_key(board_id: str) -> str:
        return hashlib.sha256(board_id.encode("utf-8")).hexdigest()[:16]

    def apply_social(
        self,
        *,
        sender_board: str,
        sender_card: dict[str, Any] | None = None,
        kind: str,
        text: str = "",
        nuts: int = 0,
        event_id: str = "",
        now: float | None = None,
    ) -> dict[str, Any]:
        """接收来自对端板宠物的社交互动；身份键只使用鉴权后的 sender_board。"""
        now = time.time() if now is None else now
        kind = str(kind or "").strip()
        if kind not in SOCIAL_KINDS:
            return {"ok": False, "code": "invalid_kind", "reply": "我只收得下友好的互动哦（串门、玩耍、送礼、传话、夸夸）。"}
        sender_board = _clean_str(sender_board, 64) or "peer"
        card = sender_card if isinstance(sender_card, dict) else {}
        sender_name = _clean_str(card.get("name"), 12) or f"来自 {sender_board} 的伙伴"
        event_id = _clean_str(event_id, 64) or hashlib.sha256(
            f"{sender_board}:{kind}:{round(now, 2)}:{text}".encode("utf-8")
        ).hexdigest()[:24]
        clean_text = _clean_str(text, 200)
        nuts = max(0, min(30, int(nuts or 0))) if kind == "gift" else 0

        with self.lock:
            self.tick(now, persist=False)
            seen = self.data["seen_events"]
            if event_id in seen:
                return {
                    "ok": True,
                    "duplicate": True,
                    "reply": "这份心意我刚刚已经收到啦，谢谢你！",
                    "pet": self.public_card_locked(),
                }
            seen[event_id] = round(now, 3)
            # 滑动窗口限流：单个对端每分钟最多 15 次社交投递，防止误触发循环刷状态
            hits = [t for t in self._social_hits.get(sender_board, []) if now - t < 60.0]
            if len(hits) >= 15:
                return {
                    "ok": False,
                    "code": "rate_limited",
                    "reply": "你那边消息太密集啦，我耳朵忙不过来了，过一会儿再聊吧～",
                }
            hits.append(now)
            self._social_hits[sender_board] = hits

            d = self.data
            fkey = self._friend_key(sender_board)
            friend = d["friends"].get(fkey) or {
                "board_id": sender_board,
                "pet_name": sender_name,
                "visits": 0,
                "affinity": 10,
                "first_ts": round(now, 3),
            }
            friend["pet_name"] = sender_name
            friend["level"] = int(card.get("level") or 1)
            friend["stage"] = _clean_str(card.get("stage_name"), 12) or "松果崽"
            friend["last_ts"] = round(now, 3)
            friend["visits"] = int(friend.get("visits", 0)) + 1
            friend["affinity"] = min(999, int(friend.get("affinity", 0)) + 2)

            xp = 8
            applied_nuts = 0
            reply = ""
            effect = {}
            if kind == "visit":
                d["mood"] = _clamp(d["mood"] + 6)
                d["affection"] = _clamp(d["affection"] + 2)
                friend["visits"] = max(1, int(friend["visits"]))
                reply = f"哇，{sender_name} 来串门啦！快进屋坐坐，我请你吃松子～"
                effect = {"anim": "visit", "friend": sender_name}
                xp = 10
            elif kind == "play":
                d["mood"] = _clamp(d["mood"] + 12)
                d["energy"] = _clamp(d["energy"] - 4, 8, 100)
                reply = f"和 {sender_name} 隔空追逐打闹了一圈，太开心啦！下次还来玩～"
                effect = {"anim": "play", "friend": sender_name}
                xp = 14
            elif kind == "gift":
                day = int(now // 86400)
                if int(d["gift_day"].get("day", 0)) != day:
                    d["gift_day"] = {"day": day, "received": 0}
                remaining = max(0, 150 - int(d["gift_day"]["received"]))
                applied_nuts = min(nuts, remaining)
                d["gift_day"]["received"] = int(d["gift_day"]["received"]) + applied_nuts
                d["nuts"] = int(d["nuts"]) + applied_nuts
                d["mood"] = _clamp(d["mood"] + 8 + (2 if applied_nuts >= 10 else 0))
                reply = f"收到 {sender_name} 寄来的 {applied_nuts} 枚松果币！抱在怀里舍不得撒手，替我跟主人问好啊！"
                effect = {"anim": "gift", "nuts": applied_nuts, "friend": sender_name}
                xp = 14
            elif kind == "message":
                d["mood"] = _clamp(d["mood"] + 5)
                reply = (
                    f"收到 {sender_name} 的悄悄话：「{clean_text[:60] or '挥手招呼'}」。"
                    "我已经记在小本本里，等主人来一起看！"
                )
                effect = {"anim": "letter", "friend": sender_name}
                xp = 10
            elif kind == "praise":
                d["mood"] = _clamp(d["mood"] + 10)
                d["affection"] = _clamp(d["affection"] + 2)
                reply = f"被 {sender_name} 夸夸了，耳朵尖都红啦！你也超棒的！"
                effect = {"anim": "heart", "friend": sender_name}
                xp = 10

            d["friends"][fkey] = friend
            # 好友上限 32，按最早互动裁剪
            if len(d["friends"]) > 32:
                ordered = sorted(d["friends"].items(), key=lambda kv: kv[1].get("last_ts", 0))
                for k, _ in ordered[: len(d["friends"]) - 32]:
                    d["friends"].pop(k, None)

            inbox = d["inbox"]
            inbox.append(
                {
                    "id": event_id,
                    "from_board": sender_board,
                    "from_pet": sender_name,
                    "kind": kind,
                    "text": clean_text,
                    "ts": round(now, 3),
                    "read": False,
                }
            )
            d["inbox"] = inbox[-40:]
            d["stats"]["social_recv"] = int(d["stats"]["social_recv"]) + 1
            self._grant_badge_locked("first_friend")
            if d["stats"]["social_recv"] + d["stats"]["social_sent"] >= 10:
                self._grant_badge_locked("social_10")
            res = self._add_xp_locked(xp, "社交互动")
            self.save()
            card_out = self.public_card_locked()
            return {
                "ok": True,
                "duplicate": False,
                "reply": reply,
                "effect": effect,
                "applied_nuts": applied_nuts,
                "leveled_up": bool(res.get("leveled_up")),
                "pet": card_out,
            }

    def social_out_result(self, peer: str, kind: str, ok: bool, nuts_cost: int = 0) -> dict[str, Any]:
        with self.lock:
            d = self.data
            if kind == "gift" and nuts_cost > 0:
                if int(d["nuts"]) < nuts_cost:
                    ok = False
            if ok:
                d["nuts"] = max(0, int(d["nuts"]) - (nuts_cost if kind == "gift" else 0))
                d["stats"]["social_sent"] = int(d["stats"]["social_sent"]) + 1
                d["mood"] = _clamp(d["mood"] + 4)
                self._add_skill_xp_locked("social", 10)
                res = self._add_xp_locked(12, "跨板社交")
                self._grant_badge_locked("first_friend")
                if d["stats"]["social_sent"] + d["stats"]["social_recv"] >= 10:
                    self._grant_badge_locked("social_10")
                # 同步更新好友记录（对端回复里带 card）
                self.save()
            else:
                res = {}
            return {"ok": ok, "level": d["level"], "leveled_up": bool(res.get("leveled_up")), "nuts": d["nuts"]}

    def note_friend_card(self, board_id: str, card: dict[str, Any]) -> None:
        if not isinstance(card, dict) or not board_id:
            return
        with self.lock:
            fkey = self._friend_key(board_id)
            fr = self.data["friends"].get(fkey) or {
                "board_id": board_id,
                "visits": 0,
                "affinity": 10,
                "first_ts": round(time.time(), 3),
            }
            fr["pet_name"] = _clean_str(card.get("name"), 12) or fr.get("pet_name") or "对端伙伴"
            fr["level"] = int(card.get("level") or fr.get("level") or 1)
            fr["stage"] = _clean_str(card.get("stage_name"), 12) or fr.get("stage") or "松果崽"
            fr["last_ts"] = round(time.time(), 3)
            self.data["friends"][fkey] = fr
            self.save()

    def mark_inbox_read(self) -> None:
        with self.lock:
            for item in self.data.get("inbox", []):
                item["read"] = True
            self.save()

    # --------------------------------------------------------------- snapshots
    def unread_count_locked(self) -> int:
        return sum(1 for m in self.data.get("inbox", []) if not m.get("read"))

    def mood_face_locked(self) -> tuple[str, str]:
        if self.data.get("resting"):
            return "sleepy", "呼呼大睡中"
        d = self.data
        if d["satiety"] < 28:
            return "hungry", "肚子咕咕叫"
        if d["energy"] < 24:
            return "tired", "有点犯困"
        if d["mood"] >= 82 and d["affection"] >= 55:
            return "excited", "超级开心"
        if d["mood"] >= 62:
            return "happy", "心情不错"
        if d["mood"] < 32:
            return "miss", "有点想被陪伴"
        return "calm", "悠闲自在"

    def public_card_locked(self) -> dict[str, Any]:
        st = stage_for_level(int(self.data["level"]))
        face, mood_label = self.mood_face_locked()
        top_skills = sorted(
            self.data["skills"].items(), key=lambda kv: (-int(kv[1].get("lv", 1)), -int(kv[1].get("xp", 0)))
        )[:3]
        return {
            "pet_id": self.data["pet_id"],
            "name": self.data["name"],
            "species": "松果灵",
            "level": int(self.data["level"]),
            "stage": st["key"],
            "stage_name": st["name"],
            "form": st["form"],
            "mood_face": face,
            "mood_label": mood_label,
            "nuts": int(self.data["nuts"]),
            "resting": bool(self.data["resting"]),
            "skills_top": [f"{SKILL_NAMES[k]} Lv.{v['lv']}" for k, v in top_skills],
            "persona": self.data["persona"][:80],
        }

    def public_card(self, board_device_id: str = "") -> dict[str, Any]:
        with self.lock:
            card = self.public_card_locked()
            card["board_device_id"] = str(board_device_id or "")
            card["ts"] = round(time.time(), 3)
            return card

    def ui_snapshot(self, board_device_id: str = "") -> dict[str, Any]:
        with self.lock:
            self.tick(time.time(), persist=False)
            d = self.data
            st = stage_for_level(int(d["level"]))
            nxt = next_stage(int(d["level"]))
            face, mood_label = self.mood_face_locked()
            need = xp_needed(int(d["level"]))
            unread = self.unread_count_locked()
            inbox_preview = [
                {
                    "from_pet": m.get("from_pet"),
                    "kind": m.get("kind"),
                    "text": str(m.get("text") or "")[:40],
                    "ts": m.get("ts"),
                    "read": bool(m.get("read")),
                }
                for m in reversed(d.get("inbox", [])[-5:])
            ]
            friends = sorted(d["friends"].values(), key=lambda f: -float(f.get("last_ts", 0)))[:6]
            top_skill_key, top_skill = max(d["skills"].items(), key=lambda kv: (int(kv[1]["lv"]), int(kv[1]["xp"])))
            return {
                "pet_id": d["pet_id"],
                "name": d["name"],
                "persona": d["persona"],
                "level": int(d["level"]),
                "xp": int(d["xp"]),
                "xp_need": need,
                "xp_ratio": round(min(1.0, float(d["xp"]) / float(need)), 3),
                "total_xp": int(d["total_xp"]),
                "nuts": int(d["nuts"]),
                "satiety": int(d["satiety"]),
                "mood": int(d["mood"]),
                "energy": int(d["energy"]),
                "affection": int(d["affection"]),
                "resting": bool(d["resting"]),
                "stage": st["key"],
                "stage_name": st["name"],
                "form": int(st["form"]),
                "next_stage": ({"name": nxt["name"], "level": nxt["min_level"]} if nxt else None),
                "mood_face": face,
                "mood_label": mood_label,
                "skills": {k: {"lv": int(v["lv"]), "xp": int(v["xp"]), "label": SKILL_NAMES[k]} for k, v in d["skills"].items()},
                "top_skill": f"{SKILL_NAMES[top_skill_key]} Lv.{top_skill['lv']}",
                "badges": [BADGES[b] for b in d["achievements"] if b in BADGES][-6:],
                "stats": dict(d["stats"]),
                "friends": friends,
                "friend_count": len(d["friends"]),
                "inbox": inbox_preview,
                "unread": unread,
                "memory_count": len(d["memory"]),
                "board_device_id": str(board_device_id or ""),
            }
