"""3.7 云端实时生图 / 场景导演（V3）。

流程：idea（主人一句话/抽屉预设/自动导演）→ 云端 LLM 导演成标题+旁白+英文生图 prompt
→ OpenAI 兼容 POST {endpoint}/images/generations → 图片落盘到 state 同目录 scenes/。
设计约束：
- 只用标准库（板端无 PIL 依赖）；不读/不打印 Key，Key 由 PetEngine 传入；
- 导演 LLM 不可用/超时/解析失败时自动退回本地模板，不阻塞生图；
- 生图模型未配置、额度用尽、接口失败均抛 BridgeError，由 Agent 转成口语回复并回退本地季节场景。
"""
from __future__ import annotations

import json
import os
import re
import time
import uuid
from pathlib import Path
from typing import Any

from .common import BridgeError
from .pet_board import image_bytes_from_response, image_generations
from .pet_llm import request_completion
from .pet_state import AI_SCENE_AUTO_CAP, AI_SCENE_AUTO_GAP_S, AI_SCENE_DAILY_CAP, AI_SCENE_KEEP_MAX, AI_SCENE_TTL_S, SCENE_THEME_LABELS

AI_SCENE_VERSION = "3.7.0"
DEFAULT_IMAGE_SIZE = "1024x576"

PET_LOOKS = {
    1: "a tiny round pinecone sprite with a cream-colored belly, warm amber-brown scales, a little green sprout leaf on its head, big sparkling dark eyes and short stubby limbs",
    2: "a small lively pinecone spirit with warm brown scales, a bright green leaf tuft, big curious eyes and little paws",
    3: "a graceful growing pinecone spirit with layered golden-brown scales, a leafy collar, bright bright eyes and a gentle smile",
    4: "a majestic yet cute pinecone forest spirit with luminous golden-amber scales, a crown of emerald leaves, a soft forest-light aura and big gentle eyes",
}

SEASON_HINTS = {
    "spring": "lush spring meadow with cherry blossom petals drifting in the air, fresh green pines, wild flowers and a winding path",
    "summer": "vibrant summer pine forest with deep green foliage, ferns, butterflies and a clear babbling brook",
    "autumn": "golden autumn pine forest with warm orange maple leaves falling, a wooden signpost and piles of leaves on the path",
    "winter": "cozy snowy winter pine forest with soft snow drifts, snow-dusted branches, a wooden signpost and warm distant cabin lights",
}
DAYPART_HINTS = {
    "morning": "soft early-morning golden sunlight, pale mist and dew",
    "day": "bright clear daylight, vivid colors and gentle sunbeams",
    "dusk": "warm orange-pink sunset glow, long soft shadows",
    "night": "starry deep-blue night sky, glowing fireflies and cozy warm lantern light",
}

AUTO_IDEAS = {
    "spring": [
        "春天的樱花林里，我在花瓣雨里转圈圈，远处是刚冒出嫩芽的松树和一条小路",
        "清晨的松林草地开满野花，我坐在花丛边好奇地追一只蝴蝶",
    ],
    "summer": [
        "夏夜的小溪边，萤火虫一闪一闪，我蹲在石头上开心地数光点",
        "午后的松林里阳光斑驳，我在小溪边踩水，旁边有蝴蝶飞过",
    ],
    "autumn": [
        "秋天的金色松林里落叶纷飞，我在厚厚的落叶堆上打滚",
        "黄昏的松林小路铺满红黄落叶，我抱着一片比自己还大的枫叶",
    ],
    "winter": [
        "大雪后的松林小路，我裹着暖暖的围巾在雪地里打滚，旁边立着刚堆好的雪人",
        "冬夜的小木屋前飘着雪花，我提着一盏小灯笼在松树下等主人回家",
    ],
}

DIRECTOR_SYSTEM = (
    "你是松果灵宠 PineaPet 的「云端场景导演」。根据主人的一句话想法、当前季节时段和宠物信息，"
    "输出一幅 16:9 温暖治愈插画场景的生成方案。只输出一个 JSON 对象，不要 markdown，不要解释。\n"
    "JSON 字段：\n"
    "- title：中文场景标题，6~12 个字，有画面感；\n"
    "- caption：中文旁白，20~40 个字，用宠物第一人称、俏皮可爱，不要括号动作；\n"
    "- prompt：英文文生图提示词，120~220 个英文单词。必须描述：整幅完整场景（不要纯背景空镜）、"
    "可爱的松果精灵主角清晰站在前景（占画面高度约三分之一）、当前季节和光线、具体环境细节、画风"
    "「cozy painterly storybook illustration, soft brush strokes, rich atmospheric lighting, warm healing mood, high detail」。"
    "不要任何文字、字母、水印、界面元素。\n"
)


