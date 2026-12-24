#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""渲染「松果灵宠 PineaPet」演示视频的 9 张 1280×720 分镜（s0..s8.png）与封面 poster.jpg。

素材来源（全部来自本仓库真实产物，不造图）：
  * 3.5.1 板 A 真机实屏截图：pineapet/docs/images/v351/p8_*.jpg
  * 3.5.1 界面状态渲染：tools/render_preview.py 生成的 29 个状态（缺省时自动现渲染）
  * 4 阶段进化：本脚本用 app/main.py + preview_mock 现场渲染 4 个形态的首页

用法：
  python -B pineapet/tools/make_demo_slides.py [输出目录]
  默认输出到 <开发包>/.maixpy/pineapet_demo/slides，并把封面写入 pineapet/docs/poster.jpg
"""
from __future__ import annotations

import subprocess
import sys
from pathlib import Path

from PIL import Image, ImageDraw, ImageFilter, ImageFont

TOOLS = Path(__file__).resolve().parent
PINEAPET = TOOLS.parent
ROOT = PINEAPET.parent
LIVE = PINEAPET / "docs" / "images" / "v351"
WORK = ROOT / ".maixpy" / "pineapet_demo"
PREV = WORK / "previews"
OUT = Path(sys.argv[1]) if len(sys.argv) > 1 else WORK / "slides"
OUT.mkdir(parents=True, exist_ok=True)
POSTER = PINEAPET / "docs" / "poster.jpg"
ICON = PINEAPET / "app" / "icon.png"

W, H = 1280, 720
BG = (13, 15, 19)
PANEL = (24, 28, 35)
PANEL2 = (32, 37, 47)
LINE = (58, 66, 82)
TXT = (240, 242, 245)
MUTED = (150, 157, 170)
DIM = (120, 127, 140)
GREEN = (46, 204, 113)
YELLOW = (243, 156, 18)
RED = (231, 76, 60)
BLUE = (52, 152, 219)
PURPLE = (155, 89, 182)
MINT = (90, 220, 190)
GOLD = (250, 200, 70)

_fc: dict = {}


def f(size, bold=False):
    key = (size, bold)
    if key not in _fc:
        _fc[key] = ImageFont.truetype(
            "C:/Windows/Fonts/msyhbd.ttc" if bold else "C:/Windows/Fonts/msyh.ttc", size)
    return _fc[key]


def new_slide():
    img = Image.new("RGB", (W, H), BG)
    return img, ImageDraw.Draw(img)


def text_w(d, s, ft):
    return d.textlength(s, font=ft)


def _tokens(s):
    out, buf = [], ""
    for ch in s:
        if ch.isascii() and (ch.isalnum() or ch in "./+_-"):
            buf += ch
        else:
            if buf:
                out.append(buf)
                buf = ""
            out.append(ch)
    if buf:
        out.append(buf)
    return out


def wrap(d, s, ft, maxw):
    lines, cur = [], ""
    for tok in _tokens(s):
        if tok == "\n":
            lines.append(cur)
            cur = ""
            continue
        if text_w(d, cur + tok, ft) > maxw and cur:
            lines.append(cur.rstrip())
            cur = tok.lstrip()
        else:
            cur += tok
    if cur:
        lines.append(cur)
    return lines


def para(d, x, y, s, ft, fill, maxw, lh=None, anchor="la"):
    lh = lh or int(ft.size * 1.32)
    lines = wrap(d, s, ft, maxw)
    for i, ln in enumerate(lines):
        d.text((x, y + i * lh), ln, font=ft, fill=fill, anchor=anchor)
    return len(lines) * lh


def pill(d, x, y, label, size, fg, bg=None, outline=None, dot=None, padx=16, pady=7, bold=False):
    ft = f(size, bold)
    tw = text_w(d, label, ft)
    dh = size + 2 * pady + 4
    dw = int(tw + 2 * padx + (size * 0.75 + 8 if dot else 0))
    if bg is not None:
        d.rounded_rectangle((x, y, x + dw, y + dh), radius=dh // 2, fill=bg)
    if outline is not None:
        d.rounded_rectangle((x, y, x + dw, y + dh), radius=dh // 2, outline=outline, width=2)
    tx = x + padx
    if dot:
        r = size * 0.28
        cy = y + dh / 2
        d.ellipse((tx, cy - r, tx + 2 * r, cy + r), fill=dot)
        tx += int(size * 0.75 + 8)
    d.text((tx, y + dh / 2 - 1), label, font=ft, fill=fg, anchor="lm")
    return dw, dh


def chips_row(d, x, y, items, size=24, gap=14):
    """items: list of (label, fg, bg, outline, dot)"""
    cx = x
    for label, fg, bg, outline, dot in items:
        dw, dh = pill(d, cx, y, label, size, fg, bg, outline, dot)
        cx += dw + gap
    return cx


def paste_shot(canvas, path, x, y, w, radius=18, outline=(76, 84, 100), shadow=True):
    im = Image.open(path).convert("RGB")
    h = int(round(w * im.size[1] / im.size[0]))
    im = im.resize((w, h), Image.LANCZOS)
    mask = Image.new("L", (w, h), 0)
    ImageDraw.Draw(mask).rounded_rectangle((0, 0, w - 1, h - 1), radius=radius, fill=255)
    if shadow:
        pad = 40
        sh = Image.new("RGBA", (w + pad * 2, h + pad * 2), (0, 0, 0, 0))
        ImageDraw.Draw(sh).rounded_rectangle((pad, pad + 10, pad + w, pad + h + 10), radius=radius,
                                             fill=(0, 0, 0, 170))
        sh = sh.filter(ImageFilter.GaussianBlur(16))
        canvas.paste(sh, (x - pad, y - pad), sh)
    canvas.paste(im, (x, y), mask)
    ImageDraw.Draw(canvas).rounded_rectangle((x, y, x + w - 1, y + h - 1), radius=radius,
                                             outline=outline, width=2)
    return h


def brand(d):
    d.text((W - 64, 44), "松果灵宠 · PineaPet", font=f(22), fill=(110, 117, 130), anchor="ra")


def eyebrow(d, x, y, s, color):
    d.rounded_rectangle((x, y + 4, x + 8, y + 34), radius=4, fill=color)
    d.text((x + 22, y), s, font=f(28, True), fill=color)


def para_bullets(d, x, y, items, size=23, maxw=512, gap=12, lh=None):
    """items: list of (text, color). 每条 = 彩色圆点 + 自动换行段落；返回结束 y"""
    lh = lh or int(size * 1.32)
    ft = f(size)
    for text, col in items:
        d.ellipse((x, y + int(size * 0.42) - 5, x + 10, y + int(size * 0.42) + 5), fill=col)
        n = para(d, x + 22, y, text, ft, TXT, maxw - 22, lh)
        y += n + gap
    return y


def save(img, name):
    p = OUT / name
    img.save(p)
    return p


# ============================================================ 4 阶段进化：现场渲染
def render_evo_shots():
    sys.path.insert(0, str(PINEAPET / "app"))
    sys.path.insert(0, str(TOOLS))
    sys.path.insert(0, str(ROOT / "device_bridge"))
    import main as pet_main  # noqa: E402
    import preview_mock  # noqa: E402

    pet_main.M_IMG = preview_mock.MockImageModule
    pet_main.load_fonts()
    _ = pet_main.pal()

    base_pet = {
        "name": "果仔", "level": 1, "xp": 42, "xp_need": 60, "xp_ratio": 0.7,
        "satiety": 76, "mood": 88, "energy": 64, "affection": 71,
        "nuts": 35, "mood_face": "happy", "mood_label": "开心", "resting": False,
        "form": 1, "stage_name": "松果崽", "top_skill": "社交 Lv.2",
        "next_stage": {"level": 5, "name": "松果精灵"}, "unread": 0, "friend_count": 1,
        "skills": {
            "shell": {"label": "命令", "lv": 3}, "file": {"label": "文件", "lv": 2},
            "vision": {"label": "视觉", "lv": 1}, "voice": {"label": "语音", "lv": 2},
            "social": {"label": "社交", "lv": 4}, "gpio": {"label": "硬件", "lv": 1},
        },
        "badges": ["初次贴贴", "小试牛刀"], "memory_count": 6,
    }
    base_bridge = {"peers": ["10.145.25.2"], "link_online": True, "mode": "hub"}

    stages = [
        ("1", dict(level=1, form=1, stage_name="松果崽", xp=42, xp_need=60, xp_ratio=0.70, theme="spring_day",
                   next_stage={"level": 5, "name": "松果精灵"})),
        ("2", dict(level=5, form=2, stage_name="松果精灵", xp=36, xp_need=180, xp_ratio=0.20, theme="summer_day",
                   next_stage={"level": 10, "name": "松果守护灵"})),
        ("3", dict(level=10, form=3, stage_name="松果守护灵", xp=120, xp_need=330, xp_ratio=0.36,
                   theme="autumn_dusk", next_stage={"level": 20, "name": "万象松灵"})),
        ("4", dict(level=20, form=4, stage_name="万象松灵", xp=260, xp_need=630, xp_ratio=0.41,
                   theme="winter_night", next_stage=None)),
    ]
    out = []
    for key, st in stages:
        ui = pet_main.PetApp()
        pet = dict(base_pet)
        pet.update({k: v for k, v in st.items() if k != "theme"})
        pet["scene"] = {"theme_override": st["theme"]}
        ui.pet = pet
        ui.bridge = dict(base_bridge)
        ui.connected = True
        ui.ai_info = {"configured": True}
        ui.title = "松果灵宠"
        canvas = preview_mock.MockImageObj(640, 480)
        ui.render(canvas)
        p = OUT / f"evo_{key}.png"
        canvas.save(p)
        out.append(p)
    return out


def ensure_prev():
    if (PREV / "preview_1_normal.png").is_file():
        return
    cmd = [sys.executable, "-B", str(TOOLS / "render_preview.py"), str(PREV)]
    r = subprocess.run(cmd, cwd=str(ROOT), capture_output=True, text=True, encoding="utf-8", errors="replace")
    if r.returncode != 0:
        print(r.stdout[-2000:], r.stderr[-2000:])
        raise SystemExit(r.returncode)


# ============================================================ S0 封面
def s0():
    img, d = new_slide()
    glow = Image.new("RGB", (W, 320), BG)
    gd = ImageDraw.Draw(glow)
    for i in range(320):
        t = 1 - i / 320
        gd.line((0, i, W, i), fill=(int(BG[0] + 24 * t * t), int(BG[1] + 22 * t * t), int(BG[2] + 30 * t * t)))
    img.paste(glow, (0, 0))
    d = ImageDraw.Draw(img)

    side = 96
    ic = Image.open(ICON).convert("RGBA").resize((side, side), Image.LANCZOS)
    mask = Image.new("L", (side, side), 0)
    ImageDraw.Draw(mask).rounded_rectangle((0, 0, side - 1, side - 1), radius=22, fill=255)
    img.paste(ic, (72, 64), mask)
    ImageDraw.Draw(img).rounded_rectangle((72, 64, 72 + side - 1, 64 + side - 1), radius=22,
                                          outline=(80, 90, 110), width=2)

    d.text((72, 180), "松果灵宠", font=f(92, True), fill=TXT)
    para(d, 72, 326, "住在松果派 PineaCAM 里的桌面宠物 Agent", f(26), MUTED, 560, 34)
    d.text((72, 368), "PineaPet · 640×480 触摸屏 · MaixPy 4.12.6", font=f(22), fill=DIM)
    d.text((72, 418), "会成长 · 会干活 · 会自己生活", font=f(40, True), fill=MINT)

    chips_row(d, 72, 500, [
        ("宠物即 Agent", TXT, PANEL2, LINE, GREEN),
        ("18 项工具", TXT, PANEL2, LINE, BLUE),
        ("4 阶段进化", TXT, PANEL2, LINE, PURPLE),
    ], size=24, gap=12)
    chips_row(d, 72, 558, [
        ("跨板社交", TXT, PANEL2, LINE, YELLOW),
        ("主动生活", TXT, PANEL2, LINE, MINT),
        ("定时任务", TXT, PANEL2, LINE, GOLD),
    ], size=24, gap=12)

    d.text((72, 652), "松果派 PineaCAM（MaixCAM2）· 独立开发者 刘平", font=f(22), fill=DIM)

    h = paste_shot(img, LIVE / "p8_01_home.jpg", 660, 146, 560)
    d = ImageDraw.Draw(img)
    d.text((660, 146 + h + 14), "板 A 实屏 · v3.5.1 · 墩墩 Lv.15 松果守护灵", font=f(22), fill=MUTED)
    return save(img, "s0.png")


# ============================================================ S1 它是什么
def s1():
    img, d = new_slide()
    eyebrow(d, 72, 54, "它是什么 · 宠物即 Agent", YELLOW)
    brand(d)
    d.text((72, 100), "不是桌宠皮肤，是常驻后台的 Agent", font=f(46, True), fill=TXT)

    h = paste_shot(img, PREV / "preview_1_normal.png", 64, 190, 600)
    d = ImageDraw.Draw(img)
    d.text((64, 190 + h + 12), "3.5.1 首页渲染 · 612×340 舞台 + 悬浮照顾 Dock + 滑动分页", font=f(22), fill=MUTED)

    x, y = 704, 172
    items = [
        ("常驻后台，不会下线", "关掉界面回桌面，经验、四维、定时任务照常在后台走", GREEN),
        ("本机主人授权 root 权限", "shell / 文件 / 进程 / 系统 / LED / GPIO / 相机 / 识图 / 朗读", BLUE),
        ("18 项内建工具 + 自定义工具", "说一句话，多步规划并调用工具；没 Key 自动退回本地反射", PURPLE),
        ("危险操作先问你", "重启、删系统目录、装包先弹屏幕确认，模型自己批不了", RED),
    ]
    for title, desc, col in items:
        d.rounded_rectangle((x, y, x + 6, y + 72), radius=3, fill=col)
        d.text((x + 22, y - 2), title, font=f(29, True), fill=TXT)
        para(d, x + 22, y + 38, desc, f(22), MUTED, 490, 30)
        y += 104

    d.rounded_rectangle((x, 598, 1216, 692), radius=16, fill=PANEL, outline=LINE, width=2)
    para(d, x + 20, 612, "设计原则：本机主人完全授权；网络对端与模型自身，越不过确认、密钥和解绑红线。",
         f(22), MUTED, 464, 30)
    return save(img, "s1.png")


# ============================================================ S2 会成长
def s2(evo):
    img, d = new_slide()
    eyebrow(d, 72, 52, "会成长 · 4 阶段进化", GREEN)
    brand(d)
    d.text((72, 96), "从松果崽，一路养到万象松灵", font=f(46, True), fill=TXT)

    names = [("Lv.1 松果崽 · 春", GOLD), ("Lv.5 松果精灵 · 夏", PURPLE),
             ("Lv.10 松果守护灵 · 秋", MINT), ("Lv.20 万象松灵 · 冬", YELLOW)]
    for i, (p, (label, col)) in enumerate(zip(evo, names)):
        tx = 64 + (i % 2) * 288
        ty = 182 + (i // 2) * 240
        paste_shot(img, p, tx, ty, 272, radius=12, outline=(70, 78, 94))
        d = ImageDraw.Draw(img)
        d.text((tx + 4, ty + 204), label, font=f(23, True), fill=col)

    x = 704
    items = [
        ("四维状态：饱食 / 心情 / 精力 / 亲密，离线最长按 12 小时结算，保底 8 不会饿死", GREEN),
        ("6 项技能熟练度：命令 / 文件 / 视觉 / 语音 / 社交 / 硬件，用哪项哪项涨", BLUE),
        ("松果币 · 10 枚徽章 · 长期记忆（只对主人本人加载，对端读不到）", PURPLE),
        ("防刷级：每小时照顾类经验有窗口限幅，多聊天、多干活、多社交长得更快", YELLOW),
    ]
    y = para_bullets(d, x, 178, items, size=23, maxw=512, gap=16)

    h = paste_shot(img, PREV / "preview_19_sheet_dossier.png", x, 496, 232, radius=12)
    d = ImageDraw.Draw(img)
    d.text((x + 250, 512), "灵宠档案", font=f(24, True), fill=TXT)
    para(d, x + 250, 550, "四维、成长进度、\n6 项熟练度、徽章\n一屏看全（Lv.5 渲染）", f(21), MUTED, 262, 30)
    return save(img, "s2.png")


# ============================================================ S3 会自己生活
def s3():
    img, d = new_slide()
    eyebrow(d, 72, 54, "会自己生活 · 主动 + 沉淀", PURPLE)
    brand(d)
    d.text((72, 98), "不是写死台词：它自己决定下一刻做什么", font=f(44, True), fill=TXT)

    h = paste_shot(img, PREV / "preview_25_home_proactive_life.png", 64, 178, 592)
    d = ImageDraw.Draw(img)
    d.text((64, 178 + h + 10), "主动生活：气泡 + 表情 + 星光 / 爱心粒子，由后台引擎推送", font=f(22), fill=MUTED)

    x = 696
    items = [
        ("两级决策：本地规则按状态兜底 → 云端 LLM 低频自省（15 分钟 / 天最多 16 次 / 深夜静音）", PURPLE),
        ("6 种自主动作：look · stretch · stroll · hum · beg · miss", MINT),
        ("每日日记：跨天自动结算，LLM 第一人称重写，失败回退模板", YELLOW),
        ("成就 · 周报 · 导出：10 项成就 · 7 天成长周报 · 脱敏 JSON", BLUE),
    ]
    y = para_bullets(d, x, 174, items, size=23, maxw=512, gap=14)

    h1 = paste_shot(img, PREV / "preview_26_sheet_diary.png", 696, 486, 248, radius=12)
    h2 = paste_shot(img, PREV / "preview_28_sheet_report.png", 960, 486, 248, radius=12)
    d = ImageDraw.Draw(img)
    d.text((696, 486 + h1 + 8), "今日与我（日记）", font=f(20), fill=DIM)
    d.text((960, 486 + h2 + 8), "成长周报", font=f(20), fill=DIM)
    return save(img, "s3.png")


# ============================================================ S4 640×480 小屏
def s4():
    img, d = new_slide()
    eyebrow(d, 72, 54, "640×480 小屏 · 3.5 交互", BLUE)
    brand(d)
    d.text((72, 98), "去掉底栏，整块屏幕都是它的舞台", font=f(44, True), fill=TXT)

    h = paste_shot(img, LIVE / "p8_08_more_sheet.jpg", 64, 180, 600)
    d = ImageDraw.Draw(img)
    d.text((64, 180 + h + 10), "板 A 实屏 · 更多抽屉：AI 通话 / 设置 / 拍照 / 识图 / 社交…", font=f(21), fill=MUTED)

    x = 704
    y = 166
    d.text((x, y), "6 个页面，左右滑动切换", font=f(26, True), fill=TXT)
    y += 42
    names = ["陪伴", "对话", "画面", "工具", "定时", "设备"]
    cols = [MINT, BLUE, PURPLE, YELLOW, GREEN, GOLD]
    for i, (nm, col) in enumerate(zip(names, cols)):
        px = x + (i % 3) * 120
        py = y + (i // 3) * 56
        d.rounded_rectangle((px, py, px + 104, py + 42), radius=21, fill=PANEL2, outline=LINE, width=2)
        d.ellipse((px + 16, py + 16, px + 26, py + 26), fill=col)
        d.text((px + 34, py + 20), nm, font=f(24, True), fill=TXT, anchor="lm")
    y += 128

    items = [
        ("滑动 / 箭头 / 圆点切页，首尾不循环", MINT),
        ("四季舞台：春、夏、秋、冬 × 晨、昼、暮、夜", GREEN),
        ("喂食 / 玩耍 / 训练 / 睡觉收进悬浮 Dock", YELLOW),
        ("主按钮热区 46–54px；退出收进「更多」抽屉", BLUE),
    ]
    y = para_bullets(d, x, y, items, size=22, maxw=512, gap=8)

    d.text((704, 518), "对话页（左滑到达）", font=f(20), fill=DIM)
    d.text((944, 518), "实时画面 480×320", font=f(20), fill=DIM)
    paste_shot(img, LIVE / "p8_02_swipe_chat.jpg", 704, 546, 220, radius=12)
    paste_shot(img, LIVE / "p8_04_live.jpg", 944, 546, 220, radius=12)
    return save(img, "s4.png")


# ============================================================ S5 会干活
def s5():
    img, d = new_slide()
    eyebrow(d, 72, 54, "会干活 · Agent 能力与边界", BLUE)
    brand(d)
    d.text((72, 98), "说一句话就动手；危险的事，先问过你", font=f(44, True), fill=TXT)

    h = paste_shot(img, PREV / "preview_6_chat.png", 64, 184, 592)
    d = ImageDraw.Draw(img)
    d.text((64, 184 + h + 10), "对话页：「运行工具 查温度」→ 48200 ≈ 48.2℃", font=f(22), fill=TXT)
    d.text((64, 184 + h + 42), "界面渲染预览：真读 thermal_zone0，数值为演示数据", font=f(19), fill=DIM)

    x = 696
    items = [
        ("18 项内建工具：终端 / 文件 / 进程 / 系统 / GPIO / 相机 / 识图 / 朗读 / 定时", BLUE),
        ("真云评测：P0 19/19 命中，全量 28 条 23/24（95.8%）；不吹牛校验兜底", GREEN),
        ("隐私：识图先看原图、点确认才上传；拍照默认只存本机", YELLOW),
        ("HITL：高危先弹「确认执行 / 取消」，批准只来自屏幕实体按钮", RED),
    ]
    y = para_bullets(d, x, 174, items, size=23, maxw=512, gap=14)

    h1 = paste_shot(img, PREV / "preview_3_confirm_shell.png", 696, 486, 248, radius=12)
    h2 = paste_shot(img, PREV / "preview_4_privacy_preview.png", 960, 486, 248, radius=12)
    d = ImageDraw.Draw(img)
    d.text((696, 486 + h1 + 8), "高危操作确认（HITL）", font=f(20), fill=DIM)
    d.text((960, 486 + h2 + 8), "云端识图隐私确认", font=f(20), fill=DIM)
    return save(img, "s5.png")


# ============================================================ S6 跨板社交
def s6():
    img, d = new_slide()
    eyebrow(d, 72, 54, "跨板社交 · 设备桥", GREEN)
    brand(d)
    d.text((72, 98), "两块板，两只灵宠，互相串门", font=f(44, True), fill=TXT)

    h = paste_shot(img, PREV / "preview_17_sheet_social.png", 64, 182, 560)
    d = ImageDraw.Draw(img)
    d.text((64, 182 + h + 10), "串门社交抽屉：串门 / 一起玩 / 送松果礼 / 夸夸对端", font=f(22), fill=MUTED)

    h2 = paste_shot(img, PREV / "preview_10_bridge_ok.png", 668, 156, 420, radius=14)
    d = ImageDraw.Draw(img)
    d.text((668, 156 + h2 + 8), "设备桥页：6 个跨板动作 + 状态刷新", font=f(21), fill=MUTED)

    items = [
        ("HMAC 签名 /call + event_id 幂等，重试不重复加币", GREEN),
        ("可委派对端执行任务，对端默认只读白名单", BLUE),
        ("官方 O5 小松助手可经 localhost 工具照顾宠物", PURPLE),
    ]
    para_bullets(d, 668, 534, items, size=23, maxw=548, gap=12)
    return save(img, "s6.png")


# ============================================================ S7 定时 · 配置 · 可靠性
def s7():
    img, d = new_slide()
    eyebrow(d, 72, 54, "定时 · 配置 · 可靠性", YELLOW)
    brand(d)
    d.text((72, 98), "扫码配 Key，到点干活，崩了 3 秒自己回来", font=f(44, True), fill=TXT)

    shots = [
        (LIVE / "p8_06_sched.jpg", "板 A 实屏 · 定时巡检「上次 10:07 成功」"),
        (PREV / "preview_21_sheet_ai_pair.png", "扫码配对 AI Key · 一次性码 5 分钟有效"),
        (PREV / "preview_29_ai_probe_result.png", "AI 设置已连接 · 全链路自检"),
    ]
    for i, (p, cap) in enumerate(shots):
        sx = 64 + i * 396
        h = paste_shot(img, p, sx, 168, 360, radius=14)
        d = ImageDraw.Draw(img)
        d.text((sx, 168 + h + 8), cap, font=f(21), fill=MUTED)

    col1 = [
        ("扫码配对：手机 / 电脑扫码填 Key，真实请求测试通过才保存；Key 仅存本机（0600）", YELLOW),
        ("定时任务：once / daily / interval 最多 20 条，到点云端 Agent 带工具执行并留痕", BLUE),
    ]
    col2 = [
        ("可靠性：开机自启（S92dbridge）+ 崩溃 3 秒拉起；残留 busy 自动接管", GREEN),
        ("真机验证：v3.5.1 板 A 实屏验收 13/13；后台 / 宠物引擎测试 96 项通过", MINT),
    ]
    para_bullets(d, 64, 494, col1, size=22, maxw=560, gap=14)
    para_bullets(d, 660, 494, col2, size=22, maxw=556, gap=14)
    return save(img, "s7.png")


# ============================================================ S8 结尾
def s8():
    img, d = new_slide()
    side = 88
    ic = Image.open(ICON).convert("RGBA").resize((side, side), Image.LANCZOS)
    mask = Image.new("L", (side, side), 0)
    ImageDraw.Draw(mask).rounded_rectangle((0, 0, side - 1, side - 1), radius=20, fill=255)
    img.paste(ic, ((W - side) // 2, 90), mask)
    ImageDraw.Draw(img).rounded_rectangle(((W - side) // 2, 90, (W + side) // 2 - 1, 90 + side - 1), radius=20,
                                          outline=(80, 90, 110), width=2)
    d = ImageDraw.Draw(img)

    d.text((W // 2, 196), "松果灵宠 PineaPet", font=f(70, True), fill=TXT, anchor="ma")
    d.text((W // 2, 288), "住在松果派 PineaCAM 里，会成长、会干活、会自己生活的桌面宠物 Agent",
           font=f(28), fill=MUTED, anchor="ma")

    cols = [
        ("会成长", GREEN, ["4 阶段进化 · 四维状态", "6 项技能 · 10 枚徽章"]),
        ("会干活", BLUE, ["18 项本机工具 · HITL 确认", "真云评测 95.8% 命中"]),
        ("会生活", PURPLE, ["主动自省 · 每日日记", "成长周报 · 跨板社交"]),
    ]
    bw, gap = 360, 24
    x = (W - (bw * 3 + gap * 2)) // 2
    for name, col, lines in cols:
        d.rounded_rectangle((x, 368, x + bw, 566), radius=20, fill=PANEL, outline=LINE, width=2)
        d.rounded_rectangle((x, 368, x + bw, 376), radius=4, fill=col)
        d.text((x + 28, 396), name, font=f(34, True), fill=col)
        yy = 456
        for ln in lines:
            d.text((x + 28, yy), ln, font=f(24), fill=TXT)
            yy += 40
        x += bw + gap

    d.text((W // 2, 606), "松果灵宠 3.5.1 · 松果派 PineaCAM（MaixCAM2）· MaixPy 4.12.6", font=f(26), fill=TXT, anchor="ma")
    d.text((W // 2, 654), "独立开发者 刘平 · 演示视频 1280×720 · 旁白 + 界面演示", font=f(23), fill=DIM, anchor="ma")
    return save(img, "s8.png")


def main():
    ensure_prev()
    evo = render_evo_shots()
    paths = [s0(), s1(), s2(evo), s3(), s4(), s5(), s6(), s7(), s8()]
    sheet = Image.new("RGB", (3 * 640, 3 * 360), (0, 0, 0))
    for i, p in enumerate(paths):
        im = Image.open(p).resize((640, 360), Image.LANCZOS)
        sheet.paste(im, ((i % 3) * 640, (i // 3) * 360))
    sheet.save(OUT / "contact.png")
    Image.open(paths[0]).convert("RGB").save(POSTER, quality=92)
    print("slides:", len(paths), "->", OUT)
    print("poster:", POSTER)


if __name__ == "__main__":
    main()