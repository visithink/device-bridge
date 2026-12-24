"""宠物 Agent 的板端能力实现：shell、文件、进程、系统、GPIO/PWM、摄像头、应用、TTS。

- MaixPy 相关模块仅在真机调用时惰性加载；电脑端自动返回明确标注 simulated=True 的结果；
- 摄像头先确认没有其他进程占用 busy，拍完立即 cam.close()；
- 语音合成沿用已在该真机验证过的规则：VoxCPM2 SSE 收齐到 speech.audio.done，解析流式 WAV
  （长度字段 0xFFFFFFFF），取出 16bit PCM 交给前台 UI 用 aplay 播放（后台守护进程不直接抢喇叭）。
"""
from __future__ import annotations

import base64
import contextlib
import hashlib
import json
import os
import re
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

from .common import BridgeError
from .pet_policy import classify_read_path, redact_text, should_confirm_fs_delete
from .tools import (
    _busy_claim,
    _maix_available,
    _maix_module,
    _read_ai_key,
    _simulate,
    _tool_led_set,
    _tool_sys_info,
)

BUSY_PATH = Path("/maixapp/modelbest/run/busy")
_hw_lock = threading.RLock()
_cam_lock = threading.Lock()
_gpio_cache: dict[tuple[str, str], Any] = {}
_pwm_cache: dict[tuple[int, int], Any] = {}
_sim_gpio: dict[str, int] = {}
_sim_pwm: dict[str, dict[str, Any]] = {}

# MaixCAM2 上 A21/A22 被 Maix Comm Protocol 用作 UART4 收发（真机日志实测）
RESERVED_UART_PINS = {"A21", "A22", "GPIOA21", "GPIOA22"}


def is_simulated() -> bool:
    return _simulate() or not _maix_available()


def _root_dir() -> Path:
    if os.name != "nt" and Path("/root").is_dir():
        return Path("/root/devicebridge/pet")
    return Path(tempfile.gettempdir()) / "dbridge_pet_runtime"


def _audio_dir() -> Path:
    if os.name != "nt":
        return Path("/tmp/pineapet_audio")
    return Path(tempfile.gettempdir()) / "pineapet_audio"


# ---------------------------------------------------------------------------
# Shell / 文件 / 进程 / 系统
# ---------------------------------------------------------------------------
def shell_exec(command: str, timeout_s: float = 15.0, cwd: str | None = None) -> dict[str, Any]:
    timeout_s = max(1.0, min(float(timeout_s or 15.0), 60.0))
    started = time.monotonic()
    popen_kw: dict[str, Any] = {
        "shell": True,
        "stdout": subprocess.PIPE,
        "stderr": subprocess.PIPE,
        "stdin": subprocess.DEVNULL,
    }
    if os.name != "nt":
        popen_kw["start_new_session"] = True
    if cwd:
        if not Path(cwd).is_dir():
            raise BridgeError("invalid_args", f"工作目录不存在：{cwd}")
        popen_kw["cwd"] = cwd
    try:
        proc = subprocess.Popen(command, **popen_kw)
    except OSError as exc:
        raise BridgeError("tool_error", f"无法启动 shell：{type(exc).__name__}: {exc}") from None
    timed_out = False
    try:
        out_b, err_b = proc.communicate(timeout=timeout_s)
    except subprocess.TimeoutExpired:
        timed_out = True
        with contextlib.suppress(Exception):
            if os.name != "nt":
                os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
            else:
                proc.kill()
        out_b, err_b = proc.communicate(timeout=5)
    elapsed_ms = round((time.monotonic() - started) * 1000.0, 1)
    raw_out, raw_err = out_b or b"", err_b or b""
    max_chars = 6000
    stdout = raw_out.decode("utf-8", "replace")[:max_chars]
    stderr = raw_err.decode("utf-8", "replace")[:max_chars]
    return {
        "exit_code": -9 if timed_out else int(proc.returncode or 0),
        "timed_out": timed_out,
        "stdout": stdout,
        "stderr": stderr,
        "truncated": len(raw_out) > max_chars or len(raw_err) > max_chars,
        "duration_ms": elapsed_ms,
        "simulated": False,
    }


def _redact_json_fields(value: Any) -> Any:
    sensitive = {
        "token", "api_key", "apikey", "api_key_file_value", "password", "passwd",
        "secret", "sig", "signature", "authorization", "access_token", "refresh_token", "private_key",
    }
    if isinstance(value, dict):
        out = {}
        for k, v in value.items():
            if str(k).lower() in sensitive:
                out[k] = "***" if v else v
            else:
                out[k] = _redact_json_fields(v)
        return out
    if isinstance(value, list):
        return [_redact_json_fields(v) for v in value]
    return value


