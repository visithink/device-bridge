# 远端配置与公网 Hub 部署（PineaPet 3.3）

设备端在「松果灵宠 → 更多 → 远端配置」扫码填写远端服务器域名/IP、设备 ID、设备名称（也可用 CLI `remote-config`）。板端 Agent 将 `remote_url` 保存到 `/root/devicebridge/agent.json` 并热更新，每 30 秒向服务器 `POST /remote/register` 发送幂等心跳（`{"device_id": "...", "name": "..."}`）。

## 服务器端规则（当前版本暂不做鉴权）

- `POST /remote/register`：`device_id` 全局唯一；`name` 全局唯一且大小写不敏感（`果仔A` 与 `果仔a` 同名）。成功 `200`；ID 被其他名称占用 `409 device_id_conflict`；名称被其他 ID 占用 `409 name_conflict`；同 ID 同名重复注册幂等并刷新 `last_seen`。
- `GET /remote/devices`：列出全部注册设备；`GET /remote/devices/<id>`：查询单台（不存在 404）。90 秒内有心跳为 `online`。
- 注册表持久化到 `hub.json` 的 `registry_file`（相对路径按 hub.json 所在目录解析；省略时默认在 `log_file` 同目录的 `devices.json`）。`hub.json` 允许 `devices: {}` 空表。
- `/remote/config` 仅允许回环地址（非 loopback 返回 403），设备配置只能从板端或本机扫码/CLI 修改。
- **安全提醒**：`/remote/register`、`/remote/devices*` 免鉴权，仅适合可信内网或临时公网验证。公网长期使用请加 HTTPS、限流与来源访问控制；后续再接入设备 token。

## 最小部署步骤

1. 复制 `dbridge/` 目录（仅标准库）到服务器，例如 `/opt/device-bridge/dbridge`。
2. 创建 `/opt/device-bridge/hub.json`：

```json
{
  "bind": "0.0.0.0",
  "port": 17900,
  "token": "change-me-random",
  "devices": {},
  "use_tunnels": false,
  "registry_file": "/var/lib/dbridge/devices.json"
}
```

`token` 只用于 Hub `/call`，可随机生成，与远端注册无关。

3. 启动（systemd 示例：`WorkingDirectory=/opt/device-bridge`，`ExecStart=/usr/bin/python3 -m dbridge.cli hub --config /opt/device-bridge/hub.json --no-tunnels`）：

```bash
cd /opt/device-bridge && python3 -m dbridge.cli hub --config hub.json --no-tunnels
```

4. 放行 `17900/tcp`，`curl http://<服务器IP>:17900/remote/devices` 应返回 `{"ok": true, ...}`。
5. 配置设备（任选一种）：
   - 板端：`松果灵宠 → 更多 → 远端配置` 扫码，填服务器地址（如 `bridge.example.com:17900` 或 `1.2.3.4:17900`，省略协议默认 `http://`）、设备 ID、设备名称 →「测试并保存」。
   - CLI：

```powershell
python -B device_bridge/dbridge/cli.py remote-config --config .maixpy/device_bridge.direct.dev.json --device a --server bridge.example.com:17900 --name 果仔A
python -B device_bridge/dbridge/cli.py remote-config --config .maixpy/device_bridge.direct.dev.json --device a --server bridge.example.com:17900 --name 果仔B
python -B device_bridge/dbridge/cli.py remote-config --config .maixpy/device_bridge.direct.dev.json --device a --clear
```

CLI 先做连通性与唯一性预检，通过后热更新并立即注册；冲突返回非零且不改原配置。

## 设备端接口

`POST /pet/action` 仅本机回环可调：`remote_setup_begin` / `remote_setup_status` / `remote_setup_cancel`（可带 `expected_code` 精确取消，旧码取消不会误杀新会话）/ `remote_set` / `remote_clear` / `remote_status`。`GET /health` 返回 `remote_url` 与 `remote` 快照。