def _truthy(value: Any, default: bool = False) -> bool:
    if value is None or value == "":
        return default
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() in ("1", "true", "yes", "on", "y")


def _pick(*values: Any, default: Any = "") -> Any:
    for v in values:
        if v is not None and str(v).strip() != "":
            return v
    return default


def scene_cfg(ai_cfg: dict[str, Any] | None, pet_cfg: dict[str, Any] | None) -> dict[str, Any]:
    """合并 pet_cfg > ai_cfg > 环境变量 > 默认值的 AI 场景配置。"""
    ai = ai_cfg if isinstance(ai_cfg, dict) else {}
    pet = pet_cfg if isinstance(pet_cfg, dict) else {}
    try:
        daily_cap = int(_pick(pet.get("scene_daily_cap"), ai.get("scene_daily_cap"), os.environ.get("DBRIDGE_SCENE_DAILY_CAP"), default=AI_SCENE_DAILY_CAP))
    except (TypeError, ValueError):
        daily_cap = AI_SCENE_DAILY_CAP
    try:
        auto_cap = int(_pick(pet.get("scene_auto_cap"), ai.get("scene_auto_cap"), os.environ.get("DBRIDGE_SCENE_AUTO_CAP"), default=AI_SCENE_AUTO_CAP))
    except (TypeError, ValueError):
        auto_cap = AI_SCENE_AUTO_CAP
    try:
        auto_gap = float(_pick(pet.get("scene_auto_gap_s"), ai.get("scene_auto_gap_s"), os.environ.get("DBRIDGE_SCENE_AUTO_GAP_S"), default=AI_SCENE_AUTO_GAP_S))
    except (TypeError, ValueError):
        auto_gap = AI_SCENE_AUTO_GAP_S
    try:
        ttl_s = float(_pick(pet.get("scene_ttl_s"), ai.get("scene_ttl_s"), os.environ.get("DBRIDGE_SCENE_TTL_S"), default=AI_SCENE_TTL_S))
    except (TypeError, ValueError):
        ttl_s = AI_SCENE_TTL_S
    auto_raw = _pick(pet.get("scene_auto"), ai.get("scene_auto"), os.environ.get("DBRIDGE_SCENE_AUTO"), default=None)
    return {
        "image_model": str(_pick(pet.get("image_model"), ai.get("image_model"), os.environ.get("DBRIDGE_IMAGE_MODEL"), default="")).strip()[:80],
        "image_endpoint": str(_pick(pet.get("image_endpoint"), ai.get("image_endpoint"), os.environ.get("DBRIDGE_IMAGE_ENDPOINT"), default="")).strip()[:200],
        "image_size": str(_pick(pet.get("image_size"), ai.get("image_size"), os.environ.get("DBRIDGE_IMAGE_SIZE"), default=DEFAULT_IMAGE_SIZE)).strip()[:24],
        "auto_enabled": _truthy(auto_raw, False),
        "daily_cap": max(1, min(200, daily_cap)),
        "auto_cap": max(0, min(50, auto_cap)),
        "auto_gap_s": max(300.0, auto_gap),
        "ttl_s": max(120.0, min(86400.0, ttl_s)),
    }


def caps_for_state(cfg: dict[str, Any]) -> dict[str, Any]:
    return {
        "daily_cap": int(cfg.get("daily_cap") or AI_SCENE_DAILY_CAP),
        "auto_cap": int(cfg.get("auto_cap") if cfg.get("auto_cap") is not None else AI_SCENE_AUTO_CAP),
        "auto_enabled": bool(cfg.get("auto_enabled")),
        "auto_gap_s": float(cfg.get("auto_gap_s") or AI_SCENE_AUTO_GAP_S),
    }


def _theme_bits(theme: str) -> tuple[str, str]:
    bits = str(theme or "").strip().lower().split("_")
    season = bits[0] if bits and bits[0] in SEASON_HINTS else "winter"
    daypart = bits[1] if len(bits) > 1 and bits[1] in DAYPART_HINTS else "day"
    return season, daypart


def _pet_desc(form: int) -> str:
    try:
        f = max(1, min(4, int(form or 1)))
    except (TypeError, ValueError):
        f = 1
    return PET_LOOKS.get(f, PET_LOOKS[1])


