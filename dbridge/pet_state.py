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
import re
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

# 里程碑式成就（由数值推进自动解锁，与 BADGES 的事件徽章并存）
# 字段：id / 名称 / 描述 / 指标键 / 目标值 / 奖励松果币
ACHIEVEMENTS: list[dict[str, Any]] = [
    {"id": "care_50", "name": "贴心饲养员", "desc": "累计照顾 50 次", "metric": "care", "target": 50, "reward": 10},
    {"id": "care_200", "name": "灵魂伴侣", "desc": "累计照顾 200 次", "metric": "care", "target": 200, "reward": 30},
    {"id": "tasks_20", "name": "板边小帮手", "desc": "完成 20 次任务", "metric": "tasks", "target": 20, "reward": 10},
    {"id": "xp_1000", "name": "成长之星", "desc": "累计经验 1000", "metric": "total_xp", "target": 1000, "reward": 15},
    {"id": "level_10", "name": "守护觉醒", "desc": "等级达到 Lv.10", "metric": "level", "target": 10, "reward": 15},
    {"id": "friends_3", "name": "跨板交际花", "desc": "认识 3 位跨板好友", "metric": "friends", "target": 3, "reward": 20},
    {"id": "social_20", "name": "礼尚往来", "desc": "累计社交互动 20 次", "metric": "social", "target": 20, "reward": 15},
    {"id": "photos_10", "name": "专属摄影师", "desc": "累计拍下 10 张照片", "metric": "photos", "target": 10, "reward": 10},
    {"id": "diary_7", "name": "小小日记本", "desc": "写满 7 篇日记", "metric": "diary", "target": 7, "reward": 10},
    {"id": "streak_3", "name": "朝夕相伴", "desc": "连续 3 天有互动", "metric": "streak", "target": 3, "reward": 20},
]

DIARY_MAX = 60

SOCIAL_KINDS = ("visit", "play", "gift", "message", "praise")

# 3.6 动态场景：四季 × 四时段，按板载真实时间自动切换；theme_override 可手动锁定或清空回自动
SCENE_SEASONS = ("spring", "summer", "autumn", "winter")
SCENE_DAYPARTS = ("morning", "day", "dusk", "night")
SCENE_THEMES = tuple(f"{s}_{d}" for s in SCENE_SEASONS for d in SCENE_DAYPARTS)
SCENE_SEASON_LABELS = {"spring": "春", "summer": "夏", "autumn": "秋", "winter": "冬"}
SCENE_DAYPART_LABELS = {"morning": "晨光", "day": "白天", "dusk": "黄昏", "night": "夜晚"}
SCENE_THEME_LABELS = {f"{s}_{d}": f"{SCENE_SEASON_LABELS[s]}·{SCENE_DAYPART_LABELS[d]}"
                      for s in SCENE_SEASONS for d in SCENE_DAYPARTS}

# 3.7 云端 AI 场景（V3）：场景导演 + 文生图生成的整幅场景，带每日配额与 TTL
AI_SCENE_DAILY_CAP = 10
AI_SCENE_AUTO_CAP = 3
AI_SCENE_AUTO_GAP_S = 1800.0
AI_SCENE_TTL_S = 5400.0
AI_SCENE_KEEP_MAX = 6


def default_scene_ai(now: float | None = None) -> dict[str, Any]:
    now = time.time() if now is None else float(now)
    return {
        "id": "", "status": "idle", "path": "", "title": "", "caption": "",
        "idea": "", "prompt": "", "source": "", "ts": 0.0, "expires_ts": 0.0,
        "error": "", "day": time.strftime("%Y-%m-%d", time.localtime(now)),
        "used_today": 0, "auto_used_today": 0, "last_ts": 0.0, "last_auto_ts": 0.0,
        "total": 0, "last_title": "", "last_caption": "", "last_idea": "",
    }


def _clean_scene_ai(raw: Any, now: float) -> dict[str, Any]:
    out = default_scene_ai(now)
    if isinstance(raw, dict):
        out.update(raw)
    for k in ("id", "status", "path", "title", "caption", "idea", "prompt", "source", "error", "day",
              "last_title", "last_caption", "last_idea"):
        out[k] = str(out.get(k) or "")[:400 if k == "prompt" else 120]
    for k in ("ts", "expires_ts", "last_ts", "last_auto_ts"):
        try:
            out[k] = float(out.get(k) or 0.0)
        except (TypeError, ValueError):
            out[k] = 0.0
    for k in ("used_today", "auto_used_today", "total"):
        try:
            out[k] = max(0, int(out.get(k) or 0))
        except (TypeError, ValueError):
            out[k] = 0
    if out["status"] not in ("idle", "generating", "ready", "error"):
        out["status"] = "idle"
    if out["status"] == "generating":
        # 进程重启/断电后的遗留状态：不会再有结果回来，标为中断而不是一直转圈
        out["status"] = "error"
        out["error"] = out["error"] or "上次 AI 场景绘制中断了"
    return out


def scene_season_for_month(month: int) -> str:
    m = int(month or 1)
    if 3 <= m <= 5:
        return "spring"
    if 6 <= m <= 8:
        return "summer"
    if 9 <= m <= 11:
        return "autumn"
    return "winter"


def scene_daypart_for_hour(hour: int) -> str:
    h = int(hour or 0) % 24
    if 5 <= h < 10:
        return "morning"
    if 10 <= h < 16:
        return "day"
    if 16 <= h < 19:
        return "dusk"
    return "night"


def auto_scene_theme(ts: float | None = None) -> str:
    lt = time.localtime(time.time() if ts is None else float(ts))
    return f"{scene_season_for_month(lt.tm_mon)}_{scene_daypart_for_hour(lt.tm_hour)}"


SCENE_SEASON_ALIASES = {
    "春": "spring", "春天": "spring", "春季": "spring", "spring": "spring",
    "夏": "summer", "夏天": "summer", "夏季": "summer", "summer": "summer",
    "秋": "autumn", "秋天": "autumn", "秋季": "autumn", "fall": "autumn", "autumn": "autumn",
    "冬": "winter", "冬天": "winter", "冬季": "winter", "winter": "winter",
}
SCENE_DAYPART_ALIASES = {
    "晨": "morning", "早晨": "morning", "早上": "morning", "清晨": "morning", "morning": "morning",
    "昼": "day", "白天": "day", "上午": "day", "中午": "day", "下午": "day", "day": "day",
    "暮": "dusk", "黄昏": "dusk", "傍晚": "dusk", "dusk": "dusk",
    "夜": "night", "夜晚": "night", "晚上": "night", "夜里": "night", "night": "night",
}


def normalize_scene_season(value: Any) -> str | None:
    return SCENE_SEASON_ALIASES.get(str(value or "").strip().lower())


