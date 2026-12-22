"""电脑端 SSH 隧道管理：两块 MaixCAM2 不需要同 Wi-Fi，也不需要板间互访。

每条隧道：
  -L 127.0.0.1:<local_port> -> 板端 127.0.0.1:<agent_port>   (Hub 调用板端 Agent)
  -R 127.0.0.1:<hub_port>   -> 电脑 127.0.0.1:<hub_port>     (板端应用/Harness 访问 Hub)
"""
from __future__ import annotations

import subprocess
import threading
import time
from dataclasses import dataclass
from typing import Any, Callable

from .common import JsonlLogger
from .hub import HubConfig


@dataclass
class TunnelSpec:
    device_id: str
    host: str
    user: str
    local_port: int
    agent_port: int
    hub_port: int
    ssh_port: int = 22
    key: str | None = None
    ssh_bin: str = "ssh"


def build_tunnel_specs(config: HubConfig, ssh_bin: str = "ssh") -> list[TunnelSpec]:
    specs: list[TunnelSpec] = []
    for dev_id, raw in config.devices.items():
        ssh = raw.get("ssh") or {}
        host = ssh.get("host")
        if not host:
            continue
        specs.append(
            TunnelSpec(
                device_id=dev_id,
                host=str(host),
                user=str(ssh.get("user") or "root"),
                local_port=int(ssh["local_port"]),
                agent_port=int(ssh.get("agent_port", config.agent_port)),
                hub_port=int(ssh.get("hub_port", config.port)),
                ssh_port=int(ssh.get("port", 22)),
                key=ssh.get("key"),
                ssh_bin=ssh_bin,
            )
        )
    return specs


def tunnel_command(spec: TunnelSpec) -> list[str]:
    cmd = [
        spec.ssh_bin,
        "-N",
        "-T",
        "-o",
        "BatchMode=yes",
        "-o",
        "ConnectTimeout=8",
        "-o",
        "StrictHostKeyChecking=accept-new",
        "-o",
        "ExitOnForwardFailure=yes",
        "-o",
        "ServerAliveInterval=10",
        "-o",
        "ServerAliveCountMax=3",
    ]
    if spec.key:
        cmd += ["-i", spec.key]
    if spec.ssh_port and spec.ssh_port != 22:
        cmd += ["-p", str(spec.ssh_port)]
    cmd += [
        "-L",
        f"127.0.0.1:{spec.local_port}:127.0.0.1:{spec.agent_port}",
        "-R",
        f"127.0.0.1:{spec.hub_port}:127.0.0.1:{spec.hub_port}",
        f"{spec.user}@{spec.host}",
    ]
    return cmd


class TunnelManager:
    def __init__(
        self,
        config: HubConfig,
        *,
        logger: JsonlLogger | None = None,
        ssh_bin: str = "ssh",
        echo: bool = False,
        on_event: Callable[[dict[str, Any]], None] | None = None,
    ):
        self.config = config
        self.logger = logger or JsonlLogger(None)
        self.ssh_bin = ssh_bin
        self.echo = echo
        self.on_event = on_event
        self.specs = build_tunnel_specs(config, ssh_bin)
        self._stop = threading.Event()
        self._threads: list[threading.Thread] = []
        self._procs: dict[str, subprocess.Popen[bytes]] = {}
        self._lock = threading.Lock()

    def _emit(self, record: dict[str, Any]) -> None:
        self.logger.log(record)
        if self.on_event:
            try:
                self.on_event(record)
            except Exception:  # noqa: BLE001
                pass
        if self.echo:
            import json

            print(json.dumps(record, ensure_ascii=False), flush=True)

    def _supervise(self, spec: TunnelSpec) -> None:
        backoff = 1.0
        while not self._stop.is_set():
            started = time.monotonic()
            cmd = tunnel_command(spec)
            try:
                proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            except OSError as exc:
                self._emit({"event": "tunnel_error", "device": spec.device_id, "error": str(exc)})
                if self._stop.wait(min(backoff, 10.0)):
                    break
                backoff = min(backoff * 2, 10.0)
                continue
            with self._lock:
                self._procs[spec.device_id] = proc
            self._emit(
                {
                    "event": "tunnel_started",
                    "device": spec.device_id,
                    "host": f"{spec.user}@{spec.host}",
                    "local_port": spec.local_port,
                    "agent_port": spec.agent_port,
                    "hub_port": spec.hub_port,
                    "pid": proc.pid,
                }
            )
            while not self._stop.is_set() and proc.poll() is None:
                self._stop.wait(0.3)
            if self._stop.is_set():
                if proc.poll() is None:
                    proc.terminate()
                    try:
                        proc.wait(timeout=2)
                    except subprocess.TimeoutExpired:
                        proc.kill()
                break
            returncode = proc.returncode
            alive_s = round(time.monotonic() - started, 1)
            self._emit({"event": "tunnel_exited", "device": spec.device_id, "returncode": returncode, "alive_s": alive_s})
            if alive_s > 15:
                backoff = 1.0
            if self._stop.wait(backoff):
                break
            backoff = min(backoff * 2, 10.0)

    def start(self) -> list[TunnelSpec]:
        for spec in self.specs:
            thread = threading.Thread(target=self._supervise, args=(spec,), name=f"tunnel-{spec.device_id}", daemon=True)
            thread.start()
            self._threads.append(thread)
        return self.specs

    def stop(self) -> None:
        self._stop.set()
        with self._lock:
            procs = list(self._procs.values())
        for proc in procs:
            if proc.poll() is None:
                try:
                    proc.terminate()
                except OSError:
                    pass
        for thread in self._threads:
            thread.join(timeout=2.0)
        self._threads.clear()