def build_local_prompt(idea: str, theme: str, snap: dict[str, Any]) -> str:
    season, daypart = _theme_bits(theme)
    form = int(snap.get("form") or 1)
    label = SCENE_THEME_LABELS.get(str(theme), str(theme))
    clean_idea = " ".join(str(idea or "").split())[:160]
    parts = [
        "A cozy painterly storybook illustration, 16:9 widescreen full scene, soft brush strokes, rich atmospheric lighting, warm healing mood, high detail.",
        f"The scene is set in {SEASON_HINTS[season]}, with {DAYPART_HINTS[daypart]}.",
        f"In the foreground stands the main character: {_pet_desc(form)}, looking happy and lively, clearly visible about one third of the frame height, naturally interacting with the surroundings.",
        f"Pet name: {str(snap.get('name') or '果仔')}. Current time theme: {label}.",
    ]
    if clean_idea:
        parts.append(f"Owner's scene idea (may be Chinese, follow its meaning closely): {clean_idea}.")
    parts.append("No text, no letters, no watermark, no logo, no UI elements, no frame borders. Keep the pet cute and on-model.")
    return " ".join(parts)[:1200]


def _fallback_direct(idea: str, theme: str, snap: dict[str, Any], reason: str = "") -> dict[str, Any]:
    season, daypart = _theme_bits(theme)
    clean = re.sub(r"\s+", " ", str(idea or "")).strip(" 。.!！?？,，~～")
    title = clean[:12] if clean else f"{SCENE_THEME_LABELS.get(theme, '松林')}小冒险"
    if len(clean) > 12:
        title = clean[:10] + "…"
    caption = f"看！我把「{title}」变出来啦，喜欢吗？"
    return {"title": title, "caption": caption[:40], "prompt": build_local_prompt(idea, theme, snap), "director": "local", "reason": reason}


def _parse_director_json(text: str) -> dict[str, Any] | None:
    raw = str(text or "").strip()
    if not raw:
        return None
    raw = re.sub(r"^```(?:json)?\s*|\s*```$", "", raw.strip(), flags=re.S)
    candidates = [raw]
    m = re.search(r"\{.*\}", raw, flags=re.S)
    if m:
        candidates.append(m.group(0))
    for cand in candidates:
        try:
            obj = json.loads(cand)
        except ValueError:
            continue
        if isinstance(obj, dict) and str(obj.get("prompt") or "").strip():
            return obj
    return None


def direct_scene(engine: Any, key: str, idea: str, theme: str, snap: dict[str, Any], timeout_s: float = 14.0) -> dict[str, Any]:
    """云端 LLM 场景导演；失败/无 Key 静默退回本地模板。"""
    fallback = _fallback_direct(idea, theme, snap)
    if not key:
        return fallback
    system = DIRECTOR_SYSTEM
    user = (
        f"主人想法：{str(idea or '自由发挥一个适合当前场景的小故事').strip()[:160]}\n"
        f"当前时段主题：{SCENE_THEME_LABELS.get(str(theme), str(theme))}\n"
        f"宠物：名字 {str(snap.get('name') or '果仔')}，阶段 {str(snap.get('stage_name') or '松果崽')}（形态 {int(snap.get('form') or 1)}/4），"
        f"心情 {str(snap.get('mood_label') or '悠闲自在')}，饱食 {int(snap.get('satiety') or 0)}，精力 {int(snap.get('energy') or 0)}\n"
        f"主角外观：{_pet_desc(int(snap.get('form') or 1))}\n"
        "请给出 JSON：title / caption / prompt。"
    )
    try:
        resp = request_completion(
            engine.ai_cfg, key,
            [{"role": "system", "content": system}, {"role": "user", "content": user}],
            [], model=engine.model, timeout_s=timeout_s, max_tokens=420,
        )
        msg = ((resp.get("choices") or [{}])[0].get("message") or {})
        content = msg.get("content")
        if isinstance(content, list):
            content = "".join(str(p.get("text") or "") for p in content if isinstance(p, dict))
        parsed = _parse_director_json(str(content or ""))
        if not parsed:
            return fallback
        prompt = str(parsed.get("prompt") or "").strip()
        if len(prompt) < 30:
            return fallback
        title = str(parsed.get("title") or fallback["title"]).strip()[:12] or fallback["title"]
        caption = str(parsed.get("caption") or fallback["caption"]).strip()[:40] or fallback["caption"]
        return {"title": title, "caption": caption, "prompt": prompt[:1200], "director": "llm"}
    except Exception as exc:  # noqa: BLE001 - 导演失败不能阻断生图，本地模板兜底
        fb = dict(fallback)
        fb["reason"] = type(exc).__name__
        return fb