def fs_op(op: str, path: str, content: str = "", max_bytes: int = 8192, recursive: bool = False, approved: bool = False) -> dict[str, Any]:
    op = str(op or "").strip().lower()
    p = Path(str(path or "")).expanduser()
    if not str(path or "").strip():
        raise BridgeError("invalid_args", "path 不能为空")

    if op == "read":
        mode, reason = classify_read_path(str(p))
        if mode == "secret_block":
            return {
                "path": str(p),
                "redacted": True,
                "reason": reason + "（这是宠物的安全底线：模型上下文不装私钥/口令原文）",
            }
        if not p.exists():
            raise BridgeError("invalid_args", f"文件不存在：{p}")
        if p.is_dir():
            raise BridgeError("invalid_args", f"目标是目录而非文件：{p}，请改用 op=list")
        max_bytes = max(256, min(int(max_bytes or 8192), 32768))
        raw = p.read_bytes()
        if mode == "redact_json":
            try:
                parsed = json.loads(raw.decode("utf-8"))
                safe = redact_text(json.dumps(_redact_json_fields(parsed), ensure_ascii=False, indent=2))
            except ValueError:
                safe = redact_text(raw.decode("utf-8", "replace"))
            return {"path": str(p), "text": safe[:max_bytes], "bytes": len(raw), "redacted_fields": True, "truncated": len(safe) > max_bytes}
        text = redact_text(raw[:max_bytes].decode("utf-8", "replace"))
        return {"path": str(p), "text": text, "bytes": len(raw), "truncated": len(raw) > max_bytes}

    if op in ("write", "append"):
        # 不把私钥/鉴权配置内容经模型参数落地（密钥请用终端 set-key 安全输入）
        if classify_read_path(str(p))[0] == "secret_block" or p.name.lower() == "agent.json":
            raise BridgeError("forbidden", f"密钥或鉴权配置文件（{p.name}）不允许通过模型参数写入，请用电脑终端安全命令设置。")
        text = str(content or "")
        if len(text.encode("utf-8")) > 65536:
            raise BridgeError("invalid_args", "单次写入内容不能超过 64KB，请分多次 append。")
        p.parent.mkdir(parents=True, exist_ok=True)
        data = text.encode("utf-8")
        if op == "append":
            with p.open("ab") as fh:
                fh.write(data)
        else:
            tmp = p.with_name(f".{p.name}.{os.getpid()}.wtmp")
            tmp.write_bytes(data)
            os.replace(tmp, p)
        return {"path": str(p), "written_bytes": len(data), "op": op}

    if op == "list":
        if not p.is_dir():
            raise BridgeError("invalid_args", f"目录不存在：{p}")
        entries = []
        items = sorted(p.iterdir(), key=lambda x: (not x.is_dir(), x.name.lower()))
        for item in items[:150]:
            try:
                st = item.lstat()
                entries.append({"name": item.name, "dir": item.is_dir() and not item.is_symlink(), "size": st.st_size})
            except OSError:
                continue
        return {"path": str(p), "entries": entries, "count": len(entries), "truncated": len(items) > 150}

    if op == "mkdir":
        p.mkdir(parents=True, exist_ok=True)
        return {"path": str(p), "created": True}

    if op == "stat":
        try:
            st = p.lstat()
        except FileNotFoundError:
            # 查不存在的路径要返回结构化「不存在」，不能抛裸 FileNotFoundError（真云 #31 暴露）
            return {"path": str(p), "exists": False, "size": 0, "is_dir": False, "is_symlink": False}
        return {
            "path": str(p),
            "exists": True,
            "size": st.st_size,
            "is_dir": p.is_dir() and not p.is_symlink(),
            "is_symlink": p.is_symlink(),
            "mtime": round(st.st_mtime, 3),
            "mode": oct(st.st_mode & 0o777),
        }

    if op == "delete":
        verdict, rule, summary = should_confirm_fs_delete(str(p))
        if verdict == "deny":
            raise BridgeError("forbidden", summary)
        if verdict == "confirm" and not approved:
            raise BridgeError("needs_confirmation", f"删除前需主人在屏幕上确认：{summary}")
        if not p.exists() and not p.is_symlink():
            return {"path": str(p), "deleted": False, "note": "目标原本就不存在"}
        if p.is_symlink() or not p.is_dir():
            p.unlink()
        elif recursive:
            shutil.rmtree(p)
        else:
            try:
                p.rmdir()
            except OSError:
                raise BridgeError("fs_not_empty", f"目录「{p}」不是空目录；如需连同里面文件一起删除，请带 recursive=true（仍需主人在屏幕上确认）。") from None
        return {"path": str(p), "deleted": True}

    raise BridgeError("invalid_args", f"不支持的文件操作：{op}（可用 read/write/append/list/mkdir/stat/delete）")


def process_op(op: str, pid: int | None = None, signal_name: str = "SIGTERM", name_filter: str = "", limit: int = 50) -> dict[str, Any]:
    op = str(op or "").strip().lower()
    if op == "list":
        limit = max(1, min(int(limit or 50), 150))
        nf = str(name_filter or "").lower()
        procs: list[dict[str, Any]] = []
        proc_root = Path("/proc")
        if proc_root.is_dir() and os.name != "nt":
            for entry in proc_root.iterdir():
                if not entry.name.isdigit():
                    continue
                try:
                    p = int(entry.name)
                    comm = (entry / "comm").read_text(encoding="utf-8", errors="replace").strip()
                    cmdline = (entry / "cmdline").read_bytes().replace(b"\x00", b" ").decode("utf-8", "replace").strip()
                    label = cmdline or comm
                    if nf and nf not in label.lower() and nf not in comm.lower():
                        continue
                    procs.append({"pid": p, "comm": comm[:32], "cmd": label[:140]})
                except (OSError, ValueError):
                    continue
        else:
            try:
                out = subprocess.run(["ps", "-eo", "pid,args"], capture_output=True, timeout=5).stdout.decode("utf-8", "replace")
                for line in out.splitlines()[1:]:
                    line = line.strip()
                    if not line or " " not in line:
                        continue
                    p_s, cmd = line.split(None, 1)
                    if p_s.isdigit() and (not nf or nf in cmd.lower()):
                        procs.append({"pid": int(p_s), "comm": cmd[:32], "cmd": cmd[:140]})
            except (OSError, subprocess.SubprocessError):
                procs = [{"pid": os.getpid(), "comm": "python", "cmd": "python pet_agent (simulated)"}]
        procs.sort(key=lambda x: x["pid"])
        return {"count": min(len(procs), limit), "truncated": len(procs) > limit, "processes": procs[:limit]}

    if op == "kill":
        target = int(pid or 0)
        if target <= 1 or target in (os.getpid(), os.getppid()):
            raise BridgeError("forbidden", f"拒绝结束 PID {target}（init / 当前 Agent 自身或其父进程），否则宠物或远程连接会一起消失。")
        allowed_signals = {"SIGTERM", "SIGKILL", "SIGINT", "SIGHUP", "SIGSTOP", "SIGCONT"}
        sig_name = str(signal_name or "SIGTERM").upper()
        if sig_name not in allowed_signals or not hasattr(signal, sig_name):
            raise BridgeError("invalid_args", f"不支持的信号：{sig_name}")
        try:
            os.kill(target, getattr(signal, sig_name))
        except ProcessLookupError:
            return {"pid": target, "signal": sig_name, "sent": False, "note": "进程已退出"}
        except PermissionError as exc:
            raise BridgeError("tool_error", f"无权限结束 PID {target}：{exc}") from None
        except OSError as exc:
            raise BridgeError("tool_error", f"结束进程 PID {target} 失败：{exc.strerror or exc}") from None
        return {"pid": target, "signal": sig_name, "sent": True}

    raise BridgeError("invalid_args", f"不支持的进程操作：{op}（可用 list/kill）")


