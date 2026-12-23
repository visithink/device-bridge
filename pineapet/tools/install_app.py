#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""把「松果灵宠」安装到 MaixCAM2 / PineaCAM2 的首页应用目录 /maixapp/apps/pineapet。

用法（在开发包根目录运行）：
  python -B pineapet/tools/install_app.py --config .maixpy/device_bridge.direct.dev.json --device a
  python -B pineapet/tools/install_app.py --config .maixpy/device_bridge.direct.dev.json --device all
  python -B pineapet/tools/install_app.py --config .maixpy/device_bridge.direct.dev.json --device a --action status
  python -B pineapet/tools/install_app.py --config .maixpy/device_bridge.direct.dev.json --device a --action uninstall

安全约定（与 device_bridge install-app 同级保护）：
- 板上有前台应用占用（/maixapp/modelbest/run/busy 存在）时拒绝安装，请先退出正在运行的应用；
- 拒绝覆盖软链接、非 pineapet 目录或含 .modelbest_shell 的官方预装目录；
- 先写入临时目录、校验 sha/字节一致，再原子 rename 替换；旧版本移入 /root/devicebridge/app-backups/；
- gen_app_info.py 刷新首页失败时自动回滚旧版本；卸载只移动到备份目录，绝不 rm 用户目录。
"""
from __future__ import annotations

import argparse
import base64
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
# 兼容开发包布局（<ROOT>/device_bridge/dbridge）与 device-bridge 独立仓库布局（<ROOT>/dbridge）
_DB_DIR = ROOT / "device_bridge" if (ROOT / "device_bridge" / "dbridge").is_dir() else ROOT
if str(_DB_DIR) not in sys.path:
    sys.path.insert(0, str(_DB_DIR))

from dbridge.cli import _device_ssh, _load_raw_config, _ssh_run  # noqa: E402
from dbridge.common import BridgeError  # noqa: E402

APP_ID = "pineapet"
APP_DIR = Path(__file__).resolve().parent.parent / "app"
NAMES = ("main.py", "app.yaml", "icon.png")
ASSETS_SUBDIR = "assets"


REMOTE_INSTALL = r'''
import base64, json, os, shutil, subprocess, sys, time
from pathlib import Path

APPS = Path("/maixapp/apps")
REFRESH = APPS / "gen_app_info.py"
APP_ID = "pineapet"
TARGET = APPS / APP_ID
BACKUP_DIR = Path("/root/devicebridge/app-backups")
BUSY = Path("/maixapp/modelbest/run/busy")
NAMES = ("main.py", "app.yaml", "icon.png")
ASSET_EXT_OK = (".jpg", ".png")


def valid_rel_key(name):
    if name in NAMES:
        return True
    if not isinstance(name, str) or not name.startswith("assets/"):
        return False
    rel = name[len("assets/"):]
    if not rel or "/" in rel or "\\" in rel or rel.startswith(".") or ".." in rel:
        return False
    return rel.lower().endswith(ASSET_EXT_OK)


def fail(message):
    print("INSTALL_ERROR: " + message)
    raise SystemExit(1)


def rebuild():
    proc = subprocess.run([sys.executable, str(REFRESH)], cwd=str(APPS), capture_output=True, timeout=40)
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or b"").decode("utf-8", "replace")[-800:]
        print("REFRESH_ERROR: " + detail)
        return False
    return True


def check_target_safe(target):
    if target.is_symlink():
        fail("目标目录是软链接，拒绝覆盖: " + str(target))
    if not target.exists():
        return
    if not target.is_dir():
        fail("目标路径不是目录: " + str(target))
    if (target / ".modelbest_shell").exists():
        fail("目标包含 .modelbest_shell（官方预装保护标记），拒绝覆盖")
    yaml_path = target / "app.yaml"
    first = yaml_path.read_bytes().splitlines()[0].strip() if yaml_path.is_file() and yaml_path.stat().st_size else b""
    if first != b"id: " + APP_ID.encode():
        fail("同名目录的 app.yaml id 不是 %s（首行=%r），为防误删他人应用已取消" % (APP_ID, first))


def main():
    if os.geteuid() != 0:
        fail("需要 root 权限")
    if not REFRESH.is_file():
        fail("缺少 /maixapp/apps/gen_app_info.py")
    action = os.environ.get("PET_INSTALL_ACTION", "install")
    check_target_safe(TARGET)

    if action == "status":
        info = {"installed": TARGET.is_dir(), "target": str(TARGET)}
        if (TARGET / "app.yaml").is_file():
            info["yaml_head"] = (TARGET / "app.yaml").read_text("utf-8", "replace")[:200]
        print("STATUS_JSON: " + json.dumps(info, ensure_ascii=False))
        return

    if BUSY.exists():
        fail("设备当前有前台应用占用（busy 标记存在），请先按「退出」回到首页再操作")

    if action == "uninstall":
        if not TARGET.exists():
            print("UNINSTALLED_NOT_PRESENT")
            return
        BACKUP_DIR.mkdir(parents=True, exist_ok=True)
        bak = BACKUP_DIR / ("%s_uninstalled_%d_%d" % (APP_ID, int(time.time()), os.getpid()))
        TARGET.rename(bak)
        if not rebuild():
            bak.rename(TARGET)
            rebuild()
            fail("刷新首页失败，已把应用放回原目录")
        print("UNINSTALLED to backup: " + str(bak))
        return

    try:
        data = json.load(sys.stdin)
    except Exception as exc:
        fail("读取安装包失败: %s" % exc)
    if not isinstance(data, dict) or not data or not all(valid_rel_key(k) for k in data.keys()):
        fail("安装包文件清单不匹配")
    if not set(NAMES).issubset(set(data.keys())):
        fail("安装包缺少必需文件 main.py / app.yaml / icon.png")
    try:
        files = {name: base64.b64decode(data[name], validate=True) for name in sorted(data.keys())}
    except Exception as exc:
        fail("解码安装包失败: %s" % exc)
    if files["app.yaml"].splitlines()[0].strip() != b"id: pineapet":
        fail("app.yaml 第一行必须是 id: pineapet")
    if not files["icon.png"].startswith(b"\x89PNG\r\n\x1a\n"):
        fail("icon.png 不是合法 PNG")
    try:
        compile(files["main.py"], "main.py", "exec")
    except SyntaxError as exc:
        fail("main.py 语法检查失败: %s" % exc)

    BACKUP_DIR.mkdir(parents=True, exist_ok=True)
    tmp = APPS / (".pineapet_tmp_%d" % os.getpid())
    if tmp.exists():
        fail("临时目录已存在: " + str(tmp))
    tmp.mkdir(mode=0o755)
    old = None
    installed_new = False
    try:
        for name in sorted(files.keys()):
            path = tmp / name
            if path.parent != tmp:
                path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("wb") as handle:
                handle.write(files[name])
            os.chmod(str(path), 0o644)
            if path.read_bytes() != files[name]:
                raise RuntimeError("写入校验失败: " + name)
        if TARGET.exists():
            old = BACKUP_DIR / ("pineapet_%d_%d" % (int(time.time()), os.getpid()))
            TARGET.rename(old)
        tmp.rename(TARGET)
        installed_new = True
        if not rebuild():
            raise RuntimeError("刷新首页失败")
    except BaseException as exc:
        if installed_new and TARGET.exists():
            shutil.rmtree(TARGET, ignore_errors=True)
        if old is not None and old.exists() and not TARGET.exists():
            try:
                old.rename(TARGET)
                rebuild()
            except Exception:
                pass
        if tmp.exists():
            shutil.rmtree(tmp, ignore_errors=True)
        if isinstance(exc, SystemExit):
            raise
        fail(str(exc))
    else:
        print("INSTALLED pineapet" + ((" (backup: " + str(old) + ")") if old else ""))


main()
'''


def pack_payload(app_dir: Path = APP_DIR) -> bytes:
    payload: dict[str, str] = {}
    for name in NAMES:
        path = app_dir / name
        if not path.is_file():
            raise BridgeError("not_found", f"缺少应用文件: {path}")
        payload[name] = base64.b64encode(path.read_bytes()).decode("ascii")
    assets_dir = app_dir / ASSETS_SUBDIR
    if assets_dir.is_dir():
        for f in sorted(assets_dir.rglob("*")):
            if not f.is_file():
                continue
            rel = f.relative_to(app_dir).as_posix()
            if rel.startswith("assets/") and f.suffix.lower() in (".jpg", ".png") and "/" not in rel[len("assets/"):]:
                payload[rel] = base64.b64encode(f.read_bytes()).decode("ascii")
    yaml_first = (app_dir / "app.yaml").read_bytes().splitlines()[0].strip()
    if yaml_first != f"id: {APP_ID}".encode():
        raise BridgeError("invalid_config", f"{app_dir}/app.yaml 第一行必须是 id: {APP_ID}")
    try:
        compile((app_dir / "main.py").read_text(encoding="utf-8"), "main.py", "exec")
    except SyntaxError as exc:
        raise BridgeError("invalid_config", f"{app_dir}/main.py 语法错误: {exc}") from None
    if not (app_dir / "icon.png").read_bytes().startswith(b"\x89PNG\r\n\x1a\n"):
        raise BridgeError("invalid_config", f"{app_dir}/icon.png 不是合法 PNG")
    return json.dumps(payload).encode("utf-8")


def remote_command(action: str) -> str:
    script_b64 = base64.b64encode(REMOTE_INSTALL.encode("utf-8")).decode("ascii")
    return (
        f"PET_INSTALL_ACTION={action} "
        f"python3 -c \"import base64;exec(base64.b64decode('{script_b64}'))\""
    )


def resolve_config_path(raw_path: str | None) -> str:
    if raw_path:
        return raw_path
    for cand in (
        ".maixpy/device_bridge.direct.dev.json",
        ".maixpy/device_bridge_direct.json",
        ".maixpy/device_bridge.json",
        ".maixpy/device_bridge.dev.json",
    ):
        if (ROOT / cand).is_file():
            return cand
    return ".maixpy/device_bridge.direct.dev.json"


def main() -> int:
    parser = argparse.ArgumentParser(description="安装/卸载/查询 松果灵宠（pineapet）首页应用")
    parser.add_argument("--config", help="device_bridge 配置文件路径（默认自动查找 .maixpy/device_bridge.direct.dev.json）")
    parser.add_argument("--device", default="a", help="设备 id：a、b 或 all（默认 a）")
    parser.add_argument("--action", choices=("install", "uninstall", "status"), default="install")
    parser.add_argument("--dry-run", action="store_true", help="只做本地打包与校验，不连接开发板")
    args = parser.parse_args()

    cfg_path = resolve_config_path(args.config)
    payload = pack_payload()
    cmd = remote_command(args.action)
    if args.dry_run:
        cfg_file = Path(cfg_path)
        if not cfg_file.is_absolute():
            cfg_file = ROOT / cfg_file
        exists = cfg_file.is_file()
        print(f"[dry-run] config={cfg_path} exists={exists} action={args.action} payload_bytes={len(payload)} remote_cmd_len={len(cmd)}")
        return 0
    raw, resolved = _load_raw_config(cfg_path)

    if args.action == "install" and not raw.get("pet", {}).get("enabled", True):
        print("提示：配置中 pet.enabled=False，仍会安装前台应用，但建议先把后台宠物开启。")

    targets = ["a", "b"] if args.device == "all" else [x.strip() for x in args.device.split(",") if x.strip()]
    failures = 0
    for device_id in targets:
        ssh = _device_ssh(raw, device_id)
        host = str(ssh["host"])
        user = str(ssh.get("user") or "root")
        check = _ssh_run(host, user, "echo ok", timeout=15)
        if check.returncode != 0 or b"ok" not in check.stdout:
            print(f"[{device_id}] 无法免密 SSH 到 {user}@{host}，未做任何修改。", file=sys.stderr)
            failures += 1
            continue
        result = _ssh_run(
            host, user, cmd,
            input_bytes=payload if args.action == "install" else b"{}",
            timeout=140 if args.action == "install" else 70,
        )
        out = result.stdout.decode("utf-8", "replace").strip()
        err = result.stderr.decode("utf-8", "replace").strip()
        if result.returncode != 0:
            failures += 1
            print(f"[{device_id}] 操作失败（exit={result.returncode}）", file=sys.stderr)
            if out:
                print(out, file=sys.stderr)
            if err:
                print(err, file=sys.stderr)
            continue
        if args.action == "install":
            if "INSTALLED pineapet" not in out:
                print(f"[{device_id}] 未收到成功标记：{out}", file=sys.stderr)
                failures += 1
                continue
            print(f"[{device_id}] 已安装「松果灵宠」到 {host}:/maixapp/apps/pineapet，首页已刷新。{out}")
            print(f"      提示：若前台正在运行旧进程，请回首页后再点「松果灵宠」图标；后台 Agent 与 device_bridge 应用内「宠物」按钮已可直接跳转。")
        else:
            print(f"[{device_id}] {out}")

    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