def generate_scene_image(ai_cfg: dict[str, Any], key: str, cfg: dict[str, Any], prompt: str, timeout_s: float = 80.0) -> tuple[bytes, str]:
    """调用 OpenAI 兼容 /images/generations，返回 (blob, 'jpg'|'png')。

    不同网关对 response_format/size 支持不一：400/422 时逐级精简参数重试（400 不会出图计费），超时/鉴权直接报错。
    """
    model = str(cfg.get("image_model") or "").strip()
    if not model:
        raise BridgeError(
            "ai_config",
            "还没配置生图模型：请在「AI 设置」填写生图模型，或在 agent.json 的 ai.image_model 里设置（如 seedream-3.0 / gpt-image-1）。",
        )
    payload_base: dict[str, Any] = {"model": model, "prompt": str(prompt or "")[:2000], "n": 1}
    size = str(cfg.get("image_size") or DEFAULT_IMAGE_SIZE)
    variants: list[dict[str, Any]] = [
        dict(payload_base, size=size, response_format="b64_json"),
        dict(payload_base, size=size),
        dict(payload_base),
    ]
    ai_for_call = dict(ai_cfg or {})
    if cfg.get("image_endpoint"):
        ai_for_call["image_endpoint"] = cfg["image_endpoint"]
    last_exc: BridgeError | None = None
    for idx, payload in enumerate(variants):
        try:
            data = image_generations(ai_for_call, key, payload, timeout_s=timeout_s)
        except BridgeError as exc:
            last_exc = exc
            status = (exc.details or {}).get("http_status") if isinstance(exc.details, dict) else None
            if status in (400, 422) and idx < len(variants) - 1:
                continue
            raise
        return image_bytes_from_response(data)
    if last_exc is not None:
        raise last_exc
    raise BridgeError("ai_error", "云端生图失败。")


def produce_scene(engine: Any, key: str, idea: str, theme: str, snap: dict[str, Any], cfg: dict[str, Any]) -> dict[str, Any]:
    """导演 + 生图（同步、阻塞，在线程/单测中调用）；返回 {title, caption, prompt, director, blob, ext}。"""
    directed = direct_scene(engine, key, idea, theme, snap)
    blob, ext = generate_scene_image(engine.ai_cfg, key, cfg, directed["prompt"])
    out = dict(directed)
    out["blob"] = blob
    out["ext"] = ext
    return out


def auto_idea(theme: str, now: float | None = None) -> str:
    season, _daypart = _theme_bits(theme)
    ideas = AUTO_IDEAS.get(season) or AUTO_IDEAS["winter"]
    now = time.time() if now is None else float(now)
    slot = int(now // 1800) + int(now // 86400)
    return ideas[slot % len(ideas)]


def scenes_dir(state: Any) -> Path:
    return Path(state.path).parent / "scenes"


def save_scene_image(directory: Path, scene_id: str, blob: bytes, ext: str) -> Path:
    directory = Path(directory)
    directory.mkdir(parents=True, exist_ok=True)
    safe = re.sub(r"[^a-zA-Z0-9_-]", "", str(scene_id or ""))[:24] or uuid.uuid4().hex[:8]
    suffix = "png" if str(ext).lower() == "png" else "jpg"
    path = directory / f"ai_scene_{safe}.{suffix}"
    tmp = directory / f".{path.name}.{os.getpid()}.tmp"
    tmp.write_bytes(blob)
    os.replace(tmp, path)
    return path


def cleanup_scenes(directory: Path, keep_path: str = "", max_keep: int = AI_SCENE_KEEP_MAX) -> int:
    """只清理本应用生成的 ai_scene_* 文件，保留最新 max_keep 张（含当前 keep_path）。"""
    removed = 0
    try:
        files = [p for p in Path(directory).glob("ai_scene_*") if p.is_file() and p.suffix.lower() in (".jpg", ".png")]
    except OSError:
        return 0
    keep = str(Path(keep_path).name) if keep_path else ""
    files.sort(key=lambda p: (p.name == keep, p.stat().st_mtime if p.exists() else 0.0), reverse=True)
    for p in files[max(0, int(max_keep)):]:
        if p.name == keep:
            continue
        try:
            p.unlink()
            removed += 1
        except OSError:
            pass
    return removed