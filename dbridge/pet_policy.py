"""宠物 Agent 的权限策略、高危确认判定与密钥脱敏（纯标准库）。

权限模型：
- 本机主人（origin="owner"）默认拥有完整 root 能力（permission_mode="full"）；
  但“模型自己”不能批准不可逆操作：重启/关机、刷写分区、批量删除系统目录、安装/卸载/升级软件包、
  串口冲突引脚等会进入待确认列表，只有主人在宠物屏幕上点「确认」后才执行。
- 对端宠物委派（origin="peer:<board>"）默认只允许只读命令与无害外设，绝不开放云端照片上传与无限制 shell。
- 返回给云端大模型、写入日志和展示在确认卡片上的文本都经过脱敏，绝不把 HMAC token / API Key 外发。
"""
from __future__ import annotations

import os
import re
import shlex
from pathlib import PurePosixPath
from typing import Any, Iterable

REDACT_MARK = "***"

_SECRET_REGEXES: list[tuple[re.Pattern[str], str]] = [
    (re.compile(r"(?i)\b(bearer\s+)[A-Za-z0-9._~+/=\-]{6,}"), r"\1" + REDACT_MARK),
    (re.compile(r"\b(sk|mk|ak)-[A-Za-z0-9_\-]{10,}\b"), r"\1" + "-" + REDACT_MARK),
    (
        re.compile(r'("(?:api_?key|token|password|passwd|secret|authorization|sig)"\s*:\s*")[^"]+(")', re.I),
        r"\1" + REDACT_MARK + r"\2",
    ),
    (re.compile(r"(?i)\b(password|passwd|token|api[_-]?key|secret)\s*=\s*[^\s;&]+"), r"\1=" + REDACT_MARK),
]


def redact_text(text: Any, secrets: Iterable[str] = ()) -> str:
    s = "" if text is None else str(text)
    for sec in secrets:
        if sec and isinstance(sec, str) and len(sec) >= 6:
            s = s.replace(sec, REDACT_MARK)
    for pat, repl in _SECRET_REGEXES:
        s = pat.sub(repl, s)
    return s


def classify_read_path(path: str) -> tuple[str, str]:
    """返回 (mode, reason)：mode 为 ok / redact_json / secret_block。"""
    raw = str(path or "").strip().replace("\\", "/")
    if not raw:
        return "secret_block", "路径为空"
    p = PurePosixPath(raw)
    name = p.name.lower()
    parent_names = {part.lower() for part in p.parts}
    stem, dot, ext = name.rpartition(".")
    if ext in ("key", "pem", "p12", "pfx") and ext:
        return "secret_block", "私钥/密钥文件不读取内容"
    if name in ("id_rsa", "id_ed25519", "id_ecdsa", "id_dsa"):
        return "secret_block", "SSH 私钥不读取内容"
    if name in ("shadow", "gshadow", "o5_config.json", ".env") or "credentials" in name or name.endswith(".local.json"):
        return "secret_block", "含凭证的配置文件不读取内容"
    if name == "agent.json" or (name.startswith("device_bridge") and name.endswith(".json")):
        return "redact_json", "配置文件读取时将自动遮蔽 token 字段"
    if ".ssh" in parent_names and name == "authorized_keys":
        return "ok", ""
    if ".o5-harness" in parent_names and name.endswith(".json"):
        return "redact_json", "配置读取时将自动遮蔽敏感字段"
    _ = stem, dot
    return "ok", ""


