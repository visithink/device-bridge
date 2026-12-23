"""板端「远端配置」二维码设置页：手机填写远端服务器域名/IP、设备 ID 与名称。

流程：
1. 板端 UI/接口调用 RemoteSetupManager.begin() 生成一次性二维码（5 分钟有效）；
2. 手机浏览器打开本地临时 HTTP 页，填写三项配置；
3. 「仅测试」调用远端 ``/remote/register`` 预检连通性与唯一性；
4. 「测试并保存」预检通过后写入 agent.json、热更新 Agent 并立即注册。
"""
from __future__ import annotations

import hmac
import html
import json
import secrets
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import parse_qs, urlsplit

from .ai_setup import detect_lan_ip
from .common import BridgeError, json_text
from .qr_py import make_qr
from .remote import (
    MAX_DEVICE_ID_LEN,
    MAX_DEVICE_NAME_LEN,
    effective_device_name,
    normalize_remote_url,
    probe_remote_registration,
    validate_device_id,
    validate_device_name,
)

SETUP_TTL_S = 300
MAX_POST_BYTES = 16 * 1024
MAX_PROBES_PER_SESSION = 24


class _SetupServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True


def _shutdown_server(server: Any) -> None:
    try:
        server.shutdown()
    except Exception:  # noqa: BLE001
        pass
    try:
        server.server_close()
    except Exception:  # noqa: BLE001
        pass


def _parse_form(payload: dict[str, Any]) -> tuple[str, str, str]:
    raw_server = payload.get("server")
    if raw_server is None:
        raw_server = payload.get("remote_url")
    server = normalize_remote_url(raw_server)
    device_id = validate_device_id(payload.get("device_id"))
    raw_name = payload.get("device_name")
    if raw_name is None:
        raw_name = payload.get("name")
    device_name = validate_device_name(raw_name)
    return server, device_id, device_name