def normalize_scene_daypart(value: Any) -> str | None:
    return SCENE_DAYPART_ALIASES.get(str(value or "").strip().lower())


def normalize_scene_theme(value: Any) -> str | None:
    """校验主题/季节/时段别名，返回标准主题 key；"auto"/空返回 "auto"；非法返回 None。

    支持：完整主题 spring_day；只给季节 winter（时段取当前真实时段）；只给时段 晚上（季节取当前真实季节）；
    或季节+时段组合（冬季/晚上）。"
    """
    raw = str(value or "").strip().lower().replace(" ", "").replace("·", "_").replace("-", "_")
    for sep in ("/", "\\", "、", ",", "，", "+", "&", "的"):
        raw = raw.replace(sep, "_")
    if raw in ("", "auto", "自动"):
        return "auto"
    if raw in SCENE_THEMES:
        return raw
    parts = [p for p in raw.split("_") if p]
    season = None
    daypart = None
    for part in parts:
        if season is None and normalize_scene_season(part):
            season = normalize_scene_season(part)
        elif daypart is None and normalize_scene_daypart(part):
            daypart = normalize_scene_daypart(part)
    if not (season and daypart):
        # 无分隔符的口语组合：例如「冬天晚上」「夏夜」
        for alias in sorted(SCENE_SEASON_ALIASES, key=len, reverse=True):
            if season is None and alias in raw:
                season = SCENE_SEASON_ALIASES[alias]
                break
        for alias in sorted(SCENE_DAYPART_ALIASES, key=len, reverse=True):
            if daypart is None and alias in raw:
                daypart = SCENE_DAYPART_ALIASES[alias]
                break
    now_season, now_day = auto_scene_theme().split("_", 1)
    if season and daypart:
        return f"{season}_{daypart}"
    if season:
        return f"{season}_{now_day}"
    if daypart:
        return f"{now_season}_{daypart}"
    return None

SCHEDULE_KINDS = ("once", "daily", "interval")
# 定时任务允许自动调用的只读/低风险工具（高危操作仍需屏幕确认，不能挂到定时器上）
TASK_TOOLS = ("board_sys", "board_camera", "board_led", "bridge_peers")
MAX_SCHEDULES = 20
MAX_CUSTOM_TOOLS = 16
# 前端工具页展示用：内建能力（真正可调用的 root 工具名见 pet_agent / pet_llm）
BUILTIN_TOOLS: list[dict[str, str]] = [
    {"name": "board_shell", "label": "终端命令", "desc": "执行任意 shell 命令（危险命令需屏幕确认）"},
    {"name": "board_fs", "label": "文件读写", "desc": "列目录 / 读文件 / 写文件"},
    {"name": "board_process", "label": "进程管理", "desc": "查看进程、结束进程"},
    {"name": "board_sys", "label": "系统信息", "desc": "CPU/内存/温度/IP/重启/回首页"},
    {"name": "board_camera", "label": "本机拍照", "desc": "调用摄像头拍一张本地照片"},
    {"name": "board_vision", "label": "云端识图", "desc": "屏幕确认后上传一张照片让视觉模型描述"},
    {"name": "board_tts", "label": "语音朗读", "desc": "把回复念出来"},
    {"name": "board_led", "label": "补光灯", "desc": "打开/关闭/闪烁补光灯"},
    {"name": "board_gpio", "label": "GPIO/PWM", "desc": "读写引脚、输出 PWM"},
    {"name": "board_apps", "label": "切换应用", "desc": "列出应用、切换到其他前台应用"},
    {"name": "bridge_peers", "label": "设备桥状态", "desc": "查看链路与对端在线情况"},
    {"name": "bridge_call", "label": "调用对端工具", "desc": "经设备桥调用对端 ping/信息/灯/拍照/聊天"},
    {"name": "pet_social", "label": "跨板社交", "desc": "串门、送礼、传话、夸夸、一起玩"},
    {"name": "pet_delegate_peer", "label": "委派对端", "desc": "让对端宠物帮忙完成小任务"},
    {"name": "pet_care", "label": "照顾宠物", "desc": "喂食、抚摸、玩耍、训练、睡觉"},
    {"name": "pet_memory", "label": "记忆", "desc": "记住 / 回忆主人的偏好"},
    {"name": "pet_schedule", "label": "定时提醒", "desc": "每天/每隔几分钟/几分钟后提醒"},
    {"name": "pet_tool", "label": "自定义工具", "desc": "添加、查看、删除、运行自定义工具"},
]

PRESET_NAMES = ("果仔", "松松", "栗栗", "芽芽", "团子", "墩墩")


