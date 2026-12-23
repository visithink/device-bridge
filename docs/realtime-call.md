# 实时 AI 通话（实时语音对话）

板端「松果灵宠」的 **AI 通话**：和宠物打电话式的连续语音对话——不是按住说话的分段识别，而是持续把麦克风音频流推给云端 omni 模型（`minicpm-o5-realtime`，FC 双工 v5），模型边听边说，语音实时回落播放。

## 入口

首页 → 右下角「更多」→ 抽屉第一行「**AI 通话**（实时语音对话 · 能打断 · 边聊边动手）」。

通话页（全屏模态，640×480）：

- 顶部：`实时 AI 通话`、计时 + 状态（`我在听` / `我在说` / `正在接通…` / `出错了`）
- 中间：呼吸圈 + 宠物形象，颜色随状态切换（青绿=听，琥珀=说，红=错误）
- 字幕卡：显示本轮对端最后一句识别/回复文本
- 底部：`静音`、`挂断`

通话中底部 Tab 与其它抽屉全部被拦截，避免误触切页；挂断后回到首页，本轮完整一句对话写入「对话」历史（标题 `实时通话`）。

## 前置条件

1. 板端 `device_bridge` Agent 在运行（`python3 -m dbridge.cli agent`，端口 17800）。
2. `/root/devicebridge/agent.json` 的 `ai.enabled=true` 且 `/root/devicebridge/ai.key` 有个人 Key（与文字对话、TTS 共用同一把 Key）。
3. 板端 Python 需要 `aiohttp` 与 `websockets`（出厂 MaixCAM2 镜像已带；`websocket` 包不需要）。
4. 首次通话会在板上生成音色参考 `/root/devicebridge/pet/voice_ref.wav`（用 VoxCPM2 合成一句「你好，我是小宠物。」再重采样到 16 kHz）。生成失败只会退回纯文字通话，不阻塞通话本身。

## 协议要点（实现对照 `dbridge/pet_realtime.py`）

- 地址：`wss://api.modelbest.cn/v1/realtime?model=minicpm-o5-realtime&mode=audio`
- 握手后先收到 `session.queue_done`，必须回 `session.init`：`fc_duplex: true`、`protocol_version: "5"`、`system.segments`、`generate_audio`、`tts_prompt_audio`（**`generate_audio=true` 时音色参考必填**：整段 16 kHz 单声道 WAV 的 base64，服务端不重采样）、`config.decoding_policy: "constrained_decoding"`。
- 上行：`input.append`，每个 Unit 恰好 1 秒 16 kHz 单声道 float32 base64；**没说话也必须按实时节奏发静音**，否则会话被判超时。
- 下行（FC 路径）：`response.spoken.delta`（text + 24 kHz float32 audio）、`response.spoken.end`（`slot_eos|slot_end|turn_eos|listen`）、`response.unit.started`、`response.unit.committed`、`response.think.*`、`response.tool_call.*`、`response.non_spoken.end`、`response.warning`。
  `response.output.delta` 属普通双工路径，代码里保留兼容分支。
- 工具回填：`input.tool_result` / `input.standalone_event`；通话的系统提示词已声明宠物能操作板子（文件/进程/GPIO/Shell 等，受 `pet.permission_mode` 约束）。

## 后端接口（`POST /pet/action`）

| op | 说明 |
| --- | --- |
| `call_start` | 建立实时会话，返回 `{ok, call}`；事件 `call_started`（带 `voice: true/false`） |
| `call_feed` | `{pcm: base64}` 推一段 16 kHz PCM16（内部按 1 秒 Unit 切片、补静音） |
| `call_take` | 取事件队列：`state` / `audio`（`pcm_b64`，24 kHz S16）/ `text` / `turn_end` / `error` |
| `call_stop` | 结束会话（幂等），事件 `call_ended` |
| `call_status` | `{alive, state, model, mode, sent_units, recv_chunks, last_text}` |

前台每 0.12 s `call_take` 一次；音频直接写入常驻 `aplay` 进程（`-D plughw:0,1 -t raw -f S16_LE -r 24000 -c 1`），避免每句重启播放器造成爆音。

## 已知限制

- **半双工**：宠物在说（`state=speaking`）时前台暂停送麦，防止喇叭回声自激；此时大声插话不会立即打断，等它说完这一句再进入拾音。真打断需要 AEC，尚未做。
- 网络要求稳定；断线时通话页进入 `出错了` 并显示原因（`call_voice_skip` / `error` 事件可见具体信息）。
- 音色参考的合成文案对内容策略敏感：`你好呀，我是你的小宠物。` 会被云端 400 拒绝，因此代码固定用 `你好，我是小宠物。`；换文案必须在板上实测。
- 通话与「画面」Tab 的麦克风/摄像头资源互斥，通话开始前会先停掉录音与旧播放。

## 自测

```powershell
# 后端纯逻辑 + 假传输层（桌面可跑，需要 aiohttp 的用例在无 aiohttp 环境会 skip）
python -B -m unittest test_realtime

# 板 A 实屏端到端：更多 → AI 通话 → 假麦克风喂合成语音 → 收云端语音 → 静音/挂断
python -B skills/maixpy/scripts/maixpy_skill/cli.py run .maixpy/live_test_call.py
```

实屏证据（板 A，真实云端会话）：

| 状态 | 图 |
| --- | --- |
| 更多抽屉入口 | `docs/images/pet33-live-call-entry.jpg` |
| 我在听 | `docs/images/pet33-live-call-listening.jpg` |
| 我在说 | `docs/images/pet33-live-call-speaking.jpg` |

板 A 实测结论：10 项检查全通过——入口正确、会话连通（`listening`）、云端回话（收到文本 + 24 kHz 语音）、静音可切换、通话中 Tab 被拦截、挂断后后台 `alive=false`、无 fatal、无残留 busy 标记。