class RemoteSetupManager:
    """管理远端配置二维码会话与本地临时 HTTP 服务；线程安全。"""

    def __init__(self, agent: Any, *, ttl_s: int = SETUP_TTL_S, host: str | None = None):
        self.agent = agent
        self.ttl_s = max(30, int(ttl_s))
        self._host_override = host
        self._lock = threading.RLock()
        self._session: dict[str, Any] | None = None
        self._server: ThreadingHTTPServer | None = None
        self._thread: threading.Thread | None = None

    # ------------------------------------------------------------ helpers
    def state_snapshot(self) -> dict[str, Any]:
        config = self.agent.config
        return {
            "device_id": str(config.device_id),
            "device_name": effective_device_name(config),
            "server": str(getattr(config, "remote_url", "") or ""),
            "hub_url": str(getattr(config, "hub_url", "") or ""),
            "has_config_file": bool(getattr(config, "config_path", None)),
        }

    def _host(self) -> str:
        if self._host_override:
            return self._host_override
        return detect_lan_ip()

    def _detach_server_locked(self) -> ThreadingHTTPServer | None:
        server, self._server = self._server, None
        self._thread = None
        return server

    @staticmethod
    def _shutdown_async(server: ThreadingHTTPServer | None, delay: float = 0.05) -> None:
        if server is None:
            return
        timer = threading.Timer(delay, _shutdown_server, args=(server,))
        timer.daemon = True
        timer.start()

    def _clear_session_locked(self, *, delay: float = 0.05) -> tuple[bool, str]:
        had = self._session is not None
        code = str((self._session or {}).get("code") or "")
        self._session = None
        server = self._detach_server_locked()
        self._shutdown_async(server, delay=delay)
        return had, code

    def _expire_if_needed_locked(self) -> None:
        sess = self._session
        if sess and (sess.get("used") or time.time() >= float(sess.get("expires") or 0)):
            self._clear_session_locked(delay=0.05)

    def _ensure_server_locked(self) -> int:
        srv = self._server
        if srv is not None:
            return int(srv.server_address[1])
        srv = _SetupServer(("0.0.0.0", 0), _make_handler(self))
        port = int(srv.server_address[1])
        self._server = srv
        self._thread = threading.Thread(
            target=srv.serve_forever, kwargs={"poll_interval": 0.1}, name="remote-setup-http", daemon=True
        )
        self._thread.start()
        return port

    def _authorize(self, code: str) -> tuple[bool, str, int]:
        with self._lock:
            self._expire_if_needed_locked()
            sess = self._session
            if not sess:
                return False, "二维码已失效，请在板子上重新生成。", 410
            if not hmac.compare_digest(str(code or ""), str(sess.get("code") or "")):
                return False, "配置码不正确或已失效，请重新扫描板子上的二维码。", 403
            return True, "", 200

    def _consume_probe_slot(self) -> tuple[bool, str]:
        with self._lock:
            sess = self._session
            if not sess or sess.get("used"):
                return False, "二维码已失效，请在板子上重新生成。"
            sess["probes"] = int(sess.get("probes") or 0) + 1
            if sess["probes"] > MAX_PROBES_PER_SESSION:
                return False, "测试次数过多，请回到板子重新生成二维码。"
        return True, ""

    def _emit_changed(self, snapshot: dict[str, Any]) -> None:
        eng = getattr(self.agent, "_pet_engine", None)
        if eng is not None:
            try:
                eng.emit("remote_changed", remote=snapshot)
            except Exception:  # noqa: BLE001
                pass

    # ------------------------------------------------------------ UI ops
    def begin(self) -> dict[str, Any]:
        now = time.time()
        with self._lock:
            self._expire_if_needed_locked()
            port = self._ensure_server_locked()
            host = self._host()
            code = f"{secrets.randbelow(1_000_000):06d}"
            expires = now + self.ttl_s
            self._session = {
                "code": code,
                "created": now,
                "expires": expires,
                "used": False,
                "probes": 0,
                "host": host,
                "port": port,
            }
        url = f"http://{host}:{port}/remote-setup?code={code}"
        qr = make_qr(url)
        remote = self.agent.remote.snapshot()
        return {
            "ok": True,
            "active": True,
            "code": code,
            "host": host,
            "port": port,
            "url": url,
            "expires_in": self.ttl_s,
            "expires_at": int(expires),
            "qr_version": qr["version"],
            "qr_size": qr["size"],
            "qr_rows": qr["rows"],
            "remote": remote,
            "reply": f"远端配置页已开启，{self.ttl_s // 60} 分钟内有效。手机扫码或访问 {url}",
        }

    def status(self) -> dict[str, Any]:
        with self._lock:
            self._expire_if_needed_locked()
            sess = self._session
            active = bool(sess) and not sess.get("used")
            expires_in = max(0, int(round(float(sess.get("expires") or 0) - time.time()))) if active else 0
            return {
                "ok": True,
                "active": active,
                "code": str(sess.get("code") or "") if active else "",
                "host": str(sess.get("host") or "") if active else "",
                "port": int(sess.get("port") or 0) if active else 0,
                "expires_in": expires_in,
                "remote": self.agent.remote.snapshot(),
            }

    def cancel(self, expected_code: str = "") -> dict[str, Any]:
        """关闭一次性配置会话；带 expected_code 时只关闭该码对应的会话，避免旧取消请求误杀新二维码。"""
        expected = str(expected_code or "").strip()
        with self._lock:
            sess = self._session
            current_code = str(sess.get("code") or "") if sess else ""
            if expected and current_code and current_code != expected:
                return {
                    "ok": True,
                    "cancelled": False,
                    "active": not bool(sess.get("used")),
                    "code": current_code,
                    "remote": self.agent.remote.snapshot(),
                    "reply": "旧配置码的关闭请求已忽略。",
                }
            had, _ = self._clear_session_locked(delay=0.05)
        return {
            "ok": True,
            "cancelled": bool(had),
            "active": False,
            "remote": self.agent.remote.snapshot(),
            "reply": "已关闭远端配置二维码。" if had else "当前没有进行中的远端配置二维码。",
        }

    def clear_remote(self) -> dict[str, Any]:
        snapshot = self.agent.clear_remote_config()
        self._emit_changed(snapshot)
        return {
            "ok": True,
            "remote": snapshot,
            "reply": "已清除远端配置，板子不再向远端服务器注册。",
        }

    # ------------------------------------------------------- HTTP API impl
    def api_page(self, code: str) -> tuple[int, str]:
        ok, msg, status = self._authorize(code)
        if not ok:
            return status, _error_page(msg)
        cfg = self.state_snapshot()
        page = (
            _PAGE_HTML.replace("__CODE__", html.escape(code, quote=True))
            .replace("__DEVICE_ID__", html.escape(cfg["device_id"], quote=True))
            .replace("__DEVICE_NAME__", html.escape(cfg["device_name"], quote=True))
            .replace("__SERVER__", html.escape(cfg["server"], quote=True))
            .replace("__MAX_ID__", str(MAX_DEVICE_ID_LEN))
            .replace("__MAX_NAME__", str(MAX_DEVICE_NAME_LEN))
        )
        return 200, page

    def api_state(self, code: str) -> tuple[int, dict[str, Any]]:
        ok, msg, status = self._authorize(code)
        if not ok:
            return status, {"ok": False, "error": msg}
        with self._lock:
            self._expire_if_needed_locked()
            sess = self._session
            if not sess:
                return 410, {"ok": False, "error": "二维码已失效，请在板子上重新生成。"}
            expires_in = max(0, int(round(float(sess.get("expires") or 0) - time.time())))
        return 200, {
            "ok": True,
            "board": str(getattr(self.agent.config, "device_id", "") or ""),
            "config": self.state_snapshot(),
            "remote": self.agent.remote.snapshot(),
            "session": {"expires_in": expires_in},
        }

    def api_test(self, code: str, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        ok, msg, status = self._authorize(code)
        if not ok:
            return status, {"ok": False, "error": msg}
        try:
            server, device_id, device_name = _parse_form(payload)
        except BridgeError as exc:
            return exc.http_status if 400 <= exc.http_status < 500 else 400, {
                "ok": False,
                "code": exc.code,
                "error": exc.message,
            }
        allowed, limit_msg = self._consume_probe_slot()
        if not allowed:
            return 429, {"ok": False, "error": limit_msg}
        try:
            result = probe_remote_registration(server, device_id, device_name)
        except BridgeError as exc:
            code_status = exc.http_status if exc.http_status in (400, 409, 502) else 400
            return code_status, {
                "ok": False,
                "code": exc.code,
                "error": exc.message,
                "details": exc.details,
            }
        created = bool(result.get("created"))
        return 200, {
            "ok": True,
            "server": server,
            "created": created,
            "device": result.get("device"),
            "message": "连接成功：服务器已接受注册（新建）" if created else "连接成功：服务器已接受注册（心跳更新）",
        }

    def api_save(self, code: str, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        ok, msg, status = self._authorize(code)
        if not ok:
            return status, {"ok": False, "error": msg}
        try:
            server, device_id, device_name = _parse_form(payload)
        except BridgeError as exc:
            return exc.http_status if 400 <= exc.http_status < 500 else 400, {
                "ok": False,
                "code": exc.code,
                "error": exc.message,
            }
        allowed, limit_msg = self._consume_probe_slot()
        if not allowed:
            return 429, {"ok": False, "error": limit_msg}
        try:
            probe_remote_registration(server, device_id, device_name)
        except BridgeError as exc:
            code_status = exc.http_status if exc.http_status in (400, 409, 502) else 400
            return code_status, {
                "ok": False,
                "code": exc.code,
                "error": exc.message,
                "details": exc.details,
            }
        with self._lock:
            sess_ref = self._session
            if sess_ref is None or sess_ref.get("used"):
                return 410, {"ok": False, "error": "二维码已失效，请在板子上重新生成。"}
        try:
            self.agent.apply_remote_config(server=server, device_id=device_id, device_name=device_name)
        except BridgeError as exc:
            return 500, {"ok": False, "code": exc.code, "error": str(exc.message or "保存失败")[:180]}
        self.agent.remote.register_once()
        snapshot = self.agent.remote.snapshot()
        with self._lock:
            if self._session is sess_ref and sess_ref is not None and not sess_ref.get("used"):
                sess_ref["used"] = True
                self._session = None
                server_obj = self._detach_server_locked()
                self._shutdown_async(server_obj, delay=0.6)
        self._emit_changed(snapshot)
        if not snapshot.get("registered"):
            return 200, {
                "ok": True,
                "saved": True,
                "message": "配置已保存；远端暂时未连上，板子会继续自动重试注册",
                "remote": snapshot,
                "config": self.state_snapshot(),
            }
        return 200, {
            "ok": True,
            "saved": True,
            "message": "已保存并注册成功，板子会每 30 秒自动发送心跳",
            "remote": snapshot,
            "config": self.state_snapshot(),
        }

    def close(self) -> None:
        with self._lock:
            self._session = None
            server = self._detach_server_locked()
            thread = self._thread
        if server is not None:
            _shutdown_server(server)
        if thread is not None and thread.is_alive():
            thread.join(timeout=1.0)


def _make_handler(manager: RemoteSetupManager) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        server_version = "PineaPetRemoteSetup/1.0"

        def log_message(self, fmt: str, *args: Any) -> None:  # noqa: A003
            return

        def _send(self, status: int, content_type: str, body: bytes, extra: dict[str, str] | None = None) -> None:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store, max-age=0")
            self.send_header("Pragma", "no-cache")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("X-Frame-Options", "DENY")
            for k, v in (extra or {}).items():
                self.send_header(k, v)
            self.end_headers()
            try:
                self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError):
                pass

        def _send_json(self, status: int, payload: Any) -> None:
            self._send(status, "application/json; charset=utf-8", json_text(payload).encode("utf-8"))

        def _send_html(self, status: int, text: str) -> None:
            csp = (
                "default-src 'none'; style-src 'unsafe-inline'; script-src 'unsafe-inline'; "
                "connect-src 'self'; img-src data:; base-uri 'none'; form-action 'none'; frame-ancestors 'none'"
            )
            self._send(status, "text/html; charset=utf-8", text.encode("utf-8"), {"Content-Security-Policy": csp})

        def _same_origin_ok(self) -> bool:
            origin = self.headers.get("Origin")
            if not origin:
                return True
            host = str(self.headers.get("Host") or "").strip().lower()
            if not host:
                return False
            try:
                parts = urlsplit(origin)
            except ValueError:
                return False
            return parts.scheme in ("http", "https") and parts.netloc.lower() == host

        def do_GET(self) -> None:  # noqa: N802
            parts = urlsplit(self.path)
            path = parts.path or "/"
            if path == "/favicon.ico":
                self.send_response(204)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            qs = parse_qs(parts.query)
            code = (qs.get("code") or [""])[0]
            if path in ("/", "/remote-setup"):
                status, page = manager.api_page(code)
                self._send_html(status, page)
            elif path == "/api/state":
                status, obj = manager.api_state(code)
                self._send_json(status, obj)
            else:
                self._send_json(404, {"ok": False, "error": "页面不存在"})

        def _drain_body(self, limit: int = MAX_POST_BYTES) -> None:
            """提前拒绝时把请求体读掉再回包，避免 keep-alive 连接残留未读数据被 RST 打断。"""
            try:
                length = int(self.headers.get("Content-Length") or "0")
            except ValueError:
                length = 0
            if 0 < length <= limit:
                try:
                    self.rfile.read(length)
                except Exception:
                    pass

        def do_POST(self) -> None:  # noqa: N802
            parts = urlsplit(self.path)
            path = parts.path or "/"
            if not self._same_origin_ok():
                self._drain_body()
                self._send_json(403, {"ok": False, "error": "跨站请求已拒绝"})
                return
            ctype = str(self.headers.get("Content-Type") or "").split(";")[0].strip().lower()
            if ctype != "application/json":
                self._drain_body()
                self._send_json(415, {"ok": False, "error": "请求格式需为 JSON"})
                return
            try:
                length = int(self.headers.get("Content-Length") or "0")
            except ValueError:
                length = -1
            if length < 0 or length > MAX_POST_BYTES:
                self._send_json(413, {"ok": False, "error": "请求内容过大"})
                return
            raw = self.rfile.read(length) if length else b"{}"
            try:
                payload = json.loads(raw.decode("utf-8"))
            except (ValueError, UnicodeDecodeError):
                self._send_json(400, {"ok": False, "error": "请求 JSON 无效"})
                return
            if not isinstance(payload, dict):
                self._send_json(400, {"ok": False, "error": "请求 JSON 无效"})
                return
            code = str(payload.get("code") or "")
            if path == "/api/test":
                status, obj = manager.api_test(code, payload)
            elif path == "/api/save":
                status, obj = manager.api_save(code, payload)
            else:
                status, obj = 404, {"ok": False, "error": "接口不存在"}
            self._send_json(status, obj)

    return Handler


def _error_page(message: str) -> str:
    safe = html.escape(message)
    return (
        "<!doctype html><html lang='zh-CN'><head><meta charset='utf-8'>"
        "<meta name='viewport' content='width=device-width,initial-scale=1,viewport-fit=cover'>"
        "<title>二维码已失效 · 松果灵宠</title>"
        "<style>body{margin:0;min-height:100vh;display:flex;align-items:center;justify-content:center;"
        "background:#0c1317;color:#e8f1f0;font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',sans-serif;padding:24px;box-sizing:border-box}"
        ".box{max-width:420px;background:#121d22;border:1px solid #24363f;border-radius:20px;padding:28px 24px;text-align:center;box-shadow:0 20px 60px rgba(0,0,0,.35)}"
        ".icon{width:54px;height:54px;margin:0 auto 14px;border-radius:16px;background:rgba(255,107,107,.14);color:#ff8d8d;display:flex;align-items:center;justify-content:center;font-size:26px;font-weight:700}"
        "h1{font-size:19px;margin:0 0 8px}p{margin:0;color:#93a8ad;font-size:14px;line-height:1.65}</style></head>"
        "<body><div class='box'><div class='icon'>!</div><h1>二维码不可用</h1><p>" + safe + "</p></div></body></html>"
    )


_PAGE_HTML = r"""<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1,viewport-fit=cover">
<title>远端配置 · 松果灵宠</title>
<style>
:root{--bg:#0b1216;--card:#121d22;--card2:#0f191e;--line:#24363f;--text:#e8f1f0;--muted:#93a8ad;--accent:#3ddc97;--amber:#f5b942;--red:#ff7b7b;--blue:#5bc8ff}
*{box-sizing:border-box}
body{margin:0;background:radial-gradient(1200px 500px at 50% -10%,#15313a 0%,var(--bg) 55%);color:var(--text);font-family:-apple-system,BlinkMacSystemFont,"Segoe UI","PingFang SC","Microsoft YaHei",sans-serif;min-height:100vh;padding:20px 16px 32px}
.wrap{max-width:460px;margin:0 auto}
.head{display:flex;align-items:center;gap:10px;margin-bottom:14px}
.logo{width:38px;height:38px;border-radius:12px;background:linear-gradient(145deg,#2f8f73,#1d5d54);display:flex;align-items:center;justify-content:center;font-size:19px;box-shadow:0 8px 20px rgba(0,0,0,.35)}
.head small{display:block;color:var(--accent);font-size:11px;letter-spacing:1.2px;font-weight:700}
.head b{font-size:17px}
h1{font-size:21px;margin:0 0 6px}
.sub{color:var(--muted);font-size:13px;line-height:1.6;margin:0 0 16px}
.card{background:var(--card);border:1px solid var(--line);border-radius:16px;padding:14px;margin-bottom:12px;box-shadow:0 14px 36px rgba(0,0,0,.25)}
.status{display:grid;grid-template-columns:1fr 1fr;gap:8px}
.stat{background:var(--card2);border:1px solid #1d2f37;border-radius:11px;padding:9px 10px;min-width:0}
.stat span{display:block;color:var(--muted);font-size:11px;margin-bottom:3px}
.stat b{display:block;font-size:13px;font-weight:600;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}
.badge{display:inline-block;padding:2px 8px;border-radius:999px;font-size:11px;font-weight:700;background:rgba(147,168,173,.15);color:var(--muted)}
.badge.on{background:rgba(61,220,151,.14);color:var(--accent)}
.badge.err{background:rgba(255,123,123,.14);color:var(--red)}
label{display:block;font-size:13px;font-weight:600;margin:12px 0 6px}
input{width:100%;background:#0b1419;border:1px solid var(--line);border-radius:11px;color:var(--text);font-size:16px;padding:12px 12px;outline:none;transition:border-color .15s,box-shadow .15s;font-family:inherit}
input:focus{border-color:var(--accent);box-shadow:0 0 0 3px rgba(61,220,151,.12)}
input::placeholder{color:#5e747b}
.hint{color:var(--muted);font-size:11.5px;line-height:1.5;margin:6px 2px 0}
.actions{display:flex;gap:10px;margin-top:16px}
button{flex:1;border:0;border-radius:12px;padding:13px 10px;font-size:15px;font-weight:700;font-family:inherit;cursor:pointer;transition:opacity .15s,transform .05s}
button:active{transform:scale(.985)}
button:disabled{opacity:.5;cursor:not-allowed}
.primary{background:linear-gradient(180deg,#42e3a3,#2bbf84);color:#06231a;box-shadow:0 8px 20px rgba(43,191,132,.22)}
.secondary{background:#17262d;color:#cfe0e2;border:1px solid var(--line)}
.msg{margin-top:12px;padding:11px 12px;border-radius:11px;font-size:13px;line-height:1.55;display:none;word-break:break-word}
.msg.ok{display:block;background:rgba(61,220,151,.12);border:1px solid rgba(61,220,151,.35);color:#9bf3cb}
.msg.err{display:block;background:rgba(255,123,123,.1);border:1px solid rgba(255,123,123,.35);color:#ffb3b3}
.msg.info{display:block;background:rgba(91,200,255,.1);border:1px solid rgba(91,200,255,.3);color:#b6e6ff}
.note{color:var(--muted);font-size:11.5px;line-height:1.6;margin:12px 4px 0}
.footer{text-align:center;color:#5c737a;font-size:11px;margin-top:16px}
</style>
</head>
<body>
<div class="wrap">
  <div class="head">
    <div class="logo">🌰</div>
    <div><small>PINEPET · REMOTE</small><b>松果灵宠</b></div>
  </div>
  <h1>连接远端服务器</h1>
  <p class="sub">填写远端服务器的域名或 IP，保存后板子会自动注册设备，并每 30 秒发送心跳保持在线。</p>

  <div class="card">
    <div class="status" id="statusBox">
      <div class="stat"><span>当前设备 ID</span><b id="curId">__DEVICE_ID__</b></div>
      <div class="stat"><span>当前设备名称</span><b id="curName">__DEVICE_NAME__</b></div>
      <div class="stat"><span>远端服务器</span><b id="curServer">__SERVER__</b></div>
      <div class="stat"><span>注册状态</span><b><span id="curState" class="badge">未配置</span></b></div>
    </div>
  </div>

  <div class="card">
    <form id="form" autocomplete="off" onsubmit="return false">
      <label for="server">远端服务器地址</label>
      <input id="server" value="__SERVER__" placeholder="例如 bridge.example.com 或 192.168.1.10:17900" spellcheck="false" inputmode="url">
      <div class="hint">支持域名、IP、host:port 或 https://域名；不写协议默认 http://，不要带路径。</div>

      <label for="device_id">设备 ID（服务器端唯一）</label>
      <input id="device_id" value="__DEVICE_ID__" maxlength="__MAX_ID__" placeholder="例如 a 或 board-a" spellcheck="false" autocapitalize="off">
      <div class="hint">1~__MAX_ID__ 位字母、数字、下划线、点或短横线；同一 ID 不可被其他设备占用。</div>

      <label for="device_name">设备名称（服务器端唯一）</label>
      <input id="device_name" value="__DEVICE_NAME__" maxlength="__MAX_NAME__" placeholder="例如 果仔-a">
      <div class="hint">最多 __MAX_NAME__ 个字符，大小写不敏感；与其他板子重名会被服务器拒绝。</div>

      <div class="actions">
        <button type="button" class="secondary" id="btnTest">仅测试连接</button>
        <button type="button" class="primary" id="btnSave">测试并保存</button>
      </div>
      <div id="msg" class="msg"></div>
    </form>
  </div>
  <p class="note">说明：当前远端注册接口未启用鉴权，仅适合可信网络/内网测试环境；服务器端会保证每个设备 ID 与设备名称唯一。保存后板端 Agent 立即生效。</p>
  <div class="footer">松果灵宠 · PineaPet × DeviceBridge</div>
</div>
<script>
(function(){
  var code = "__CODE__";
  var busy = false;
  var $ = function(id){ return document.getElementById(id); };
  var btnTest = $("btnTest"), btnSave = $("btnSave"), msg = $("msg");
  function show(kind, text){ msg.className = "msg " + kind; msg.textContent = text; }
  function setBusy(v){ busy = v; btnTest.disabled = v; btnSave.disabled = v; }
  function body(extra){
    var b = {code: code, server: $("server").value.trim(), device_id: $("device_id").value.trim(), device_name: $("device_name").value.trim()};
    for (var k in extra) b[k] = extra[k];
    return b;
  }
  async function post(path, payload){
    setBusy(true);
    try {
      var res = await fetch(path, {method:"POST", headers:{"Content-Type":"application/json"}, body:JSON.stringify(payload)});
      var data = {};
      try { data = await res.json(); } catch(e) { data = {ok:false, error:"服务器返回格式异常"}; }
      return data;
    } catch(e) {
      return {ok:false, error:"请求板子失败，请确认手机与板子在同一网络"};
    } finally { setBusy(false); }
  }
  async function runTest(){
    if (busy) return;
    show("info", "正在连接远端服务器并检查 ID / 名称唯一性…");
    var data = await post("/api/test", body({}));
    if (!data.ok) { show("err", (data.error || "测试失败") + (data.code ? " [" + data.code + "]" : "")); return; }
    show("ok", data.message || "连接成功");
  }
  async function runSave(){
    if (busy) return;
    show("info", "正在测试并保存到板子…");
    var data = await post("/api/save", body({}));
    if (!data.ok) { show("err", (data.error || "保存失败") + (data.code ? " [" + data.code + "]" : "")); return; }
    var kind = data.remote && data.remote.registered ? "ok" : "info";
    show(kind, data.message || "已保存");
    if (data.config) {
      $("curId").textContent = data.config.device_id;
      $("curName").textContent = data.config.device_name;
      $("curServer").textContent = data.config.server;
    }
    var st = $("curState");
    if (data.remote && data.remote.registered) { st.textContent = "已注册在线"; st.className = "badge on"; }
    else { st.textContent = "已保存，待重试"; st.className = "badge err"; }
    $("server").disabled = true; $("device_id").disabled = true; $("device_name").disabled = true;
    btnTest.disabled = true;
    btnSave.textContent = "已保存 ✓";
  }
  async function loadState(){
    try {
      var res = await fetch("/api/state?code=" + encodeURIComponent(code));
      var data = await res.json();
      if (!data.ok) return;
      var r = data.remote || {};
      var st = $("curState");
      if (r.registered) { st.textContent = (r.online ? "已注册在线" : "已注册"); st.className = "badge on"; }
      else if (r.configured) { st.textContent = "注册失败，重试中"; st.className = "badge err"; }
      else { st.textContent = "未配置"; st.className = "badge"; }
      if (r.last_error) { show("err", "当前注册错误：" + r.last_error); }
    } catch(e) {}
  }
  btnTest.addEventListener("click", runTest);
  btnSave.addEventListener("click", runSave);
  ["server","device_id","device_name"].forEach(function(id){
    $(id).addEventListener("keydown", function(e){ if (e.key === "Enter") { e.preventDefault(); runSave(); } });
  });
  loadState();
})();
</script>
</body>
</html>
"""