def sys_status() -> dict[str, Any]:
    info = dict(_tool_sys_info({}, None))
    try:
        usage = shutil.disk_usage("/")
        info["disk_total_mb"] = round(usage.total / 1024.0 / 1024.0, 1)
        info["disk_free_mb"] = round(usage.free / 1024.0 / 1024.0, 1)
        info["disk_used_pct"] = round(usage.used * 100.0 / max(1, usage.total), 1)
    except OSError:
        pass
    ips: list[str] = []
    try:
        for item in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            ip = item[4][0]
            if not ip.startswith("127.") and ip not in ips:
                ips.append(ip)
    except OSError:
        pass
    if not ips:
        with contextlib.suppress(OSError):
            s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            try:
                s.connect(("10.255.255.255", 1))
                ip = s.getsockname()[0]
                if ip and not ip.startswith("127."):
                    ips.append(ip)
            finally:
                s.close()
    info["ip_addresses"] = ips[:6]
    return info


# ---------------------------------------------------------------------------
# LED / GPIO / PWM
# ---------------------------------------------------------------------------
def led_control(on: bool | None = None, blink: int = 0) -> dict[str, Any]:
    if blink and int(blink) > 0:
        count = max(1, min(int(blink), 10))

        def _blink() -> None:
            for _ in range(count):
                _tool_led_set({"on": True}, None)
                time.sleep(0.16)
                _tool_led_set({"on": False}, None)
                time.sleep(0.14)

        threading.Thread(target=_blink, name="pet-led-blink", daemon=True).start()
        return {"blinking": count, "device_id": None, "note": f"补光灯闪烁 {count} 次"}
    state = bool(on)
    res = _tool_led_set({"on": state}, None)
    return {"on": state, "simulated": bool(res.get("simulated", is_simulated()))}


def _normalize_pin(pin: str) -> tuple[str, str]:
    p = str(pin or "").strip().upper()
    if not p:
        raise BridgeError("invalid_args", "pin 不能为空，例如 A6、B25、GPIOB25")
    if p.startswith("GPIO"):
        pin_name = p[4:]
        gpio_name = p
    else:
        pin_name = p
        gpio_name = "GPIO" + p
    if not re.fullmatch(r"[A-Z]+\d+", pin_name):
        raise BridgeError("invalid_args", f"引脚名称格式不对：{pin}（应为类似 A6、B25）")
    return pin_name, gpio_name


def gpio_op(op: str, pin: str, value: int | None = None, duty: float | None = None, freq: int | None = None, pwm_id: int | None = None, approved: bool = False) -> dict[str, Any]:
    pin_name, gpio_name = _normalize_pin(pin)
    op = str(op or "write").strip().lower()

    if pin_name in RESERVED_UART_PINS and not approved:
        raise BridgeError(
            "needs_confirmation",
            f"{pin_name} 默认被 Maix Comm Protocol 用作 UART4 通信，直接改作 GPIO/PWM 可能影响板间/串口通信；如确认接线，请主人在屏幕上确认。",
        )

    if is_simulated():
        if op == "write":
            v = 1 if int(value or 0) else 0
            _sim_gpio[pin_name] = v
            return {"pin": pin_name, "op": op, "value": v, "simulated": True}
        if op == "read":
            v = _sim_gpio.get(pin_name, 0)
            return {"pin": pin_name, "op": op, "value": v, "simulated": True}
        if op == "pwm":
            d = max(0.0, min(100.0, float(duty if duty is not None else 50.0)))
            f = int(freq or 50)
            _sim_pwm[pin_name] = {"duty": d, "freq": f}
            return {"pin": pin_name, "pwm_id": pwm_id, "duty": d, "freq": f, "simulated": True}
        raise BridgeError("invalid_args", f"不支持的 GPIO 操作：{op}")

    try:  # pragma: no cover - 仅真机
        with _hw_lock:
            pinmap = _maix_module("maix.pinmap")
            if op in ("write", "read"):
                gpio = _maix_module("maix.gpio")
                mode_name = "OUT" if op == "write" else "IN"
                mode = getattr(gpio.Mode, mode_name)
                pinmap.set_pin_function(pin_name, gpio_name)
                key = (gpio_name, mode_name)
                handle = _gpio_cache.get(key)
                if handle is None:
                    handle = gpio.GPIO(gpio_name, mode)
                    _gpio_cache[key] = handle
                if op == "write":
                    v = 1 if int(value or 0) else 0
                    handle.value(v)
                    return {"pin": pin_name, "gpio": gpio_name, "value": handle.value(), "simulated": False}
                return {"pin": pin_name, "gpio": gpio_name, "value": handle.value(), "simulated": False}
            if op == "pwm":
                pwm_mod = _maix_module("maix.pwm")
                pid_num = int(pwm_id if pwm_id is not None else (6 if pin_name == "B25" else -1))
                if pid_num < 0:
                    raise BridgeError("invalid_args", f"未知引脚 {pin_name} 对应的 PWM 编号，请显式传入 pwm_id（例如 B25 用 pwm_id=6）")
                d = max(0.0, min(100.0, float(duty if duty is not None else 50.0)))
                f = max(1, min(1000000, int(freq or 50)))
                pinmap.set_pin_function(pin_name, f"PWM{pid_num}")
                pkey = (pid_num, f)
                out = _pwm_cache.get(pkey)
                if out is None:
                    out = pwm_mod.PWM(pid_num, freq=f, duty=d, enable=True)
                    _pwm_cache[pkey] = out
                else:
                    out.duty(d)
                return {"pin": pin_name, "pwm_id": pid_num, "duty": d, "freq": f, "simulated": False}
            raise BridgeError("invalid_args", f"不支持的 GPIO 操作：{op}")
    except BridgeError:
        raise
    except Exception as exc:
        raise BridgeError("tool_error", f"GPIO/PWM 操作失败：{type(exc).__name__}: {exc}") from None