# 危险/不可逆命令识别（仅针对主人本机发起时的确认提示）
_DANGER_RULES: list[tuple[re.Pattern[str], str, str]] = [
    (re.compile(r"(^|[;&|]\s*)(sudo\s+)?(reboot|poweroff|shutdown|halt)\b"), "reboot", "重启或关闭开发板，会中断当前所有应用与连接"),
    (re.compile(r"\bmkfs(\.\w+)?\b|\bof=/dev/(mmcblk|sd|nvme)\w*"), "flash_disk", "格式化或直接向块设备写入数据，可能导致系统损坏"),
    (re.compile(r"\brm\s+[^;&|]*-[a-zA-Z]*[rf][a-zA-Z]*\s+[^;&|]*(/(?![\w])|/(boot|etc|usr|lib|lib64|bin|sbin|dev|proc|sys|maixapp|root)(/|\s|$|\*))"),
     "rm_system", "递归删除系统或关键目录，可能造成系统无法启动"),
    (re.compile(r"\b(apt|apt-get|opkg)\s+(-y\s+)?(install|remove|purge|upgrade|autoremove|dist-upgrade)\b"),
     "pkg_change", "安装、卸载或升级系统软件包（按项目约定需主人确认）"),
    (re.compile(r"\b(pip|pip3|python3\s+-m\s+pip)\s+(install|uninstall)\b"),
     "pip_change", "安装或卸载 Python 依赖包，会改变板端环境"),
    (re.compile(r"\b(systemctl|service)\s+[\w@.-]+\s+(stop|restart|disable|mask)\b|\b(systemctl)\s+(stop|restart|disable|mask)\b"),
     "service_stop", "停止或重启系统服务（可能影响 SSH 或桌面首页）"),
    (re.compile(r"(?:>\s*|>>\s*|\btee\s+(?:-a\s+)?)(/boot/[^\s;&|]*|/etc/[^\s;&|]*|/maixapp/modelbest/[^\s;&|]*)"),
     "sys_write", "直接写入启动、系统配置或 OTA 管理目录"),
    (re.compile(r"\bkill\s+[^;&|]*\b1\b|\bkillall\s+(sshd|init|launcher)\b|\bpkill\s+(sshd|init|launcher)\b"),
     "kill_critical", "结束关键系统进程，可能导致无法远程连接或返回首页"),
]

# 涉及解绑或固件烧录：按项目硬约定不交给 Agent 自动执行，要求主人手动处理
_DENY_SHELL_RULES: list[tuple[re.Pattern[str], str]] = [
    (re.compile(r"ubiformat|nandwrite|flashcp|\brm\s+[^;&|]*/root/\.o5-harness|\brm\s+[^;&|]*/\.o5-harness/\S*(credential|key|bind|device)"),
     "涉及解绑设备或固件烧录的操作不交给自动 Agent 执行；请主人在电脑终端按官方文档手动操作。"),
]

# 远程对端宠物允许的严格只读命令（不解释 shell 元字符，禁用解释器/管道/重定向/后台符）
READONLY_CMDS = {
    "ls", "pwd", "cat", "head", "tail", "stat", "file", "df", "free", "ps", "uptime",
    "uname", "hostname", "date", "whoami", "id", "ip", "lsusb", "lsblk", "lscpu",
    "du", "wc", "which", "readlink", "realpath", "echo", "grep",
}
_SHELL_META_CHARS = set(";&|<>`\\*\n\r")


def _split_subcommands(command: str) -> list[str]:
    parts = re.split(r"[;&|]+|\n", command or "")
    return [p.strip() for p in parts if p.strip()]


