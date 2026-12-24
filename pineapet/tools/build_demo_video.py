# -*- coding: utf-8 -*-
"""把 9 张分镜 + 8 段旁白 + BGM 合成「松果灵宠」演示视频 → pineapet/docs/demo.mp4（1280×720 / 30fps）。

前置：
  * 分镜：python -B pineapet/tools/make_demo_slides.py（输出到 .maixpy/pineapet_demo/slides/）
  * 旁白：.maixpy/pineapet_demo/audio/vo1..vo8.wav（45dB 静音裁剪后的 WAV）
  * 配乐：.maixpy/pineapet_demo/audio/bgm.m4a

用法：python -B pineapet/tools/build_demo_video.py [--out 路径]
"""
from __future__ import annotations

import argparse
import os
import subprocess
import sys
import wave
from pathlib import Path

TOOLS = Path(__file__).resolve().parent
PINEAPET = TOOLS.parent
ROOT = PINEAPET.parent
WORK = ROOT / ".maixpy" / "pineapet_demo"
SLIDES = WORK / "slides"
AUDIO = WORK / "audio"
OUT_DEFAULT = PINEAPET / "docs" / "demo.mp4"
POSTER = PINEAPET / "docs" / "poster.jpg"


def wav_dur(p):
    with wave.open(str(p), "rb") as w:
        return w.getnframes() / w.getframerate()


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default=str(OUT_DEFAULT))
    args = ap.parse_args()
    out = args.out
    os.makedirs(os.path.dirname(out), exist_ok=True)

    if not (SLIDES / "s8.png").is_file():
        print("slides missing -> run make_demo_slides.py first")
        sys.exit(2)
    dur = [wav_dur(AUDIO / f"vo{i}.wav") for i in range(1, 9)]
    D = [4.6] + [d + 1.0 for d in dur[:7]] + [dur[7] + 2.4]
    S = [sum(D[:i]) for i in range(9)]
    T = sum(D)
    T_FADE = 0.4
    print("voice:", [round(d, 2) for d in dur])
    print("slide durations:", [round(d, 2) for d in D], "total:", round(T, 2))

    cmd = ["ffmpeg", "-y", "-hide_banner", "-loglevel", "warning"]
    # video inputs 0..8
    for i in range(9):
        L = D[i] + (T_FADE if i < 8 else 0.0)
        cmd += ["-loop", "1", "-framerate", "30", "-t", f"{L:.3f}", "-i", str(SLIDES / f"s{i}.png")]
    # audio inputs 9..16 (vo1..vo8), 17 (bgm)
    for i in range(1, 9):
        cmd += ["-i", str(AUDIO / f"vo{i}.wav")]
    cmd += ["-i", str(AUDIO / "bgm.m4a")]

    fc = []
    for i in range(9):
        chain = f"[{i}:v]fps=30,format=yuv420p,settb=AVTB"
        if i == 0:
            chain += ",fade=t=in:st=0:d=0.5"
        fc.append(chain + f"[v{i}]")
    cur = "v0"
    for k in range(1, 9):
        nxt = f"x{k}"
        fc.append(f"[{cur}][v{k}]xfade=transition=fade:duration={T_FADE}:offset={S[k]:.3f}[{nxt}]")
        cur = nxt
    fc.append(f"[{cur}]fade=t=out:st={T - 0.9:.3f}:d=0.9[vout]")

    for i in range(1, 9):
        ms = int(round((S[i] + 0.55) * 1000))
        fc.append(f"[{8 + i}:a]aresample=44100,aformat=channel_layouts=stereo,adelay={ms}:all=1[a{i}]")
    fc.append("".join(f"[a{i}]" for i in range(1, 9)) + "amix=inputs=8:normalize=0:duration=longest[narr]")
    fc.append(f"[narr]apad=whole_dur={T:.3f},atrim=0:{T:.3f}[narrT]")
    fc.append(f"[17:a]aresample=44100,aformat=channel_layouts=stereo,atrim=0:{T:.3f},volume=0.28,"
              f"afade=t=in:st=0:d=1.5,afade=t=out:st={T - 3.5:.3f}:d=3.5[bgm]")
    fc.append("[narrT][bgm]amix=inputs=2:normalize=0:duration=longest,atrim=0:" + f"{T:.3f}" +
              f",afade=t=out:st={T - 0.9:.3f}:d=0.9,alimiter=limit=0.891:level=disabled[aout]")

    cmd += ["-filter_complex", ";".join(fc), "-map", "[vout]", "-map", "[aout]",
            "-t", f"{T:.3f}", "-r", "30", "-c:v", "libx264", "-preset", "medium", "-crf", "21",
            "-pix_fmt", "yuv420p", "-profile:v", "high", "-level", "4.0",
            "-c:a", "aac", "-b:a", "160k", "-ar", "44100", "-ac", "2",
            "-movflags", "+faststart", "-metadata", "title=松果灵宠 · PineaPet",
            "-metadata", "artist=刘平", out]
    print("running ffmpeg ...")
    r = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace")
    if r.returncode != 0:
        print(r.stderr[-4000:])
        sys.exit(r.returncode)
    if r.stderr.strip():
        print("ffmpeg notes:", r.stderr.strip()[-1500:])
    from PIL import Image
    Image.open(SLIDES / "s0.png").convert("RGB").save(POSTER, quality=92)
    print("done:", out, os.path.getsize(out), "bytes; poster:", os.path.getsize(POSTER))


if __name__ == "__main__":
    main()