# ---------------------------------------------------------------------------
# 摄像头（本地拍摄，不自动上传）/ 应用列表
# ---------------------------------------------------------------------------
def _busy_conflict(requester_pid: int | None) -> None:
    if not BUSY_PATH.is_file():
        return
    try:
        owner_pid = int(BUSY_PATH.read_text(encoding="utf-8").strip() or "0")
    except (OSError, ValueError):
        return
    if owner_pid <= 0 or owner_pid == os.getpid() or owner_pid == int(requester_pid or -1):
        return
    alive = True
    if os.name != "nt":
        alive = Path(f"/proc/{owner_pid}").exists()
    if alive:
        raise BridgeError("busy", f"摄像头正被其他应用占用（PID {owner_pid}），请先退出占用应用再让宠物拍照。")


def capture_photo(width: int = 320, quality: int = 75, requester_pid: int | None = None, warmup_s: float = 1.5) -> dict[str, Any]:
    width = max(80, min(int(width or 320), 1280))
    quality = max(30, min(int(quality or 75), 95))
    warmup_s = max(1.0, min(float(warmup_s or 1.5), 3.0))
    height = width * 3 // 4
    _busy_conflict(requester_pid)
    out_dir = _root_dir() / "captures"
    out_dir.mkdir(parents=True, exist_ok=True)
    stamp = int(time.time() * 1000)
    path = out_dir / f"photo-{stamp}.jpg"

    if is_simulated():
        from .tools import _SIM_JPEG

        path.write_bytes(_SIM_JPEG)
        # 同时保存一张真正的 640x480 PNG 模拟预览，供本地预览渲染器展示
        return {
            "path": str(path),
            "width": 1,
            "height": 1,
            "requested_width": width,
            "bytes": len(_SIM_JPEG),
            "sha256": hashlib.sha256(_SIM_JPEG).hexdigest(),
            "mime": "image/jpeg",
            "simulated": True,
            "uploaded": False,
            "note": "照片仅保存在本机，未上传任何云端。",
        }

    # 真机采集放到独立短生命周期子进程中执行（绝不中途切换 ai_isp，实测两种 ai_isp 模式下均可用），
    # 避免 MaixPy Camera 的 C++ ISP/VENC 全局线程在非主线程异常时死锁常驻 Agent。
    # 对偶发的 VIN/CSI 初始化竞态（如 vi init failed）在全新子进程里自动重试最多 1 次。
    if not _cam_lock.acquire(blocking=False):
        raise BridgeError("busy", "上一次拍照还在处理中，请稍等一两秒再拍～")
    try:
        for attempt in (1, 2):
            try:
                jpg_info = _capture_photo_subprocess(width, height, quality, warmup_s, path)
                break
            except BridgeError as exc:
                msg = str(getattr(exc, "message", "") or exc)
                transient = exc.code == "camera_error" and bool(re.search(r"(vi init failed|VIN|v4l2|Busy|busy)", msg))
                if attempt == 2 or not transient:
                    raise
                time.sleep(1.5)
    finally:
        _cam_lock.release()

    info = {
        "path": str(path),
        "width": jpg_info["width"],
        "height": jpg_info["height"],
        "bytes": jpg_info["bytes"],
        "sha256": jpg_info["sha256"],
        "mime": "image/jpeg",
        "simulated": False,
        "uploaded": False,
        "note": "照片仅保存在本机；是否发给云端识别由主人在屏幕上确认。",
    }
    return info