def classify_shell(
    command: str,
    *,
    origin: str = "owner",
    permission_mode: str = "full",
    remote_shell: str = "readonly",
    confirm_destructive: bool = True,
) -> tuple[str, str, str]:
    """返回 (verdict, rule, summary)：verdict ∈ ok / confirm / deny。"""
    cmd = str(command or "").strip()
    if not cmd:
        return "deny", "empty", "命令为空"
    if len(cmd) > 2000:
        return "deny", "too_long", "命令过长（上限 2000 字符）"

    is_owner = origin == "owner"
    for pat, msg in _DENY_SHELL_RULES:
        if pat.search(cmd):
            return "deny", "policy_denied", msg

    if not is_owner:
        if permission_mode != "full" and remote_shell == "full":
            remote_shell = "readonly"
        if remote_shell == "deny":
            return "deny", "remote_deny", "本板未开放对端远程执行 shell 的权限。"
        if remote_shell != "full":
            ok, reason = check_readonly_shell(cmd)
            if not ok:
                return "deny", "remote_not_readonly", reason
            return "ok", "readonly", "对端只读命令"
        # remote_shell == "full"：允许常规 root 命令，但刷机/解绑仍禁止，不可逆操作默认拒绝
        if confirm_destructive:
            for pat, rule, summary in _DANGER_RULES:
                if pat.search(cmd):
                    return "deny", f"remote_{rule}", f"对端远程调用不允许直接执行高危操作：{summary}"

    # 本机主人
    if permission_mode == "safe":
        # safe 模式下禁止递归删除与系统目录写入，其余可用
        for pat, rule, summary in _DANGER_RULES:
            if rule in ("rm_system", "flash_disk", "sys_write", "pkg_change") and pat.search(cmd):
                return "deny", "safe_mode", f"当前为 safe 权限模式，已拒绝：{summary}（可在配置中将 permission_mode 改为 full）"
    if confirm_destructive:
        for sub in _split_subcommands(cmd):
            for pat, rule, summary in _DANGER_RULES:
                if pat.search(sub):
                    return "confirm", rule, summary
    return "ok", "ok", "主人本机命令"


def check_readonly_shell(command: str) -> tuple[bool, str]:
    """严格只读命令判定：禁用一切 shell 元字符（引号内除外也要防参数注入，直接保守拒绝特殊符号）。"""
    cmd = str(command or "").strip()
    if any(ch in _SHELL_META_CHARS for ch in cmd) or "$(" in cmd or "$( " in cmd:
        return False, "只读远程模式不允许管道、重定向、通配符、分号或命令替换；请拆成简单只读命令。"
    if "$" in cmd:
        return False, "只读远程模式不允许变量展开。"
    try:
        tokens = shlex.split(cmd, posix=True)
    except ValueError:
        return False, "命令引号不配对，无法解析。"
    if not tokens:
        return False, "命令为空。"
    exe = tokens[0].rsplit("/", 1)[-1]
    if exe not in READONLY_CMDS:
        return False, f"对端宠物默认只允许只读命令（{exe} 不在白名单内）。"
    if exe in ("cat", "head", "tail", "stat", "file", "grep", "du", "wc", "readlink", "realpath"):
        for tok in tokens[1:]:
            if tok.startswith("-"):
                continue
            if tok.startswith("/dev/") or tok in ("..", "/..") or "/../" in tok:
                return False, f"只读远程模式不允许读取特殊路径：{tok}"
            mode, reason = classify_read_path(tok)
            if mode != "ok":
                return False, f"路径 {tok} 受保护：{reason}"
            # 防止通过相对路径越权读取凭证目录
            norm = str(PurePosixPath(tok))
            if norm.startswith("/root/.ssh") or norm.startswith("/root/.o5-harness"):
                return False, f"对端只读模式不允许读取敏感目录：{norm}"
    return True, "ok"


def summarize_shell(command: str, limit: int = 120) -> str:
    text = " ".join(str(command or "").split())
    text = redact_text(text)
    return text[:limit] + ("…" if len(text) > limit else "")


def should_confirm_fs_delete(path: str) -> tuple[str, str, str]:
    """删除文件系统路径的策略：(verdict, reason, summary)。"""
    p = str(path or "").strip()
    norm = os.path.normpath(p) if os.name == "nt" else str(PurePosixPath(p))
    forbidden = ("/", "/etc", "/usr", "/boot", "/lib", "/lib64", "/bin", "/sbin", "/dev", "/proc", "/sys", "/maixapp", "/maixapp/modelbest")
    if norm in forbidden or norm.startswith("/maixapp/modelbest/"):
        return "deny", "protected_path", f"禁止删除系统/OTA 关键路径：{norm}"
    if norm in ("/tmp", "/var/tmp"):
        return "deny", "protected_tmp_root", "不允许直接清空整个临时根目录。"
    if norm.startswith("/tmp/") or norm.startswith("/var/tmp/") or "dbridge_pet" in norm:
        return "ok", "temp", f"删除临时文件 {norm}"
    return "confirm", "delete_fs", f"删除本板文件或目录：{norm}"