def parse_hhmm(text: Any) -> tuple[int, int] | None:
    """把 '8'、'08:00'、'8：30'、'8点'、'8点半' 解析为 (时, 分)。"""
    s = str(text or "").strip().replace("：", ":").replace("点", ":")
    if not s:
        return None
    half = False
    if s.endswith("半"):
        half = True
        s = s[:-1].rstrip(":")
    m = re.fullmatch(r"(\d{1,2})(?::(\d{1,2}))?", s)
    if not m:
        return None
    hh = int(m.group(1))
    mm = int(m.group(2) or 0)
    if half and m.group(2) is None:
        mm = 30
    if 0 <= hh <= 23 and 0 <= mm <= 59:
        return hh, mm
    return None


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
            "schedules": [],
            "custom_tools": [],
            "achievements": [],
            "achievements_ts": {},
            "diary": [],
            "day": {"key": "", "counts": {}, "level0": 1},
            "streak": {"days": 0, "last": ""},
            "life": {"last_ts": 0.0, "last_kind": "", "last_interact_ts": now, "counts": {}},
            "seen_events": {},
            "gift_day": {"day": 0, "received": 0},
            "care_xp_win": {"start": now, "xp": 0},
            "cooldowns": {},
            "scene": {"theme_override": "", "snowman": 0.0, "last_event": "", "updated_ts": now,
                      "ai": default_scene_ai(now)},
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
                    # 旧存档没有 scene 字段：与默认结构合并，自动补齐 theme_override/snowman 等键
                    scene_default = self._default_data("x", now)["scene"]
                    if isinstance(raw.get("scene"), dict):
                        scene_default.update(raw["scene"])
                    scene_default["theme_override"] = str(scene_default.get("theme_override") or "").strip().lower()
                    if scene_default["theme_override"] not in SCENE_THEMES:
                        scene_default["theme_override"] = ""
                    try:
                        scene_default["snowman"] = float(scene_default.get("snowman") or 0.0)
                    except (TypeError, ValueError):
                        scene_default["snowman"] = 0.0
                    scene_default["ai"] = _clean_scene_ai(scene_default.get("ai"), now)
                    base["scene"] = scene_default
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

    # ------------------------------------------------- 日记 / 成就 / 周报
    @staticmethod
    def day_key(now: float | None = None) -> str:
        return time.strftime("%Y-%m-%d", time.localtime(time.time() if now is None else now))

    def _bump_locked(self, kind: str, n: int = 1) -> None:
        """累计当天行为计数（日记与周报的数据来源）。"""
        day = self.data.get("day")
        if not isinstance(day, dict):
            day = {"key": self.day_key(), "counts": {}, "level0": int(self.data.get("level") or 1)}
            self.data["day"] = day
        if day.get("key") != self.day_key():
            # 跨天时先结算旧的一天
            self._roll_day_locked(time.time())
            day = self.data["day"]
        counts = day.setdefault("counts", {})
        counts[kind] = int(counts.get(kind) or 0) + int(n)

    def touch_locked(self, now: float | None = None) -> None:
        """记录一次主人互动（主动行为据此判断“多久没人理我”）。"""
        life = self.data.get("life")
        if not isinstance(life, dict):
            life = {"last_ts": 0.0, "last_kind": "", "last_interact_ts": 0.0, "counts": {}}
            self.data["life"] = life
        life["last_interact_ts"] = round(time.time() if now is None else float(now), 3)

    def _diary_text_locked(self, day: dict[str, Any], now: float | None = None) -> str:
        counts = day.get("counts") if isinstance(day.get("counts"), dict) else {}
        parts: list[str] = []
        care = int(counts.get("care") or 0)
        feed = int(counts.get("feed") or 0)
        play = int(counts.get("play") or 0)
        train = int(counts.get("train") or 0)
        tasks = int(counts.get("tasks") or 0)
        social = int(counts.get("social") or 0)
        chats = int(counts.get("chats") or 0)
        xp = int(counts.get("xp") or 0)
        level0 = int(day.get("level0") or self.data.get("level") or 1)
        level_now = int(self.data.get("level") or level0)
        if care:
            detail = []
            if feed:
                detail.append(f"喂了我 {feed} 次")
            if play:
                detail.append(f"陪我玩了 {play} 回")
            if train:
                detail.append(f"带我训练了 {train} 次")
            tail = ("，" + "、".join(detail)) if detail else ""
            parts.append(f"今天主人照顾了我 {care} 次{tail}")
        if tasks:
            parts.append(f"我帮主人干了 {tasks} 件小活")
        if social:
            parts.append(f"和隔壁板子的小伙伴互动了 {social} 次")
        if chats:
            parts.append(f"我们聊了 {chats} 句天")
        if level_now > level0:
            parts.append(f"我长到了 Lv.{level_now}")
        if xp:
            parts.append(f"攒下 {xp} 点经验")
        if not parts:
            return "今天板子里挺安静的，我把松果整理了一遍，等主人回来再一起玩。"
        head = "今天我" if len(parts) == 1 else "今天发生了不少事：我"
        body = "，".join(parts)
        return f"{head}{body}。明天也要一起玩呀～"

    def _roll_day_locked(self, now: float | None = None) -> dict[str, Any] | None:
        """跨天结算：把当天计数写成一篇日记、维护连续互动天数，然后重置当天计数。"""
        now = time.time() if now is None else now
        today = self.day_key(now)
        day = self.data.get("day")
        if not isinstance(day, dict):
            self.data["day"] = {"key": today, "counts": {}, "level0": int(self.data.get("level") or 1)}
            return None
        if day.get("key") == today:
            return None
        prev_key = str(day.get("key") or "")
        counts = day.get("counts") if isinstance(day.get("counts"), dict) else {}
        entry = None
        if prev_key and sum(int(v or 0) for v in counts.values()) > 0:
            entry = {
                "day": prev_key,
                "ts": round(now, 3),
                "text": self._diary_text_locked(day, now),
                "stats": {k: int(v or 0) for k, v in counts.items()},
                "level": int(self.data.get("level") or 1),
            }
            diary = self.data.setdefault("diary", [])
            diary.append(entry)
            if len(diary) > DIARY_MAX:
                del diary[:-DIARY_MAX]
        # 连续互动天数
        streak = self.data.get("streak")
        if not isinstance(streak, dict):
            streak = {"days": 0, "last": ""}
            self.data["streak"] = streak
        if prev_key and sum(int(v or 0) for v in counts.values()) > 0:
            if str(streak.get("last") or "") == prev_key:
                pass
            else:
                streak["days"] = int(streak.get("days") or 0) + 1
                streak["last"] = prev_key
        elif prev_key and str(streak.get("last") or "") not in ("", prev_key):
            streak["days"] = 0
        self.data["day"] = {"key": today, "counts": {}, "level0": int(self.data.get("level") or 1)}
        return entry

    def close_day(self, now: float | None = None, force: bool = False) -> dict[str, Any] | None:
        """手动结算当天（force 时即使未跨天也写一篇）。"""
        with self.lock:
            now = time.time() if now is None else now
            if force:
                day = self.data.get("day") if isinstance(self.data.get("day"), dict) else {}
                counts = day.get("counts") if isinstance(day.get("counts"), dict) else {}
                # 手动写日记：即使今天没攒下计数也要能写（安静的一天同样值得记，文本走「安静」模板并由 Agent 重写）
                entry = {
                    "day": str(day.get("key") or self.day_key(now)),
                    "ts": round(now, 3),
                    "text": self._diary_text_locked(day, now),
                    "stats": {k: int(v or 0) for k, v in counts.items()},
                    "level": int(self.data.get("level") or 1),
                }
                diary = self.data.setdefault("diary", [])
                if diary and str(diary[-1].get("day")) == str(entry["day"]):
                    diary[-1] = entry
                else:
                    diary.append(entry)
                if len(diary) > DIARY_MAX:
                    del diary[:-DIARY_MAX]
                day["counts"] = {}
                self.save()
                return entry
            entry = self._roll_day_locked(now)
            if entry:
                self.save()
            return entry

    def set_last_diary_text(self, text: str) -> bool:
        """用宠物自己（LLM）写的第一人称日记替换模板文本。"""
        clean = " ".join(str(text or "").split())
        if not clean:
            return False
        with self.lock:
            diary = self.data.get("diary") or []
            if not diary:
                return False
            diary[-1]["text"] = clean[:400]
            diary[-1]["author"] = "self"
            self.save()
            return True

    def _metrics_locked(self) -> dict[str, int]:
        d = self.data
        stats = d.get("stats") or {}
        streak = d.get("streak") if isinstance(d.get("streak"), dict) else {}
        return {
            "care": int(stats.get("care") or 0),
            "tasks": int(stats.get("tasks_ok") or 0),
            "total_xp": int(d.get("total_xp") or 0),
            "level": int(d.get("level") or 1),
            "friends": len(d.get("friends") or {}),
            "social": int(stats.get("social_sent") or 0) + int(stats.get("social_recv") or 0),
            "photos": int(stats.get("photos") or 0),
            "diary": len(d.get("diary") or []),
            "streak": int(streak.get("days") or 0),
        }

    def check_achievements_locked(self) -> list[dict[str, Any]]:
        """按数值解锁成就；返回本次新解锁的列表（用于发徽章事件）。"""
        metrics = self._metrics_locked()
        owned = self.data.setdefault("achievements", [])
        ts_map = self.data.setdefault("achievements_ts", {})
        new: list[dict[str, Any]] = []
        for item in ACHIEVEMENTS:
            aid = item["id"]
            if aid in owned:
                continue
            if metrics.get(item["metric"], 0) >= int(item["target"]):
                owned.append(aid)
                ts_map[aid] = round(time.time(), 3)
                nuts = int(item.get("reward") or 0)
                self.data["nuts"] = int(self.data.get("nuts") or 0) + nuts
                new.append({"id": aid, "name": item["name"], "desc": item["desc"], "nuts": nuts})
                self._milestones.append({
                    "type": "badge",
                    "badge": item["name"],
                    "text": f"达成成就「{item['name']}」：{item['desc']}，奖励 {nuts} 枚松果币",
                    "achievement": aid,
                })
        return new

    def achievements_view(self) -> list[dict[str, Any]]:
        with self.lock:
            metrics = self._metrics_locked()
            owned = set(self.data.get("achievements") or [])
            ts_map = self.data.get("achievements_ts") or {}
            out = []
            for item in ACHIEVEMENTS:
                cur = min(int(metrics.get(item["metric"], 0)), int(item["target"]))
                out.append({
                    "id": item["id"],
                    "name": item["name"],
                    "desc": item["desc"],
                    "got": item["id"] in owned,
                    "cur": cur,
                    "target": int(item["target"]),
                    "reward": int(item.get("reward") or 0),
                    "ts": ts_map.get(item["id"]),
                })
            return out

    def public_diary(self, limit: int = 7) -> list[dict[str, Any]]:
        with self.lock:
            self._roll_day_locked(time.time())
            diary = self.data.get("diary") or []
            limit = max(1, min(DIARY_MAX, int(limit or 7)))
            return [
                {"day": e.get("day"), "text": e.get("text"), "stats": e.get("stats") or {}, "level": e.get("level")}
                for e in reversed(diary[-limit:])
            ]

    def growth_report(self, now: float | None = None) -> dict[str, Any]:
        """最近 7 天成长周报：把日记（含今天未结算的部分）汇总成可展示的数字。"""
        with self.lock:
            now = time.time() if now is None else float(now)
            self._roll_day_locked(now)
            keys = [self.day_key(now - i * 86400) for i in range(6, -1, -1)]  # 7 天，最早在前
            bucket = {k: {"xp": 0, "care": 0, "tasks": 0, "social": 0, "chats": 0} for k in keys}
            for e in self.data.get("diary") or []:
                k = str(e.get("day") or "")
                if k in bucket:
                    st = e.get("stats") or {}
                    for f in ("xp", "care", "tasks", "social", "chats"):
                        bucket[k][f] = int(st.get(f) or 0)
            day = self.data.get("day") or {}
            today = self.day_key(now)
            if str(day.get("key") or "") == today and today in bucket:
                st = day.get("counts") or {}
                for f in ("xp", "care", "tasks", "social", "chats"):
                    bucket[today][f] = int(st.get(f) or 0)
            total = {f: sum(bucket[k][f] for k in keys) for f in ("xp", "care", "tasks", "social", "chats")}
            new_ach = [
                a["name"] for a in self.achievements_view()
                if a.get("ts") and now - float(a["ts"]) <= 7 * 86400
            ]
            diary_days = sum(1 for k in keys if any(bucket[k][f] for f in bucket[k]))
            return {
                "ok": True,
                "days": 7,
                "start": keys[0],
                "end": today,
                "xp": total["xp"],
                "care": total["care"],
                "tasks": total["tasks"],
                "social": total["social"],
                "chats": total["chats"],
                "diary_days": diary_days,
                "active_days": diary_days,
                "streak": int((self.data.get("streak") or {}).get("days") or 0),
                "level": int(self.data.get("level") or 1),
                "stage_name": stage_for_level(int(self.data.get("level") or 1))["name"],
                "total_xp": int(self.data.get("total_xp") or 0),
                "top_skill": self._top_skill_locked(),
                "achievements": new_ach,
                "series": [{"day": k, **bucket[k]} for k in keys],
            }

    def _top_skill_locked(self) -> str:
        skills = self.data.get("skills") or {}
        if not skills:
            return "—"
        key, val = max(skills.items(), key=lambda kv: (int(kv[1].get("lv", 1)), int(kv[1].get("xp", 0))))
        return f"{SKILL_NAMES.get(key, key)} Lv.{val.get('lv', 1)}"

    def export_data(self) -> dict[str, Any]:
        """导出可分享的成长档案（已脱敏：不含 token/路径/内存原文）。"""
        with self.lock:
            return {
                "exported_ts": round(time.time(), 3),
                "card": self.public_card_locked(),
                "metrics": self._metrics_locked(),
                "achievements": self.achievements_view(),
                "diary": self.public_diary(DIARY_MAX),
                "report": self.growth_report(),
                "skills": {k: {"lv": int(v.get("lv", 1)), "xp": int(v.get("xp", 0)), "label": SKILL_NAMES[k]}
                           for k, v in (self.data.get("skills") or {}).items()},
            }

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
            # 跨天结算日记 / 连续互动 / 成就推进
            self._roll_day_locked(now)
            self.check_achievements_locked()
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
        self._bump_locked("xp", gain)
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

            if ok and action in ("feed", "pat", "play", "train"):
                self._bump_locked("care")
                self._bump_locked(action)
            self._grant_badge_locked("first_care")
            self.check_achievements_locked()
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
                self._bump_locked("photos")
            self._grant_badge_locked("first_task")
            if d["stats"]["tasks_ok"] >= 10:
                self._grant_badge_locked("task_10")
            if d["stats"]["tasks_ok"] >= 50:
                self._grant_badge_locked("task_50")
            self._bump_locked("tasks")
            self.check_achievements_locked()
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

    def record_turn(self, user_text: str, reply_text: str, mode: str = "") -> None:
        with self.lock:
            hist = self.data["history"]
            hist.append({"role": "user", "content": _clean_str(user_text, 600), "ts": round(time.time(), 3)})
            entry = {"role": "assistant", "content": _clean_str(reply_text, 800), "ts": round(time.time(), 3)}
            if mode:
                entry["mode"] = str(mode)
            hist.append(entry)
            self.data["history"] = hist[-16:]
            self._bump_locked("chats")
            self.touch_locked()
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

    # --------------------------------------------------- schedules & custom tools
    @staticmethod
    def _next_daily_ts(hh: int, mm: int, now: float) -> float:
        lt = time.localtime(now)
        cand = time.mktime((lt.tm_year, lt.tm_mon, lt.tm_mday, int(hh), int(mm), 0, 0, 0, -1))
        if cand <= now + 1.0:
            cand += 86400.0
        return float(cand)

    @staticmethod
    def public_schedule(s: dict[str, Any]) -> dict[str, Any]:
        return {
            "id": s.get("id"),
            "title": s.get("title"),
            "kind": s.get("kind"),
            "time": str(s.get("time") or ""),
            "every_min": (int(s.get("every_s") or 0) // 60) if s.get("kind") == "interval" else 0,
            "every_s": int(s.get("every_s") or 0),
            "next_ts": float(s.get("next_ts") or 0),
            "enabled": bool(s.get("enabled", True)),
            "run_count": int(s.get("run_count") or 0),
            "created_ts": float(s.get("created_ts") or 0),
            "last_ts": float(s.get("last_ts") or 0),
            "prompt": str(s.get("prompt") or ""),
            "tool": str(s.get("tool") or ""),
            "args": dict(s.get("args") or {}),
            "last_result": str(s.get("last_result") or "")[:300],
            "last_ok": s.get("last_ok"),
        }

    def public_schedules(self) -> list[dict[str, Any]]:
        with self.lock:
            return [self.public_schedule(s) for s in self.data.get("schedules", [])]

    @staticmethod
    def describe_schedule(s: dict[str, Any], now: float | None = None) -> str:
        now = time.time() if now is None else float(now)
        kind = s.get("kind")
        title = str(s.get("title") or "")
        if kind == "daily":
            return f"每天 {s.get('time')} 提醒你「{title}」"
        if kind == "interval":
            return f"每 {int(s.get('every_min') or 1)} 分钟提醒你「{title}」"
        nxt = float(s.get("next_ts") or now)
        left = max(1, int((nxt - now + 59) // 60))
        return f"约 {left} 分钟后（{time.strftime('%H:%M', time.localtime(nxt))}）提醒你「{title}」一次"

    def add_schedule(
        self,
        title: str,
        kind: str = "daily",
        time_str: str = "",
        every_min: Any = 30,
        after_min: Any = 10,
        now: float | None = None,
        prompt: str = "",
        tool: str = "",
        args: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        now = time.time() if now is None else float(now)
        title = _clean_str(title, 40)
        kind = str(kind or "daily").strip().lower()
        if not title:
            return {"ok": False, "error": "提醒内容不能为空。", "text": "要提醒你什么呀？告诉我内容我再定闹钟～"}
        if kind not in SCHEDULE_KINDS:
            return {"ok": False, "error": f"不支持的定时类型：{kind}", "text": "定时类型只支持每天 / 每隔几分钟 / 几分钟后一次哦。"}
        prompt = _clean_str(prompt, 200)
        tool = str(tool or "").strip().lower()[:40]
        if tool and tool not in TASK_TOOLS:
            return {"ok": False, "error": f"定时任务不支持该工具：{tool}", "text": "这个工具不能挂到定时器上，只能由你在屏幕上确认后执行。"}
        safe_args = {}
        if isinstance(args, dict):
            for key in ("width", "quality", "on", "blink"):
                if key in args:
                    safe_args[key] = args[key]
        sched: dict[str, Any] = {
            "id": "sch_" + secrets.token_hex(3),
            "title": title,
            "kind": kind,
            "enabled": True,
            "created_ts": now,
            "last_ts": 0.0,
            "run_count": 0,
            "next_ts": 0.0,
            "time": "",
            "every_s": 0,
            "at_ts": 0.0,
            "prompt": prompt,
            "tool": tool,
            "args": safe_args,
            "last_result": "",
            "last_ok": None,
        }
        if kind == "daily":
            hhmm = parse_hhmm(time_str)
            if not hhmm:
                return {"ok": False, "error": "每天类型需要 HH:MM 时间，例如 08:00。", "text": "每天几点提醒你呀？可以说「每天 8 点」或「每天 08:30」。"}
            sched["time"] = f"{hhmm[0]:02d}:{hhmm[1]:02d}"
            sched["next_ts"] = self._next_daily_ts(hhmm[0], hhmm[1], now)
        elif kind == "interval":
            try:
                minutes = max(1, min(1440, int(float(every_min or 1))))
            except (TypeError, ValueError):
                minutes = 30
            sched["every_s"] = minutes * 60
            sched["next_ts"] = now + minutes * 60
        else:
            try:
                minutes = max(1, min(10080, int(float(after_min or 1))))
            except (TypeError, ValueError):
                minutes = 10
            sched["at_ts"] = now + minutes * 60
            sched["next_ts"] = sched["at_ts"]
        with self.lock:
            arr = self.data.setdefault("schedules", [])
            if len(arr) >= MAX_SCHEDULES:
                return {"ok": False, "error": f"定时任务最多 {MAX_SCHEDULES} 个，请先删掉一些。", "text": f"我的小本本上最多记 {MAX_SCHEDULES} 个定时任务，先删掉几个再定吧～"}
            arr.append(sched)
            self.save()
            pub = self.public_schedule(sched)
        return {"ok": True, "schedule": pub, "schedules": self.public_schedules(), "text": f"定好啦！{self.describe_schedule(pub, now)}"}

    def _find_schedule_locked(self, key: str) -> dict[str, Any] | None:
        key = _clean_str(key, 40)
        if not key:
            return None
        arr = self.data.get("schedules", [])
        for s in arr:
            if s.get("id") == key:
                return s
        for s in arr:
            if str(s.get("title") or "") == key:
                return s
        for s in arr:
            if key in str(s.get("title") or ""):
                return s
        return None

    def remove_schedule(self, key: str) -> dict[str, Any]:
        with self.lock:
            arr = self.data.setdefault("schedules", [])
            hit = self._find_schedule_locked(key)
            if hit is None:
                return {"ok": False, "error": "没有找到这条定时任务。", "text": "我没找到这条定时任务，可能已经删掉啦。", "schedules": self.public_schedules()}
            arr.remove(hit)
            self.save()
            return {"ok": True, "removed": self.public_schedule(hit), "schedules": self.public_schedules(), "text": f"删掉啦：{hit.get('title')}。"}

    def toggle_schedule(self, key: str, enabled: Any = None, now: float | None = None) -> dict[str, Any]:
        now = time.time() if now is None else float(now)
        with self.lock:
            s = self._find_schedule_locked(key)
            if s is None:
                return {"ok": False, "error": "没有找到这条定时任务。", "text": "我没找到这条定时任务。", "schedules": self.public_schedules()}
            new_val = (not bool(s.get("enabled", True))) if enabled is None else bool(enabled)
            s["enabled"] = new_val
            if new_val:
                kind = s.get("kind")
                if kind == "daily":
                    hhmm = parse_hhmm(str(s.get("time") or "")) or (8, 0)
                    s["next_ts"] = self._next_daily_ts(hhmm[0], hhmm[1], now)
                elif kind == "interval":
                    s["next_ts"] = now + max(60, int(s.get("every_s") or 1800))
                else:
                    if float(s.get("at_ts") or 0) <= now:
                        s["at_ts"] = now + 60
                    s["next_ts"] = float(s["at_ts"])
            self.save()
            pub = self.public_schedule(s)
        return {"ok": True, "schedule": pub, "schedules": self.public_schedules(), "text": ("已开启：" if new_val else "已暂停：") + f"「{pub.get('title')}」"}

    def due_schedules(self, now: float | None = None) -> list[dict[str, Any]]:
        """返回已到期的启用定时任务并推进下次时间（关机很久也只补触发一次）。"""
        now = time.time() if now is None else float(now)
        fired: list[dict[str, Any]] = []
        with self.lock:
            changed = False
            for s in self.data.get("schedules", []):
                if not s.get("enabled", True):
                    continue
                try:
                    nxt = float(s.get("next_ts") or 0)
                except (TypeError, ValueError):
                    nxt = 0.0
                if nxt <= 0 or nxt > now:
                    continue
                fired.append(self.public_schedule(s))
                s["last_ts"] = now
                s["run_count"] = int(s.get("run_count") or 0) + 1
                kind = s.get("kind")
                if kind == "once":
                    s["enabled"] = False
                    s["next_ts"] = 0.0
                elif kind == "daily":
                    hhmm = parse_hhmm(str(s.get("time") or "")) or (8, 0)
                    s["next_ts"] = self._next_daily_ts(hhmm[0], hhmm[1], now)
                else:
                    s["next_ts"] = now + max(60, int(s.get("every_s") or 1800))
                changed = True
            if changed:
                self.save()
        return fired

    def mark_schedule_result(self, key: str, ok: bool, text: str = "") -> None:
        """记录定时任务最近一次执行结果（供前台任务页展示）。"""
        key = _clean_str(key, 40)
        if not key:
            return
        with self.lock:
            s = self._find_schedule_locked(key)
            if s is None:
                return
            s["last_result"] = str(text or "")[:300]
            s["last_ok"] = bool(ok)
            s["last_ts"] = time.time()
            self.save()

    def public_tool(self, t: dict[str, Any]) -> dict[str, Any]:
        return {
            "id": t.get("id"),
            "name": t.get("name"),
            "description": str(t.get("description") or ""),
            "command": str(t.get("command") or ""),
            "run_count": int(t.get("run_count") or 0),
            "created_ts": float(t.get("created_ts") or 0),
        }

    def public_custom_tools(self) -> list[dict[str, Any]]:
        with self.lock:
            return [self.public_tool(t) for t in self.data.get("custom_tools", [])]

    def find_custom_tool(self, key: str) -> dict[str, Any] | None:
        key = _clean_str(key, 24)
        if not key:
            return None
        with self.lock:
            for t in self.data.get("custom_tools", []):
                if t.get("id") == key or str(t.get("name") or "") == key:
                    return dict(t)
        return None

    def add_custom_tool(self, name: str, description: str = "", command: str = "", now: float | None = None) -> dict[str, Any]:
        now = time.time() if now is None else float(now)
        name = _clean_str(name, 12)
        description = _clean_str(description, 60)
        command = str(command or "").strip()[:500]
        if not name:
            return {"ok": False, "error": "工具名字不能为空。", "text": "给工具起个短一点的名字吧～"}
        if not command:
            return {"ok": False, "error": "工具命令不能为空。", "text": "没有命令工具跑不起来，告诉我要执行什么命令呀。"}
        with self.lock:
            arr = self.data.setdefault("custom_tools", [])
            if any(str(t.get("name")) == name for t in arr):
                return {"ok": False, "error": f"已经有叫「{name}」的工具了。", "text": f"已经有个叫「{name}」的工具啦，换个名字或者直接运行它。", "tools": self.public_custom_tools()}
            if len(arr) >= MAX_CUSTOM_TOOLS:
                return {"ok": False, "error": f"自定义工具最多 {MAX_CUSTOM_TOOLS} 个，请先删掉一些。", "text": f"我的工具箱最多放 {MAX_CUSTOM_TOOLS} 个小工具，先删掉几个吧～", "tools": self.public_custom_tools()}
            tool = {
                "id": "tool_" + secrets.token_hex(3),
                "name": name,
                "description": description,
                "command": command,
                "created_ts": now,
                "run_count": 0,
                "last_ts": 0.0,
            }
            arr.append(tool)
            self.save()
            pub = self.public_tool(tool)
            return {"ok": True, "tool": pub, "tools": self.public_custom_tools(), "text": f"做好啦！以后对我说「运行工具 {name}」我就执行它，也可以到工具页点「运行」。"}

    def remove_custom_tool(self, key: str) -> dict[str, Any]:
        key = _clean_str(key, 24)
        with self.lock:
            arr = self.data.setdefault("custom_tools", [])
            hit = next((t for t in arr if key and (t.get("id") == key or str(t.get("name") or "") == key)), None)
            if hit is None:
                return {"ok": False, "error": "没有找到这个工具。", "text": "我没找到这个工具，可能已经删掉啦。", "tools": self.public_custom_tools()}
            arr.remove(hit)
            self.save()
            return {"ok": True, "removed": self.public_tool(hit), "tools": self.public_custom_tools(), "text": f"已删除工具「{hit.get('name')}」。"}

    def mark_tool_run(self, tool_id: str) -> None:
        with self.lock:
            for t in self.data.get("custom_tools", []):
                if t.get("id") == tool_id:
                    t["run_count"] = int(t.get("run_count") or 0) + 1
                    t["last_ts"] = time.time()
                    self.save()
                    break

    def recent_history(self, limit: int = 16) -> list[dict[str, Any]]:
        try:
            limit = max(1, min(16, int(limit or 16)))
        except (TypeError, ValueError):
            limit = 16
        with self.lock:
            hist = self.data.get("history", [])
            return [
                {"role": h.get("role"), "content": str(h.get("content") or "")[:600], "ts": float(h.get("ts") or 0)}
                for h in hist[-limit:]
                if h.get("role") in ("user", "assistant")
            ]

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
            self._bump_locked("social")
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
                self._bump_locked("social")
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

    def _ensure_ai_locked(self, now: float) -> tuple[dict[str, Any], dict[str, Any]]:
        sc = self.data.get("scene")
        if not isinstance(sc, dict):
            sc = {"theme_override": "", "snowman": 0.0, "last_event": "", "updated_ts": now,
                  "ai": default_scene_ai(now)}
            self.data["scene"] = sc
        ai = sc.get("ai")
        if not isinstance(ai, dict):
            ai = default_scene_ai(now)
            sc["ai"] = ai
        else:
            for k, v in default_scene_ai(now).items():
                if k not in ai:
                    ai[k] = v
        today = time.strftime("%Y-%m-%d", time.localtime(now))
        if ai.get("day") != today:
            ai["day"] = today
            ai["used_today"] = 0
            ai["auto_used_today"] = 0
        return sc, ai

    def _ai_snapshot_locked(self, now: float, caps: dict[str, Any] | None = None) -> dict[str, Any]:
        _sc, ai = self._ensure_ai_locked(now)
        caps = caps if isinstance(caps, dict) else {}
        daily_cap = max(1, int(caps.get("daily_cap") or AI_SCENE_DAILY_CAP))
        auto_cap = max(0, int(caps.get("auto_cap") if caps.get("auto_cap") is not None else AI_SCENE_AUTO_CAP))
        status = str(ai.get("status") or "idle")
        expires = float(ai.get("expires_ts") or 0.0)
        path = str(ai.get("path") or "")
        active = bool(status == "ready" and path and expires > now)
        used = int(ai.get("used_today") or 0)
        return {
            "id": str(ai.get("id") or ""),
            "status": status,
            "active": active,
            "path": path if active else "",
            "title": str(ai.get("title") or ""),
            "caption": str(ai.get("caption") or ""),
            "idea": str(ai.get("idea") or ""),
            "source": str(ai.get("source") or ""),
            "ts": float(ai.get("ts") or 0.0),
            "expires_ts": expires if active else 0.0,
            "remaining_s": int(max(0.0, expires - now)) if active else 0,
            "error": str(ai.get("error") or ""),
            "used_today": used,
            "auto_used_today": int(ai.get("auto_used_today") or 0),
            "daily_cap": daily_cap,
            "auto_cap": auto_cap,
            "remaining": max(0, daily_cap - used),
            "total": int(ai.get("total") or 0),
            "auto_enabled": bool(caps.get("auto_enabled", False)),
            "auto_gap_s": float(caps.get("auto_gap_s") or AI_SCENE_AUTO_GAP_S),
            "last_title": str(ai.get("last_title") or ""),
            "last_caption": str(ai.get("last_caption") or ""),
            "last_idea": str(ai.get("last_idea") or ""),
        }

    def scene_snapshot(self, now: float | None = None, ai_caps: dict[str, Any] | None = None) -> dict[str, Any]:
        """3.6 动态场景快照：自动主题（真实时间）+ 手动覆盖 + 雪人状态；3.7 附云端 AI 场景。"""
        with self.lock:
            now = time.time() if now is None else float(now)
            sc, _ai = self._ensure_ai_locked(now)
            override = str(sc.get("theme_override") or "").strip().lower()
            if override not in SCENE_THEMES:
                override = ""
            auto = auto_scene_theme(now)
            theme = override or auto
            try:
                snowman = float(sc.get("snowman") or 0.0)
            except (TypeError, ValueError):
                snowman = 0.0
            return {
                "theme_override": override,
                "auto_theme": auto,
                "theme": theme,
                "label": SCENE_THEME_LABELS.get(theme, theme),
                "snowman": round(snowman, 3),
                "snowman_visible": bool(snowman > 0 and theme.startswith("winter_")),
                "last_event": str(sc.get("last_event") or ""),
                "updated_ts": float(sc.get("updated_ts") or 0),
                "ai": self._ai_snapshot_locked(now, ai_caps),
            }

    def can_generate_ai_scene(
        self, now: float | None = None, *, auto: bool = False,
        daily_cap: int = AI_SCENE_DAILY_CAP, auto_cap: int = AI_SCENE_AUTO_CAP,
        auto_gap_s: float = AI_SCENE_AUTO_GAP_S, cooldown_s: float = 3.0,
    ) -> tuple[bool, str]:
        """检查 AI 场景配额/冷却；返回 (ok, reason)。"""
        with self.lock:
            now = time.time() if now is None else float(now)
            _sc, ai = self._ensure_ai_locked(now)
            if ai.get("status") == "generating":
                return False, "busy"
            if int(ai.get("used_today") or 0) >= int(daily_cap):
                return False, "quota"
            last_ts = float(ai.get("last_ts") or 0.0)
            if last_ts and now - last_ts < float(cooldown_s):
                return False, "cooldown"
            if auto:
                if int(ai.get("auto_used_today") or 0) >= int(auto_cap):
                    return False, "auto_quota"
                last_auto = float(ai.get("last_auto_ts") or 0.0)
                if last_auto and now - last_auto < float(auto_gap_s):
                    return False, "auto_gap"
            return True, ""

    def begin_ai_scene(self, scene_id: str, idea: str, source: str, now: float | None = None,
                       auto: bool = False) -> dict[str, Any]:
        with self.lock:
            now = time.time() if now is None else float(now)
            sc, ai = self._ensure_ai_locked(now)
            ai["status"] = "generating"
            ai["id"] = str(scene_id or "")
            ai["idea"] = str(idea or "")[:160]
            ai["source"] = str(source or "drawer")[:16]
            ai["title"] = ""
            ai["caption"] = ""
            ai["prompt"] = ""
            ai["path"] = ""
            ai["error"] = ""
            ai["ts"] = now
            ai["expires_ts"] = 0.0
            ai["used_today"] = int(ai.get("used_today") or 0) + 1
            if auto:
                ai["auto_used_today"] = int(ai.get("auto_used_today") or 0) + 1
                ai["last_auto_ts"] = now
            ai["last_ts"] = now
            sc["last_event"] = "ai_generating"
            sc["updated_ts"] = now
            self.save()
            return self._ai_snapshot_locked(now)

    def finish_ai_scene(self, scene_id: str, path: str, title: str, caption: str, prompt: str = "",
                        now: float | None = None, ttl_s: float = AI_SCENE_TTL_S) -> dict[str, Any] | None:
        """写入生成成功的 AI 场景；若期间被清除/换了新 id，则忽略旧结果返回 None。"""
        with self.lock:
            now = time.time() if now is None else float(now)
            sc, ai = self._ensure_ai_locked(now)
            if str(ai.get("id") or "") != str(scene_id or "") or ai.get("status") != "generating":
                return None
            ai["status"] = "ready"
            ai["path"] = str(path or "")
            ai["title"] = str(title or "")[:40]
            ai["caption"] = str(caption or "")[:80]
            ai["prompt"] = str(prompt or "")[:400]
            ai["error"] = ""
            ai["ts"] = now
            ai["expires_ts"] = now + max(60.0, float(ttl_s or AI_SCENE_TTL_S))
            ai["total"] = int(ai.get("total") or 0) + 1
            ai["last_title"] = ai["title"]
            ai["last_caption"] = ai["caption"]
            ai["last_idea"] = str(ai.get("idea") or "")
            ai["last_ts"] = now
            sc["last_event"] = "ai_scene"
            sc["updated_ts"] = now
            self.save()
            return self._ai_snapshot_locked(now)

    def fail_ai_scene(self, scene_id: str, error: str, now: float | None = None) -> dict[str, Any]:
        with self.lock:
            now = time.time() if now is None else float(now)
            sc, ai = self._ensure_ai_locked(now)
            if str(ai.get("id") or "") == str(scene_id or "") and ai.get("status") == "generating":
                ai["status"] = "error"
                ai["error"] = str(error or "AI 场景生成失败")[:120]
                ai["path"] = ""
                ai["expires_ts"] = 0.0
                # 失败的尝试不占每日额度
                if int(ai.get("used_today") or 0) > 0:
                    ai["used_today"] = int(ai["used_today"]) - 1
                if str(ai.get("source") or "") == "auto" and int(ai.get("auto_used_today") or 0) > 0:
                    ai["auto_used_today"] = int(ai["auto_used_today"]) - 1
                sc["last_event"] = "ai_scene_error"
                sc["updated_ts"] = now
                self.save()
            return self._ai_snapshot_locked(now)

    def clear_ai_scene(self, now: float | None = None) -> dict[str, Any]:
        """关闭 AI 场景覆盖，回到本地季节主题；保留配额计数。"""
        with self.lock:
            now = time.time() if now is None else float(now)
            sc, ai = self._ensure_ai_locked(now)
            ai["status"] = "idle"
            ai["id"] = ""
            ai["path"] = ""
            ai["title"] = ""
            ai["caption"] = ""
            ai["prompt"] = ""
            ai["error"] = ""
            ai["expires_ts"] = 0.0
            ai["ts"] = now
            sc["last_event"] = "ai_scene_clear"
            sc["updated_ts"] = now
            self.save()
            return self._ai_snapshot_locked(now)

    def set_scene_theme(self, theme: str, now: float | None = None) -> dict[str, Any] | None:
        """设置手动主题（auto/空 表示跟随真实时间）；非法值返回 None 且不改状态。"""
        normalized = normalize_scene_theme(theme)
        if normalized is None:
            return None
        with self.lock:
            now = time.time() if now is None else float(now)
            sc = self.data.get("scene")
            if not isinstance(sc, dict):
                sc = {"theme_override": "", "snowman": 0.0, "last_event": "", "updated_ts": now}
                self.data["scene"] = sc
            sc["theme_override"] = "" if normalized == "auto" else normalized
            sc["last_event"] = "theme"
            sc["updated_ts"] = now
            self.save()
            return self.scene_snapshot(now)

    def set_scene_season(self, season: str, daypart: str | None = None, now: float | None = None) -> dict[str, Any] | None:
        """只换季节（保持当前时段）或只换时段（保持当前季节），返回快照；非法返回 None。"""
        with self.lock:
            now = time.time() if now is None else float(now)
            cur = self.scene_snapshot(now)["theme"]
            cur_season, cur_day = cur.split("_", 1)
            target_season = cur_season
            target_day = cur_day
            if season:
                mapped = normalize_scene_season(season)
                if mapped is None:
                    return None
                target_season = mapped
            if daypart:
                mapped = normalize_scene_daypart(daypart)
                if mapped is None:
                    return None
                target_day = mapped
            return self.set_scene_theme(f"{target_season}_{target_day}", now)

    def build_snowman(self, now: float | None = None) -> dict[str, Any]:
        """记录一个堆好的雪人（时间戳 >0 即在冬季主题显示）；若当前不是冬季，自动切到 winter_当前时段。"""
        with self.lock:
            now = time.time() if now is None else float(now)
            cur = self.scene_snapshot(now)["theme"]
            sc = self.data.get("scene")
            if not isinstance(sc, dict):
                sc = {"theme_override": "", "snowman": 0.0, "last_event": "", "updated_ts": now}
                self.data["scene"] = sc
            if not cur.startswith("winter_"):
                daypart = cur.split("_", 1)[-1] if "_" in cur else auto_scene_theme(now).split("_", 1)[-1]
                sc["theme_override"] = f"winter_{daypart}"
            sc["snowman"] = round(now, 3)
            sc["last_event"] = "snowman"
            sc["updated_ts"] = now
            self.save()
            return self.scene_snapshot(now)

    def clear_snowman(self, now: float | None = None) -> dict[str, Any]:
        with self.lock:
            now = time.time() if now is None else float(now)
            sc = self.data.get("scene")
            if not isinstance(sc, dict):
                sc = {"theme_override": "", "snowman": 0.0, "last_event": "", "updated_ts": now}
                self.data["scene"] = sc
            sc["snowman"] = 0.0
            sc["last_event"] = "clear_snowman"
            sc["updated_ts"] = now
            self.save()
            return self.scene_snapshot(now)

    def touch_scene_event(self, event: str, now: float | None = None) -> None:
        with self.lock:
            now = time.time() if now is None else float(now)
            sc = self.data.get("scene")
            if isinstance(sc, dict):
                sc["last_event"] = str(event or "")
                sc["updated_ts"] = now
                self.save()

    def ui_snapshot(self, board_device_id: str = "", ai_caps: dict[str, Any] | None = None) -> dict[str, Any]:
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
                "diary_count": len(d.get("diary") or []),
                "streak": int((d.get("streak") or {}).get("days") or 0),
                "achievement_got": len([a for a in d.get("achievements") or [] if any(x["id"] == a for x in ACHIEVEMENTS)]),
                "achievement_total": len(ACHIEVEMENTS),
                "stats": dict(d["stats"]),
                "friends": friends,
                "friend_count": len(d["friends"]),
                "inbox": inbox_preview,
                "unread": unread,
                "memory_count": len(d["memory"]),
                "schedules": [self.public_schedule(s) for s in d.get("schedules", [])],
                "schedule_count": sum(1 for s in d.get("schedules", []) if s.get("enabled", True)),
                "custom_tools": [self.public_tool(t) for t in d.get("custom_tools", [])],
                "tool_count": len(d.get("custom_tools", [])),
                "scene": self.scene_snapshot(ai_caps=ai_caps),
                "board_device_id": str(board_device_id or ""),
            }