_CAM_CHILD_SRC = r'''
import contextlib, hashlib, json, sys, time

def main():
    out_path, width_s, quality_s, warm_s = sys.argv[1:5]
    width, quality, warmup_s = int(width_s), int(quality_s), float(warm_s)
    height = width * 3 // 4
    # 保持当前系统 ai_isp 配置不变（运行中途拨动 ai_isp 会导致 engine init failed）：
    # 实测 ai_isp="0"（语音占用态）与 "1" 下均可在独立子进程正常采集。
    # 板子仅约 450MB RAM，长时间运行后物理页碎片会让 VIN 的 64KB 连续内存分配失败（vi init failed）；
    # 采集前回收干净页缓存并做一次内存规整（约 0.3s，可用内存不减少），异常全部忽略。
    for _sysctl_p, _sysctl_v in (("/proc/sys/vm/drop_caches", "3\n"), ("/proc/sys/vm/compact_memory", "1\n")):
        with contextlib.suppress(Exception):
            with open(_sysctl_p, "w") as _fh:
                _fh.write(_sysctl_v)
    from maix import camera, image
    try:
        frame = None
        cam = None
        try:
            cam = camera.Camera(640, 480, image.Format.FMT_RGB888)
            started = time.monotonic()
            ready_after = started + warmup_s
            deadline = started + max(6.5, warmup_s + 3.0)
            while time.monotonic() < deadline:
                item = cam.read(block=False)
                if item is not None and time.monotonic() >= ready_after:
                    frame = item.copy()
                    break
                time.sleep(0.03)
        finally:
            if cam is not None:
                with contextlib.suppress(Exception):
                    cam.close()
        if frame is None:
            raise RuntimeError("摄像头已打开，但在预热与超时窗口内未拿到有效画面")
        resized = frame.resize(width, height)
        if resized is None:
            raise RuntimeError("照片缩放失败")
        jpg = bytes(resized.to_jpeg(quality).to_bytes())
        if not (jpg[:2] == b"\xff\xd8" and jpg[-2:] == b"\xff\xd9"):
            raise RuntimeError("编码结果不是合法 JPEG")
        with open(out_path, "wb") as fh:
            fh.write(jpg)
        info = {"width": width, "height": height, "bytes": len(jpg), "sha256": hashlib.sha256(jpg).hexdigest()}
        sys.stdout.write("CAM_RESULT:" + json.dumps(info) + "\n")
        sys.stdout.flush()
        return 0
    except Exception as exc:
        sys.stderr.write("CAM_ERROR:" + f"{type(exc).__name__}: {exc}"[:300] + "\n")
        sys.stderr.flush()
        return 2

if __name__ == "__main__":
    raise SystemExit(main())
'''


def _kill_child_group(proc: subprocess.Popen) -> None:
    with contextlib.suppress(Exception):
        if os.name != "nt":
            os.killpg(proc.pid, signal.SIGKILL)
        else:
            proc.kill()
    with contextlib.suppress(Exception):
        proc.kill()
    with contextlib.suppress(Exception):
        proc.wait(timeout=3)


def _capture_photo_subprocess(width: int, height: int, quality: int, warmup_s: float, path: Path) -> dict[str, Any]:
    timeout_s = max(8.0, float(warmup_s) + 8.0)
    # 用临时文件而不是 PIPE 收集输出，防止被强杀子进程的残留线程持有 pipe 写端导致 communicate 永久阻塞
    fd_out, tmp_out = tempfile.mkstemp(prefix="pet_cam_out_", suffix=".log")
    fd_err, tmp_err = tempfile.mkstemp(prefix="pet_cam_err_", suffix=".log")
    proc = None
    timed_out = False
    rc = None
    with os.fdopen(fd_out, "wb") as fo, os.fdopen(fd_err, "wb") as fe:
        proc = subprocess.Popen(
            [sys.executable, "-B", "-c", _CAM_CHILD_SRC, str(path), str(width), str(quality), str(warmup_s)],
            cwd="/", stdin=subprocess.DEVNULL, stdout=fo, stderr=fe, start_new_session=True,
        )
        try:
            rc = proc.wait(timeout=timeout_s)
        except subprocess.TimeoutExpired:
            timed_out = True
            _kill_child_group(proc)

    err_text = ""
    try:
        if os.path.exists(tmp_out):
            os.unlink(tmp_out)
        if os.path.exists(tmp_err):
            err_text = Path(tmp_err).read_bytes().decode("utf-8", "replace")[-800:]
            os.unlink(tmp_err)
    except OSError:
        pass

    if timed_out:
        with contextlib.suppress(OSError):
            path.unlink(missing_ok=True)
        raise BridgeError("camera_timeout", f"拍照超过 {timeout_s:.0f} 秒未完成（可能摄像头被占用或驱动未响应），已自动终止采集子进程，请稍后再试。")

    jpg = b""
    with contextlib.suppress(OSError):
        jpg = path.read_bytes()
    valid_jpg = len(jpg) >= 200 and jpg[:2] == b"\xff\xd8" and jpg[-2:] == b"\xff\xd9"
    if rc != 0 or not valid_jpg:
        with contextlib.suppress(OSError):
            path.unlink(missing_ok=True)
        cam_line = ""
        for ln in err_text.splitlines():
            if "CAM_ERROR:" in ln:
                cam_line = ln.split("CAM_ERROR:", 1)[1].strip()
        if not cam_line:
            lines = [ln.strip() for ln in err_text.splitlines() if ln.strip()]
            cam_line = lines[-1] if lines else f"子进程退出码 {rc}"
        raise BridgeError("camera_error", f"摄像头拍照失败：{cam_line[:160]}")

    return {"width": width, "height": height, "bytes": len(jpg), "sha256": hashlib.sha256(jpg).hexdigest()}


def list_apps(include_all: bool = True) -> dict[str, Any]:
    if not is_simulated():  # pragma: no cover - 仅真机
        try:
            maix_app = _maix_module("maix.app")
            items = maix_app.get_apps_info(True)
            zh_map: dict[str, str] = {}
            with contextlib.suppress(Exception):
                import configparser
                cp = configparser.ConfigParser(interpolation=None)
                cp.read("/maixapp/apps/app.info", encoding="utf-8")
                for sec in cp.sections():
                    if cp.has_option(sec, "name[zh]"):
                        zh_map[sec] = cp.get(sec, "name[zh]").strip()
            out = []
            for info in items or []:
                aid = getattr(info, "id", None) if not isinstance(info, dict) else info.get("id")
                name = getattr(info, "name", None) if not isinstance(info, dict) else info.get("name")
                if aid:
                    sid = str(aid)
                    sname = str(name or aid)
                    out.append({"id": sid, "name": sname, "name_zh": zh_map.get(sid) or sname})
            if out:
                return {"apps": out, "count": len(out), "simulated": False}
        except Exception:
            pass
        apps_dir = Path("/maixapp/apps")
        out = []
        if apps_dir.is_dir():
            for d in sorted(apps_dir.iterdir()):
                yml = d / "app.yaml"
                if not d.is_dir() or not yml.is_file():
                    continue
                entry = {"id": d.name, "name": d.name}
                with contextlib.suppress(OSError):
                    for line in yml.read_text(encoding="utf-8").splitlines():
                        if line.startswith("id:"):
                            entry["id"] = line.split(":", 1)[1].strip()
                        elif line.startswith("name[zh]:"):
                            entry["name"] = line.split(":", 1)[1].strip()
                        elif line.startswith("name:") and entry["name"] == d.name:
                            entry["name"] = line.split(":", 1)[1].strip()
                out.append(entry)
        return {"apps": out, "count": len(out), "simulated": False}

    # 电脑本地模拟：列出开发包内看起来像应用的目录
    repo = Path(__file__).resolve().parents[2]
    out = []
    for name in ("device_bridge", "pineapet", "first_lens", "fresh_lens", "gesture_snake", "rehab_coach"):
        if (repo / name).is_dir() or (repo / name / "app").is_dir():
            out.append({"id": name, "name": name})
    if not out:
        out = [{"id": "device_bridge", "name": "设备桥"}, {"id": "pineapet", "name": "松果灵宠"}]
    return {"apps": out, "count": len(out), "simulated": True}


# ---------------------------------------------------------------------------
# MAP OpenAI 兼容接口：文本/工具调用、视觉理解、VoxCPM2 语音合成
# ---------------------------------------------------------------------------
def read_api_key(cfg: dict[str, Any]) -> str:
    path_value = cfg.get("api_key_file")
    if path_value:
        return _read_ai_key(path_value)
    env_key = os.environ.get("MODELBEST_API_KEY", "").strip()
    return env_key


def endpoint_url(endpoint: str, suffix: str) -> str:
    ep = str(endpoint or "https://api.modelbest.cn/v1").strip().rstrip("/")
    for tail in ("/chat/completions", "/audio/speech", "/images/generations"):
        if ep.endswith(tail):
            ep = ep[: -len(tail)]
            break
    return ep + suffix


def _post_json(url: str, payload: dict[str, Any], key: str, timeout_s: float, extra_headers: dict[str, str] | None = None):
    headers = {"Content-Type": "application/json", "Accept": "application/json"}
    if key:
        headers["Authorization"] = f"Bearer {key}"
    if extra_headers:
        headers.update(extra_headers)
    req = urllib.request.Request(url, data=json.dumps(payload, ensure_ascii=False).encode("utf-8"), headers=headers, method="POST")
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    return opener.open(req, timeout=timeout_s)


def _http_error(exc: urllib.error.HTTPError) -> BridgeError:
    detail = ""
    with contextlib.suppress(Exception):
        body = exc.read(4096).decode("utf-8", "replace")
        parsed = json.loads(body)
        err = parsed.get("error") if isinstance(parsed, dict) else None
        detail = str(err.get("message") or err.get("code") or "") if isinstance(err, dict) else str(err or "")
    detail = " ".join(detail.split())[:140]
    if exc.code in (401, 403):
        return BridgeError("ai_auth", f"AI 服务鉴权失败（HTTP {exc.code}），请检查个人 API Key 与模型权限。")
    suffix = f"：{detail}" if detail else ""
    return BridgeError("ai_error", f"AI 服务返回 HTTP {exc.code}{suffix}", details={"http_status": exc.code})


def chat_completions(ai_cfg: dict[str, Any], key: str, payload: dict[str, Any], timeout_s: float = 30.0) -> dict[str, Any]:
    url = endpoint_url(str(ai_cfg.get("endpoint") or "https://api.modelbest.cn/v1"), "/chat/completions")
    try:
        with _post_json(url, payload, key, timeout_s) as resp:
            raw = resp.read(4 * 1024 * 1024)
    except urllib.error.HTTPError as exc:
        raise _http_error(exc) from None
    except (socket.timeout, TimeoutError):
        raise BridgeError("ai_timeout", "AI 模型响应超时，请稍后重试。") from None
    except urllib.error.URLError as exc:
        if isinstance(exc.reason, (socket.timeout, TimeoutError)):
            raise BridgeError("ai_timeout", "AI 模型连接超时，请检查网络/热点。") from None
        raise BridgeError("ai_error", f"无法连接 AI 服务：{type(exc.reason).__name__}") from None
    except OSError as exc:
        raise BridgeError("ai_error", f"AI 请求失败：{type(exc).__name__}") from None
    try:
        data = json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        raise BridgeError("ai_error", "AI 服务返回了非 JSON 内容。") from None
    if not isinstance(data, dict) or not isinstance(data.get("choices"), list) or not data["choices"]:
        raise BridgeError("ai_error", "AI 服务响应缺少 choices。")
    return data


def image_generations(ai_cfg: dict[str, Any], key: str, payload: dict[str, Any], timeout_s: float = 75.0) -> dict[str, Any]:
    """OpenAI 兼容文生图：POST {endpoint}/images/generations（返回 b64_json 或 url 均可，由调用方解析）。"""
    base = str(ai_cfg.get("image_endpoint") or ai_cfg.get("endpoint") or "https://api.modelbest.cn/v1")
    url = endpoint_url(base, "/images/generations")
    try:
        with _post_json(url, payload, key, timeout_s) as resp:
            raw = resp.read(24 * 1024 * 1024)
    except urllib.error.HTTPError as exc:
        raise _http_error(exc) from None
    except (socket.timeout, TimeoutError):
        raise BridgeError("ai_timeout", "云端生图超时，请稍后重试。") from None
    except urllib.error.URLError as exc:
        if isinstance(exc.reason, (socket.timeout, TimeoutError)):
            raise BridgeError("ai_timeout", "云端生图连接超时，请检查网络/热点。") from None
        raise BridgeError("ai_error", f"无法连接云端生图服务：{type(exc.reason).__name__}") from None
    except OSError as exc:
        raise BridgeError("ai_error", f"云端生图请求失败：{type(exc).__name__}") from None
    try:
        data = json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        raise BridgeError("ai_error", "云端生图返回了非 JSON 内容。") from None
    if not isinstance(data, dict) or not isinstance(data.get("data"), list) or not data["data"]:
        raise BridgeError("ai_error", "云端生图响应缺少 data 图片。")
    return data


def detect_image_ext(blob: bytes) -> str:
    if blob[:2] == b"\xff\xd8":
        return "jpg"
    if blob[:8] == b"\x89PNG\r\n\x1a\n":
        return "png"
    return ""


def image_bytes_from_response(data: dict[str, Any], timeout_s: float = 30.0) -> tuple[bytes, str]:
    """从 images/generations 响应里取第一张图，返回 (bytes, 'jpg'|'png')；支持 b64_json 与 url。"""
    item = (data.get("data") or [{}])[0]
    if not isinstance(item, dict):
        raise BridgeError("ai_error", "云端生图响应格式不正确。")
    blob = b""
    b64 = item.get("b64_json")
    if isinstance(b64, str) and b64.strip():
        raw = b64.strip()
        if raw.startswith("data:") and "," in raw:
            raw = raw.split(",", 1)[1]
        try:
            blob = base64.b64decode(raw)
        except Exception:
            raise BridgeError("ai_error", "云端生图返回的 base64 无法解码。") from None
    else:
        url = str(item.get("url") or "").strip()
        if not url.lower().startswith(("http://", "https://")):
            raise BridgeError("ai_error", "云端生图响应里没有可用的图片数据。")
        req = urllib.request.Request(url, headers={"User-Agent": "PineaPet/3.7"})
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        try:
            with opener.open(req, timeout=timeout_s) as resp:
                blob = resp.read(12 * 1024 * 1024 + 1)
        except urllib.error.HTTPError as exc:
            raise BridgeError("ai_error", f"下载生成图片失败（HTTP {exc.code}）。") from None
        except (socket.timeout, TimeoutError):
            raise BridgeError("ai_timeout", "下载生成图片超时。") from None
        except (urllib.error.URLError, OSError):
            raise BridgeError("ai_error", "下载生成图片失败，请检查网络。") from None
    if len(blob) < 128:
        raise BridgeError("ai_error", "云端生图返回的图片为空或过小。")
    if len(blob) > 12 * 1024 * 1024:
        raise BridgeError("ai_error", "云端生图返回的图片过大（超过 12MB）。")
    ext = detect_image_ext(blob)
    if not ext:
        raise BridgeError("ai_error", "云端生图返回的不是 JPEG/PNG 图片。")
    return blob, ext


def parse_stream_wav(wav: bytes) -> tuple[bytes, int, int]:
    """解析 WAV，返回 (mono_pcm16, rate, 1)；兼容云端流式 WAV 的 0xFFFFFFFF 长度字段。"""
    if len(wav) < 44 or wav[:4] != b"RIFF" or wav[8:12] != b"WAVE":
        raise BridgeError("ai_error", "语音合成返回的音频不是合法 WAV（或未收全）。")
    rate = channels = bits = None
    data = b""
    pos = 12
    while pos + 8 <= len(wav):
        chunk = wav[pos : pos + 4]
        size = int.from_bytes(wav[pos + 4 : pos + 8], "little")
        if chunk == b"fmt " and pos + 24 <= len(wav):
            fmt = int.from_bytes(wav[pos + 8 : pos + 10], "little")
            channels = int.from_bytes(wav[pos + 10 : pos + 12], "little")
            rate = int.from_bytes(wav[pos + 12 : pos + 16], "little")
            bits = int.from_bytes(wav[pos + 22 : pos + 24], "little")
            if fmt != 1 or channels not in (1, 2) or bits != 16:
                raise BridgeError("ai_error", f"语音格式暂不支持（fmt={fmt}, ch={channels}, bits={bits}）。")
        elif chunk == b"data":
            data = wav[pos + 8 :] if size == 0xFFFFFFFF else wav[pos + 8 : pos + 8 + size]
            break
        if size == 0xFFFFFFFF:
            break
        pos += 8 + size + (size & 1)
    if not data or not rate or not channels:
        raise BridgeError("ai_error", "语音数据为空。")
    if channels == 2:
        frames = len(data) - (len(data) % 4)
        mono = bytearray(frames // 2)
        for i in range(0, frames, 4):
            left = int.from_bytes(data[i : i + 2], "little", signed=True)
            right = int.from_bytes(data[i + 2 : i + 4], "little", signed=True)
            mixed = max(-32768, min(32767, int((left + right) / 2)))
            mono[i // 2 : i // 2 + 2] = mixed.to_bytes(2, "little", signed=True)
        data, channels = bytes(mono), 1
    max_bytes = 48000 * 2 * 40
    data = data[:max_bytes]
    return data, int(rate), 1


def tts_synthesize(text: str, pet_cfg: dict[str, Any], ai_cfg: dict[str, Any], style: str = "") -> dict[str, Any]:
    clean = " ".join(str(text or "").split())[:280]
    if not clean:
        raise BridgeError("invalid_args", "要朗读的文字为空。")
    key = read_api_key(ai_cfg)
    if not key:
        raise BridgeError("ai_config", "未配置语音合成用的个人 API Key（与设备桥共用 /root/devicebridge/ai.key）。")
    model = str(pet_cfg.get("tts_model") or "VoxCPM2")
    endpoint = str(pet_cfg.get("tts_endpoint") or endpoint_url(str(ai_cfg.get("endpoint") or "https://api.modelbest.cn/v1"), "/audio/speech"))
    prefix = f"({style})" if style and not clean.startswith("(") else ""
    payload: dict[str, Any] = {"model": model, "input": prefix + clean, "response_format": "wav"}
    voice = pet_cfg.get("tts_voice")
    if isinstance(voice, str) and voice.strip():
        payload["voice"] = voice.strip()
    timeout_s = max(10.0, min(float(pet_cfg.get("tts_timeout_s") or 40.0), 60.0))

    wav = bytearray()
    done = False
    started = time.monotonic()
    try:
        with _post_json(endpoint, payload, key, timeout_s, extra_headers={"Accept": "text/event-stream"}) as resp:
            for line in resp:
                if time.monotonic() - started > timeout_s + 20:
                    raise BridgeError("ai_timeout", "语音合成超时。")
                if not line.startswith(b"data:"):
                    continue
                raw_data = line[5:].strip()
                if raw_data == b"[DONE]":
                    break
                try:
                    event = json.loads(raw_data.decode("utf-8"))
                except ValueError:
                    continue
                if not isinstance(event, dict):
                    continue
                kind = event.get("type")
                if kind == "speech.audio.done":
                    done = True
                    break
                if kind == "error":
                    raise BridgeError("ai_error", "语音合成服务返回错误，请核实 VoxCPM2 权限。")
                if kind == "speech.audio.delta":
                    chunk_b64 = event.get("audio") or event.get("delta") or ""
                    with contextlib.suppress(Exception):
                        wav.extend(base64.b64decode(chunk_b64, validate=True))
                    if len(wav) > 12 * 1024 * 1024:
                        raise BridgeError("ai_error", "合成音频过长，请缩短文字。")
    except urllib.error.HTTPError as exc:
        raise _http_error(exc) from None
    except (socket.timeout, TimeoutError):
        raise BridgeError("ai_timeout", "语音合成响应超时。") from None
    except urllib.error.URLError as exc:
        raise BridgeError("ai_error", f"无法连接语音服务：{type(exc.reason).__name__}") from None

    if not done:
        raise BridgeError("ai_error", "语音音频未收全（未收到 speech.audio.done），为避免爆音不播放。")
    pcm, rate, channels = parse_stream_wav(bytes(wav))
    adir = _audio_dir()
    adir.mkdir(parents=True, exist_ok=True)
    # 清理 15 分钟前的临时 PCM
    now = time.time()
    for old in adir.glob("pcm_*.pcm"):
        with contextlib.suppress(OSError):
            if now - old.stat().st_mtime > 900:
                old.unlink()
    out_path = adir / f"pcm_{os.getpid()}_{int(now * 1000)}.pcm"
    out_path.write_bytes(pcm)
    return {
        "pcm_path": str(out_path),
        "rate": rate,
        "channels": channels,
        "bytes": len(pcm),
        "seconds": round(len(pcm) / float(rate * channels * 2), 2),
        "text": clean,
    }


def vision_describe(jpg_bytes: bytes, question: str, pet_cfg: dict[str, Any], ai_cfg: dict[str, Any]) -> dict[str, Any]:
    """把 JPEG 发给视觉模型。调用前必须由 PetEngine 校验主人屏幕确认凭证！"""
    key = read_api_key(ai_cfg)
    if not key:
        raise BridgeError("ai_config", "云端看图需要个人 API Key；本地照片已经拍好保存在板子上，你也可以只用本地画面。")
    model = str(pet_cfg.get("vision_model") or "MiniCPM-V-4.7-1B")
    prompt = " ".join(str(question or "请用中文简洁描述这张照片里看到了什么。").split())[:300]
    b64 = base64.b64encode(jpg_bytes).decode("ascii")
    payload = {
        "model": model,
        "messages": [
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": prompt},
                    {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{b64}"}},
                ],
            }
        ],
        "stream": False,
        "max_tokens": 260,
    }
    data = chat_completions(ai_cfg, key, payload, timeout_s=40.0)
    msg = (data.get("choices") or [{}])[0].get("message") or {}
    content = msg.get("content")
    if isinstance(content, list):
        content = "".join(str(p.get("text") or "") for p in content if isinstance(p, dict))
    reply = " ".join(str(content or "").split())[:800]
    if not reply:
        raise BridgeError("ai_error", "视觉模型没有返回有效描述。")
    return {"description": reply, "model": model}
