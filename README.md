# DeviceBridge × 松果灵宠：两台 MaixCAM2 同步互调 + 桌面宠物 Agent

> **2026-12-24 更新 · PineaPet 3.7 云端实时生图 / 场景导演（V3）**：陪伴页舞台从本地四季场景升级为可随时请云端导演画**整幅含宠物的 16:9 场景图**覆盖展示——语音/文字说「用 AI 画一个雪夜小木屋 / 把场景换成樱花树下野餐 / 关掉 AI 场景」，或点首页右上「更多 → AI 场景」抽屉选「AI 即兴来一张」/ 三个预设（雪夜小木屋、樱花树下野餐、夏夜萤火虫），也可由云端 Agent 调 `pet_scene(action="ai_scene", idea="…")` 触发。后台新增 `dbridge/pet_scene_ai.py`（纯标准库）：先让云端 LLM 当「云端场景导演」输出 `{title, caption, prompt}`（失败/无 Key 自动退回本地模板），再调用 OpenAI 兼容 `POST {endpoint}/images/generations` 出图（共用服务地址/Key，板端「AI 设置」新增可选「生图模型」输入框 `image_model`，默认 `1024x576`；兼容 `b64_json` 与 `url` 下载、校验 JPEG/PNG 与 12MB 上限，网关不认 `response_format`/`size` 时仅 400/422 逐级精简重试）；图片原子落盘到 `<状态目录>/scenes/ai_scene_<id>.<jpg|png>`，默认每日 10 张、冷却 3 秒、TTL 90 分钟、磁盘保留最新 6 张；`scene_auto: true` 可开启低频自动导演（默认关闭，每天 3 次、间隔 30 分钟，仅前台在用且非静音/非对话/非绘制中触发）；失败/中断退额度、进程重启遗留 `generating` 标为错误、切本地主题/雪人互动时自动静默收起。前台 `main.py` 在舞台底图层将 AI 图按 path 懒加载缩放为 612×340 铺满舞台（Dock/状态条/经验线仍在其上），AI 激活时跳过本地精灵/雪人/天气但保留粒子，顶栏中部显示「AI 场景」/「AI 绘制中…」紫色胶囊，收到 `ai_generating / ai_scene / ai_scene_error / ai_scene_clear` 事件更新气泡与状态，过期/加载失败 4 秒冷却后自动回 3.6 本地四季主题；「更多」抽屉新增第 8 个瓦片「AI 场景」（保持 4 列 2 行不增高），点开为「AI 场景导演」二级抽屉（未配置/缺生图模型 → 去 AI 设置引导；就绪 → 即兴+三预设+收起；绘制中 → 进行中卡片）。验证：前台 `pineapet/test_pet_ui.py` **82 项通过**、后台全量 **219 项通过（skipped=1）**（新增 `AiSceneV37Tests` 5 项 + `SceneAiV37Tests` 6 项，覆盖状态配额 TTL、导演兜底、生图参数重试、工作线程成功/失败/收起、语音快车道、`pet_scene` schema、生图模型校验与 CLI 字段保留）；**板 A 已部署并实屏端到端 20/20 PASS**（启动 3.7 布局+后台 `scene.ai` 快照、更多 8 瓦片含 `t_aiscene`、缺生图模型时抽屉引导去 AI 设置且后台明确拒绝不发起云端请求、真机加载示例图覆盖舞台并显示「AI 场景」胶囊、收起回本地季节场景），实屏见 [`docs/images/pet37-ai-stage.jpg`](docs/images/pet37-ai-stage.jpg)、[`docs/images/pet37-aiscene-sheet.jpg`](docs/images/pet37-aiscene-sheet.jpg)、[`docs/images/pet37-ai-cleared.jpg`](docs/images/pet37-ai-cleared.jpg)，UI 预览拼图见 [`docs/images/pet37-ui-preview.jpg`](docs/images/pet37-ui-preview.jpg)。**说明**：板 A 当前尚未配置生图模型名，真实云端导演+生图链路仅在本地单测用 mock/本地 HTTP 服务验证；在「更多 → AI 设置」填入服务商可用的 OpenAI 兼容生图模型后即可实际生成（板 A 的 AI 设置当前显示「已连接对话模型，但还没填生图模型」）。


> **2026-12-24 更新 · PineaPet 3.5.1 舞台背景铺满（消除陪伴页空置感）**：陪伴页 612×340 舞台不再只画纯色面板 + 356×204 精灵小框，改为**整块舞台铺满夜晚松果森林空地场景**：每个成长形态一张 `assets/stage_<form>.jpg`（星空/弯月/远山松林/左右大松树/枝头挂灯与星饰松果/顶部 8 颗串灯/苔藓草地花草蘑菇/左下松果篮/右下木路牌/萤火虫与随形态主题色变化的中央光环与能量环）；72 张精灵图 `s_<form>_<face>_<pose>.jpg` 与舞台底图由同一张 3× 超采样母图按同一坐标裁切、像素对齐，仍是不透明 RGB JPEG（无运行期 alpha 依赖、不增加每帧绘制次数），圆角与 1px 描边烘焙进底图，精灵视口边框已去掉；`_render_home_stage_base` 按当前形态铺背景、素材缺失自动退回纯色卡片。本地验证：`pineapet/test_pet_ui.py` **70 项通过**（test_33/test_34 增 `stage_<form>.jpg` 安装包资产断言与 `(14,46,612,340)` 铺满绘制断言）；板 A 实屏端到端 **13/13 PASS**（`PET8_E2E_PASS`，`version=3.5.1`，全程无接缝且 3.5 滑动/抽屉/退出交互不回退），实屏图见 [`docs/images/pet351-live-01_home.jpg`](docs/images/pet351-live-01_home.jpg)、[`docs/images/pet351-live-02_swipe_chat.jpg`](docs/images/pet351-live-02_swipe_chat.jpg)、[`docs/images/pet351-live-08_more_sheet.jpg`](docs/images/pet351-live-08_more_sheet.jpg)，29 状态预览拼图见 [`docs/images/pet351-ui-contact-sheet.png`](docs/images/pet351-ui-contact-sheet.png)。
>
> **2026-12-24 更新 · PineaPet 3.5 小屏 UI 简化（隐藏底栏，左右滑动切页）**：640×480 去掉底部 46px 的 6 个 Tab 导航栏，6 个页面（陪伴 / 对话 / 画面 / 工具 / 定时 / 设备）改为在屏幕非控件区**左右滑动翻页**（横向位移 ≥56px、横向占优、按下 ≤1.2s；切页后 200ms 防误触；首尾不循环），底部只留 28px 滑动指示条（‹、6 个圆点、当前页名、›），圆点两侧箭头热区可点按翻页；顶栏 42→36px 去掉「设备桥 / 退出」大按钮；状态条 6 项→4 项（饱食 / 心情 / 精力 / 亲密），EXP 改为舞台底缘 4px 细线；舞台由 222px 放大到 **340px**；「喂食 / 玩耍 / 训练 / 睡觉」收进舞台底部悬浮 Dock（4 个 56px 圆形键 + 264px 按住说话长条），点击仍弹原操作抽屉；底部大「更多」键缩成舞台右上「更多」小胶囊（与「档案」并列），「退出应用」移入「更多」抽屉第 7 个瓦片；对话 / 实时画面 / 工具 / 定时 / 设备页整体为滑动条让位，正文热区全部收在 y≤420。本地验证：`pineapet/test_pet_ui.py` **70 项通过**（新增 `SwipeNavigationTests` 6 项：翻页顺序与边界、位移/斜率/长按时长阈值、松手坐标兜底、控件与宠物不触发滑动、200ms 防误触、箭头/指示条渲染），后台回归 **178 项通过**（1 项按环境跳过）；板 A 实屏端到端 **13/13 PASS**（`PET8_E2E_PASS`：无 TAB_RECTS 新几何、真实横向滑动手势 陪伴⇄对话、›/‹ 箭头翻到画面/工具/定时/设备并刷新设备桥、末页边界不循环、更多抽屉 7 瓦片含退出应用、Dock 喂食键只弹抽屉不发请求、退出清 busy），实屏图见 [`docs/images/pet35-live-01_home.jpg`](docs/images/pet35-live-01_home.jpg)、[`docs/images/pet35-live-02_swipe_chat.jpg`](docs/images/pet35-live-02_swipe_chat.jpg)、[`docs/images/pet35-live-08_more_sheet.jpg`](docs/images/pet35-live-08_more_sheet.jpg)，29 状态预览拼图见 [`docs/images/pet35-ui-contact-sheet.png`](docs/images/pet35-ui-contact-sheet.png)。
>
> **2026-12-23 更新 · PineaPet 3.4 + 实时 AI 通话 + 语音 Agent 可靠性修复**：① **实时 AI 通话**——首页「更多 → AI 通话」（或语音说“打电话 / 语音通话”）进入全屏通话模态，双工实时语音对话（见 [`docs/realtime-call.md`](docs/realtime-call.md)）。② **宠物会自己生活**——后台常驻「主动生活引擎」（云端 LLM 自省 + 本地规则兜底），每天深夜自己写日记；「档案」抽屉可看日记 / 成就 / 周报并导出成长档案；「AI 设置」抽屉新增「全链路自检」。③ **语音 Agent 可靠性**（本次修复“语音让设定时任务、打开其他 app 却没成”）：本机主人走 `_run_brain` 时先过**确定性快车道**（定时任务增/查/删、自定义工具、打开/切换/列举应用直接本地执行，0.2 秒内回执，不依赖模型自觉）；收紧定时指令正则（“我每天 8 点上班”不再误判为定时任务，`daily` 时间校验 00:00–23:59，标题清洗为「闹钟响啦」）；应用区新增 `APP_SPOKEN_ALIAS` 中英文别名表（说“设备桥 / 设置 / 应用商店 / 相机…”即可 `board_apps switch`）与「打开其他 app」总览回复；`board_apps list` 结果压缩后喂给模型（58 个应用完整进 3200 字预算）；LLM 分支加 **claim-guard**——模型只回文字没调工具时追加一次「【系统校验】」纠正并重试，且只有真的执行过 `switch` 才算已打开；系统提示词强化“没调用工具不许说已设置 / 已打开”。④ **前台语音队列**：忙时说话不再丢弃（`queued_chat` 只留最新一条，忙完自动接上）、录音不再被后台忙碌阻塞、没听清的 ASR 给出友好提示、回复到达立即替换「思考中…」气泡。⑤ **健壮性**：`/pet/action` 等 JSON 响应遇 `bytes` 等不可序列化值时以 `default=str` 兜底；AI 设置 / 远端配置的配对页在 403/415 提前拒绝前先消费请求体，避免 HTTP/1.1 连接被 RST 打断（Windows/移动端浏览器更稳）。⑥ **验证**：后台回归 **164 项通过**（1 项按环境跳过，新增 `test_46` 快车道、`test_47` claim-guard 一次纠偏 / 两次纯文字如实采用、`test_48` list 压缩与 switch 事件），前台 `test_pet_ui.py` **62 项通过**（新增 5 项忙时排队 / 空 ASR / 气泡替换）；板 A 实屏端到端 **8/8 PASS**（`VOICE_AGENT_E2E_PASS`：语音“设置定时任务，每天早上 7 点叫我起床”→“定好啦！每天 07:00 提醒你「闹钟响啦」”并落库；忙时排队→“打开其他 app”自动接上回 58 个常用应用总览；空 ASR 提示“没听清”；语音“打开应用商店”→ `switch_app=app_store`；后台“打开设置”→ `board_apps switch settings`；LLM 闲聊正常），实屏图见 [`docs/images/pet34-live-voice-schedule.jpg`](docs/images/pet34-live-voice-schedule.jpg)、[`docs/images/pet34-live-voice-apps.jpg`](docs/images/pet34-live-voice-apps.jpg)。
>
> **2026-12-23 更新 · PineaPet 3.3 远端配置（扫码设置 + 公网设备注册表）**：板端「更多 → 远端配置」抽屉（未配置自动生成一次性二维码，临时端口手机/电脑配置页填写远端服务器域名/IP、设备 ID、设备名称，测试并保存后热更新并立即注册；已配置显示注册/在线状态与 30 秒心跳）＋ 设备端 CLI `remote-config` ＋ 服务器端唯一 ID/名称注册表（`/remote/register`、`/remote/devices`、`/remote/devices/<id>`，409 `device_id_conflict` / `name_conflict`，持久化 `registry_file`，**当前免鉴权仅建议可信网络/临时公网验证**）。可独立部署 Hub：`python3 -m dbridge.cli hub --config hub.json --no-tunnels`（部署步骤与接口说明见 [`docs/remote-config.md`](docs/remote-config.md)）。后台回归 129 项、前台 `test_pet_ui.py` 45 项、24 个 UI 预览通过；板 A 已部署并完成真机验证（注册/配置 14/14、实屏 9/9，实屏图见 [`docs/images/pet33-live-remote-pair.jpg`](docs/images/pet33-live-remote-pair.jpg)、[`docs/images/pet33-live-remote-connected.jpg`](docs/images/pet33-live-remote-connected.jpg)）；说明见 [`pineapet/README.md`](pineapet/README.md)。
>
> **2026-12-23 更新 · PineaPet 3.2 扫码配对配置 AI Key**：板端「更多 → AI 设置」抽屉展示一次性二维码与 6 位配对码（5 分钟有效、关闭即取消）；手机/电脑打开配对页选服务商（ModelBest / OpenAI / DeepSeek / 自定义）、填 Endpoint/模型/API Key，**先真实测试连接再原子保存**（`ai.key` 0600，不重启 Agent 热更新 `agent.json`），板端立刻切到「已连接」；也可在抽屉里重新生成或清除 Key。安全边界：同源 JSON POST、CSP 禁止外部资源、Key 不回显/不写日志/不进模型上下文、失败回滚旧 Key、保存后自动关临时端口。后台 `test_ai_setup.py` 11 项 + 回归 118 项、前台 `test_pet_ui.py` 41 项通过；板 A 已部署 3.2.0 并完成真机验证（后台配对页 16/16、实屏 10/10，实屏图见 [`docs/images/pet32-live-ai-pair.jpg`](docs/images/pet32-live-ai-pair.jpg) 与 [`docs/images/pet32-ui-contact-sheet.png`](docs/images/pet32-ui-contact-sheet.png)）。实现与安全说明见 [`pineapet/README.md`](pineapet/README.md)。
>
> **2026-12-23 更新 · PineaPet 3.1 底部抽屉交互**：陪伴页的「喂食 / 玩耍 / 训练 / 睡觉」4 个照顾键改为点击后从底部弹出对应**操作抽屉**（选具体选项才发请求），「拍照 / 识图 / 串门社交 / 好友来信 / 委派对端 / 朗读」收进「更多」抽屉（2×3 大瓦片 + 二级抽屉），舞台右上角新增「档案」胶囊；抽屉模态独占触摸（点面板外或 `×` 关闭、不误触底部 Tab），语音说“打开档案 / 更多操作”可直接拉起，照顾/改名结果即时回填四维与 `resting`/名字。3.1.0 已装到板 A 并完成 13/13 实屏验证（见文末），设计预览见 [`docs/images/pet31-ui-contact-sheet.png`](docs/images/pet31-ui-contact-sheet.png)。
>
> **2026-12-23 更新 · 已合并为单一应用（PineaPet 3.0）**：原「设备桥」前台应用（`device_bridge`）与「松果灵宠」（`pineapet`）已合并为一个应用 `pineapet`，**一块板首页只保留一个「松果灵宠」图标**，后台仍是同一个 `dbridge` 常驻 Agent。设备桥的全部能力（测试连通 / 系统信息 / 对端拍照 / 补光灯 / AI 互聊 / 问对端 AI / 刷新状态）并入灵宠的第 6 个 Tab「设备」：点顶栏「设备桥」按钮，或说“打开设备桥 / 测试连通 / 对端拍照 / 给对端补光 / 问对端AI：你好”直达，不再需要切换应用。`app/` 目录（DeviceBridge 前台 2.1）保留作历史参考，不再单独安装；玩法、6 Tab 小屏 UI 与真机验收见 [`pineapet/README.md`](pineapet/README.md)。

让两块 MaixCAM2 像调用本地函数一样同步调用对方设备上的工具，支持两种连接方式：

- **同网直连（推荐）**：两块板连接同一个 Wi-Fi/热点并可互相访问时，板端 Agent 直接调用对端，**不需要电脑 Hub、SSH 隧道，也不需要在电脑上常驻任何程序**。
- **电脑中继**：两块板不在同一网络、彼此不可达时，由电脑 Hub + SSH 隧道中转。

现在提供**板端可视化应用**：装到两块板子的首页后，直接点按钮或按住麦克风说中文（如“测试一下”“看下系统信息”“拍张照片”“开灯”），即可同步调用对端工具，不用再敲命令。

还支持**AI 对话互通**：每块板可配置一个 OpenAI 兼容的 AI 助手，点「AI互聊」让两个 AI 助手自动交替对话 2 轮，或按住麦克风说“问对端AI：你好”，把问题经直连发给对端 AI 并显示回复。

## 同网直连模式（推荐，不需要中继 PC）

前提：

- 两块板都连接到**同一个 Wi-Fi 或手机热点**，并处于同一网段、能互相访问（部分路由器/热点开启“AP 隔离/客户端隔离”时会阻断板间访问）。
- 电脑能免密 SSH 到两块板（仅用于安装/更新；运行时电脑可以关机）。

### 1. 生成直连配置

```powershell
# 情况 A：电脑也在同一个 Wi-Fi/热点，直接用两块板的局域网 IP
python -B device_bridge/dbridge/cli.py direct-init --a-host <板A局域网IP> --b-host <板B局域网IP>

# 情况 B：电脑通过 USB 登录两块板，但两块板通过手机热点互通
python -B device_bridge/dbridge/cli.py direct-init --a-host 10.145.25.1 --b-host <板B的USB地址> --a-lan <板A的热点IP> --b-lan <板B的热点IP>
```

- `--a-host` / `--b-host`：电脑 SSH 登录板子的地址（USB 或局域网地址）。
- `--a-lan` / `--b-lan`：**两块板互相访问用的地址**；省略时默认同 `--a-host` / `--b-host`。
- 生成 `.maixpy/device_bridge.direct.json`（`mode: direct`，随机 token，权限 0600）：
  - `a` 的直连地址为 `http://<a-lan>:17800`，`b` 的直连地址为 `http://<b-lan>:17800`；
  - 允许 `a <-> b` 互调，最大嵌套深度 3。

### 2. 一键下发并安装应用（不启动 Hub）

```powershell
python -B device_bridge/dbridge/cli.py direct-setup --config .maixpy/device_bridge.direct.json
```

`direct-setup` 会依次完成：给两块板下发直连模式 Agent（`bind: 0.0.0.0`、写入对端 `peers` 地址与 `allowed_callers`，并带上默认的 `ai` 助手配置）并启动 → 安装板端「设备桥」应用。**之后日常使用不需要电脑，也不需要 `up`。**

### 3. 配置 AI 助手个人 Key（使用 AI 对话互通时需要）

```powershell
python -B device_bridge/dbridge/cli.py set-ai-key --config .maixpy/device_bridge.direct.json --device all
```

命令会在终端用**不回显**方式提示输入个人 API Key，写入两台板子的 `/root/devicebridge/ai.key`（权限 0600），**不打印 Key，也不把 Key 写进 agent.json 或日志**。Key 可随时重跑本命令覆盖，不需要重新 deploy。

默认 `ai` 配置（可在配置文件的 `ai` 段覆盖，修改后重新执行 `direct-setup` 或 `deploy`）：

- `endpoint`: `https://api.modelbest.cn/v1`（自动拼接 `/chat/completions`，也支持直接写完整地址）
- `model`: `MiniCPM5-1B`，`timeout_ms`: 30000，`max_tokens`: 220，`temperature`: 0.7
- `system_prompt`: 默认包含本机设备 ID 与对端设备 ID，要求中文简洁回复；也可用 `ai.system_prompts.a` / `ai.system_prompts.b` 分别为两块板定制

### 4. 在板子上使用

两块板分别从首页打开「设备桥」：

- 顶部状态灯变为 `本机 A`、`链路`、`对端 B`：绿色在线、红色离线、黄色检测中。
  - `链路` 表示本机 Agent 到直连对端 Agent 的局域网链路是否可达；
  - `对端` 表示最近一次同步调用是否成功。
- 点「测试」或说“测试一下”，对端图标变绿即表示双向直连调用正常。
- 语音指令、按钮、拍照预览、AI 对话与中继模式完全一致。

> 如果两块板在不同网络下，或者所处 Wi-Fi/热点禁止设备互访，请改用下面的「电脑中继模式」。

## 板端可视化应用（推荐用法）

### 一条命令完成配置

前提：电脑能免密 SSH 到两块板（USB 或局域网地址均可），已按所选模式生成配置（`direct-init` 生成直连配置，`init` 生成中继配置）。

同网直连模式：

```powershell
python -B device_bridge/dbridge/cli.py direct-setup --config .maixpy/device_bridge.direct.json
```

电脑中继模式：

```powershell
python -B device_bridge/dbridge/cli.py setup --config .maixpy/device_bridge.json
```

两种模式都会完成：

1. 把 `dbridge` Agent 下发到两块板并启动（`deploy --device all`）；
2. 把 `device_bridge/app/` 安装到两块板的 `/maixapp/apps/device_bridge/`，并运行 `gen_app_info.py` 刷新首页（`install-app --device all`）；
3. 仅中继模式会执行第 3 步：在电脑后台启动 Hub 与 SSH 隧道（`up`），关闭终端后仍保持运行；直连模式到此结束，不需要电脑常驻。

完成后在板子首页点「设备桥」图标即可打开应用；中继模式可用电脑端 `status` 查看状态、`down` 停止后台 Hub。

### 应用界面能做什么

- 顶部状态灯：`本机 A`、`链路`（中继模式显示 `中继 PC`）、`对端 B`，绿色在线 / 红色离线 / 黄色检测中。顶栏还新增琥珀色「宠物」胶囊按钮，点击直接跳到「松果灵宠」应用。
- **2.0 小屏布局（面向 640×480 触屏）**：左侧预览卡放大到 368×222、结果卡精简为 122 高；右侧单列操作区：`按住说话` 212×96 → `AI 互聊 ›` 主按钮 212×62 → 2×2 功能键（`测试`/`信息`/`拍照`/`刷新` 各 102×56，上下两排）→ 单键 `补光灯` 212×46（圆点指示开关状态，点按一次切换，失败自动回滚）→ `退出应用` 212×40。所有主操作热区高度 ≥46px，且热区两两不重叠；`device_bridge/tools/render_preview.py` 可在电脑端渲染 4 个状态的真实界面预览（`tools/previews/db_ui_contact_sheet.png`）。
- AI 对话互通：
  - 点「AI互聊」：本端 AI 先生成一句开场白，经直连发给对端 `ai.chat`，对端 AI 回复后再来回 2 轮，最终显示 `AI 互聊完成 · 2 轮` 和对端最后一句回复。
  - 按住麦克风说“问对端AI：你好”：本端离线语音识别出文字后，经直连调用对端 AI，在「最近操作」显示 `对端 b 的 AI 回复` 与回复内容；本机保留最近 8 条问答上下文，可接着说“再来一次”重复上一问。
  - 也支持“跟对端AI说晚安”“AI对话：你好”“问对端：你好”等常见说法；如果只说“问对端AI”没有内容，会提示“要问对端 AI 什么？”。
  - AI 未配置 Key / Key 错误 / 超时会分别提示 `AI 服务未配置`、`AI 服务鉴权失败`、`AI 响应超时`；若是本端调用本机 AI 失败，会提示 `本端 AI 不可用`。
- 语音控制：按住右上角「按住说话」说一句中文，松开后本地离线识别并执行。
- 如果板端 Agent 未运行，应用会自动拉起；退出应用时恢复 AI ISP、停止语音服务并归还 `/maixapp/modelbest/run/busy` 标记。

支持的自然语言指令（一句一条）：

| 说法示例 | 动作 |
| --- | --- |
| “测试”“测试一下”“在吗”“ping”“检查连接”“对端怎么样” | 测试对端连通（`ping`） |
| “系统信息”“设备信息”“内存多少”“温度多少”“主机名” | 读取对端系统信息（`sys.info`） |
| “拍照”“拍张照片”“拍一张”“打开摄像头”“看看对端画面” | 对端拍照并在本机预览（`camera.capture`） |
| “开灯”“把灯打开”“点亮对端” / “关灯”“把灯关掉”“熄灭” | 开 / 关对端补光灯（`led.set`） |
| “刷新”“重新检测”“更新状态” | 重新检测本机、链路与对端 |
| “AI互聊”“AI对话”“双AI聊”“让AI聊”“你们聊聊” | 两个 AI 助手自动交替对话 2 轮 |
| “问对端AI：你好”“跟对端AI说晚安”“AI对话：讲个笑话”“问对端：你好” | 本端语音提问，经直连发给对端 AI（`ai.chat`） |
| “再来一次”“重试”“重复” | 重复上一条操作（AI 提问会重发同一问题） |
| “宠物”“灵宠”“打开宠物”“松果灵宠”“找果仔” | 释放本应用资源后切换到「松果灵宠」应用（`open_pet` → `app.switch_app("pineapet")`） |
| “退出”“退出应用” | 7 秒内再说一次确认退出 |

语音模型（SenseVoice，本地离线）开机加载约 16–20 秒，加载期间界面会显示进度，按钮功能不受影响；模型就绪后按钮显示「按住说话」。**设备控制类语音指令**（测试、拍照、开灯等）完全离线、不使用云端 Key；**AI 对话互通**使用上文配置的个人 API Key 访问你配置的 OpenAI 兼容 AI 服务。

### 单独命令（调试/更新用）

```powershell
# 只更新板端 Agent（直连模式把配置路径换成 .maixpy/device_bridge.direct.json）
python -B device_bridge/dbridge/cli.py deploy --config .maixpy/device_bridge.json --device a

# 只更新板端可视化应用（例如修改了 device_bridge/app/）
python -B device_bridge/dbridge/cli.py install-app --config .maixpy/device_bridge.json --device a

# 电脑后台 Hub（仅中继模式）
python -B device_bridge/dbridge/cli.py up --config .maixpy/device_bridge.json
python -B device_bridge/dbridge/cli.py status --config .maixpy/device_bridge.json
python -B device_bridge/dbridge/cli.py down --config .maixpy/device_bridge.json
```

## 与松果灵宠（PineaPet）联动

「松果灵宠」（应用 id `pineapet`，位于开发包根目录 `pineapet/`）是跑在 `dbridge` 常驻 Agent 之上的桌面宠物 Agent：宠物成长状态、长期记忆、16 个本机 `root` 工具和 LLM Function Calling 循环都放在后台 `PetEngine` 中；前台 `pineapet` 应用只负责绘制界面、触摸和按住说话。详细玩法、进化表、权限矩阵与真机验收清单见 [`pineapet/README.md`](../pineapet/README.md)。

### 单一应用内的设备页（3.0 起）

- 3.0 起「设备桥」不再是独立应用：在灵宠界面点顶栏 `设备桥` 胶囊按钮（或说“打开设备桥 / 设备页”）即切到第 6 个 Tab「设备」。`app.switch_app("device_bridge")` 事件也会被灵宠自身接住并切到该 Tab，不再退出应用；切到其他应用（如 `launcher`）仍走 `request_switch`。
- 设备页布局（640×480）：顶部状态条三列 `本机 · 链路 · 对端` → 2×3 动作卡（`测试连通`、`系统信息`、`对端拍照`、`补光灯`、`AI 互聊`、`问对端 AI`）→ 宽按钮 `刷新状态 · 重新检测本机与对端` → 结果卡（绿/红圆点 + 标题 + 两行正文，忙碌时右上角显示进度胶囊）。
- 动作卡与语音意图：`ping`（“测试连通 / 链路测试 / ping 对端”）、`info`（“对端系统信息 / 设备状态”）、`capture`（“对端拍照 / 给对端拍张照”）——对端照片回传后解码写入 `/tmp/pineapet_peer_preview.jpg`，自动切回「陪伴」页复用舞台预览并标注“对端照片”；`led_toggle`（“对端补光 / 开灯 / 关灯”）乐观翻转、失败（如对端超时）自动回滚；`ai_auto`（“AI 互聊 / 让两个 AI 聊聊”）本端与对端各 2 轮；`ai_chat`（“问对端AI：你好”）转发给对端 AI 并显示回复；`refresh` 重新拉取 `/pet/status` 与 `/health` 的 `harness_tools`。
- 结果文案与错误分类与旧设备桥一致（`unavailable` 对端未连通 / `timeout` 对端响应超时 / `forbidden` / `unknown_tool` / `ai_config` / `ai_auth` / `ai_timeout` / `rate_limited` 等中文提示），并同步写入「对话」Tab 的“设备桥”消息，可回看。
- 后台新增的跨板调用路径：`PetClient.call_peer(peer, tool, args)` 先校验本机 Agent 的 `harness_tools` 是否已生成 `<peer>_<tool>` 别名，再请求本机 `POST /harness/<别名>`（由 Agent 走 `/call` + HMAC 直连对端，超时 40s / 13s / 10s）。

### 后台新增接口与工具

- **实时 AI 通话（3.3 起）**：首页「更多」抽屉第一行「AI 通话」进入全屏通话模态，持续把麦克风 16 kHz 音频按 1 秒 Unit 推给云端 omni 模型（`minicpm-o5-realtime`，FC 双工 v5），模型的话以 24 kHz 语音实时回落播放，可静音/挂断，整轮对话写入「对话」历史。后端接口 `call_start` / `call_feed` / `call_take` / `call_stop` / `call_status`，协议细节、音色参考与半双工限制见 [`docs/realtime-call.md`](docs/realtime-call.md)。

- **跨板签名工具（走 `/call` + HMAC + `allowed_callers` ACL）**：`pet.card`（公开名片，无隐私字段）、`pet.social`（串门/玩耍/送礼/传话/夸夸，身份强制取验签后的 `ctx.caller`，支持 `event_id` 幂等）、`pet.delegate`（跨板宠物任务委派，并发 1，对端默认只读执行）。`build_tools` 通过 `CallContext.agent` 拿到 `pet_engine`，并在 `harness-config` / `peers` 自定义工具中自动生成 `<peer>_pet_card`、`<peer>_pet_social`、`<peer>_pet_delegate` 别名。
- **localhost 宠物控制接口（仅 `127.0.0.1` / `::1`）**：`GET /pet/status`、`GET /pet/events`、`POST /pet/action`（前台 `pineapet` 使用）；`POST /harness/local/pet_status|pet_care|pet_social` 专供本机 O5 Harness 自定义 HTTP 工具使用（返回纯文本，只开放看状态、照顾和社交，**不开放 shell**），用以下命令生成可合并进 `/root/o5_config.json` 的配置片段：

  ```bash
  python -B device_bridge/dbridge/cli.py pet-harness-config --config .maixpy/device_bridge.direct.dev.json --device a
  ```

- **权限与隐私边界**：
  - 本机主人（屏幕前或本机回环前台）在 `permission_mode: "full"` 下可用 `board_shell`（root）、`board_fs`、`board_process`、`board_sys`、`board_led`、`board_gpio`、`board_camera`、`board_vision`、`board_tts`、`board_apps`、`pet_memory`、`bridge_peers`、`bridge_call`、`pet_care`、`pet_social`、`pet_delegate_peer` 共 16 个工具；重启、删非临时路径、杀进程、改包/系统目录、A21/A22 保留引脚和云端识图上传都会挂起为 `pending_confirm`，**只能由屏幕按钮确认/拒绝（模型没有 approve 工具）**。
  - 远程委派（`origin="peer:<caller>"`）即使云端无 Key 回退到本地反射也保持远程身份，默认 `remote_shell="readonly"`（严格命令白名单、禁一切 shell 元字符），且禁用 `pet_memory`、`board_vision`、`board_tts`、`pet_delegate_peer`。
  - 刷机（`ubiformat` 等）与解绑凭证删除硬拒绝；私钥/`ai.key`/`shadow`/`o5_config.json` 不读原文，`agent.json` 读取强制遮蔽 `token` 且禁止模型参数写入。

### 一起部署（需先把开发板退回首页）

> 3.0 起只需安装 `dbridge` Agent 与 `pineapet` 一个前台应用（`install-app` 安装的旧 `device_bridge` 可在板端 `/maixapp/apps/` 手动移除归档，再执行 `python3 gen_app_info.py` 刷新首页索引）。板 A 已完成该切换：`/maixapp/apps/pineapet` 当前为 3.1.0，旧 `device_bridge` 归档在 `/root/devicebridge/app-backups/`。

```powershell
python -B device_bridge/dbridge/cli.py deploy --config .maixpy/device_bridge.direct.dev.json --device all
python -B pineapet/tools/install_app.py --config .maixpy/device_bridge.direct.dev.json --device all
```

## 架构

### 同网直连模式

```
板 A Agent (0.0.0.0:17800，peers: {b: http://<b-lan>:17800})
        <---- 同一 Wi-Fi/热点，HTTP + HMAC 同步 /call ---->  板 B Agent (0.0.0.0:17800，peers: {a: http://<a-lan>:17800})
```

- 两块板各自运行本机 Agent；App 只访问本机 `127.0.0.1:17800/harness/<alias>`，Agent 按 `peers` 直接请求对端 `/call`。
- Agent 的 `allowed_callers` 只允许对端设备 ID（A 只允许 `b`，B 只允许 `a`）；发送端和接收端都校验 HMAC 签名、调用链环路与最大深度 3。
- 板间网络不通时直接返回 `unavailable/timeout`，应用提示检查同一 Wi-Fi/热点。
- 不需要电脑 Hub、SSH 隧道或端口转发；配置完成后电脑可关机。

### 电脑中继模式（不同网络/不可达时）

```
板 A (Agent :17800)  <-- ssh -L 17801:127.0.0.1:17800 --  电脑 Hub (:17900)  -- ssh -L 17802:127.0.0.1:17800 -->  板 B (Agent :17800)
       \                                                                  /
        \------------- ssh -R 127.0.0.1:17900:127.0.0.1:17900 -----------/
```

- 中继模式下板端 Agent 只监听 `127.0.0.1:17800`，不暴露到局域网。
- 电脑 Hub 监听 `127.0.0.1:17900`，为每块板维持一条 SSH 隧道：`-L` 用于 Hub 调用板，`-R` 用于板主动回调 Hub。
- 板 A 调板 B：板 A 的 Agent 通过 `-R` 隧道请求 Hub `/call`，Hub 再经 `-L` 隧道转发到板 B，结果沿原路同步返回。
- 两台设备不需要互相 ping 通，也不依赖板端 Wi-Fi；只要电脑能免密 SSH 到两块板即可（USB 网卡地址或 Wi-Fi 地址都行）。
- 全部为 Python 标准库实现；板端与 Hub 共用同一份 `dbridge` 包。

## 目录

```
device_bridge/
  app/
    main.py      板端可视化应用：640×480 触控 UI、本地 SenseVoice 语音、自然语言指令解析、Agent 自动拉起
    app.yaml     应用元信息（id: device_bridge，中文名“设备桥”）
    icon.png     首页图标（160×160）
  dbridge/
    common.py    常量、HMAC 鉴权、ReplayCache、HTTP 客户端、Schema 校验、JSONL 日志
    tools.py     板端/本地工具实现（ping / sys.info / led.set / camera.capture / ai.chat + 测试工具）
    agent.py     板端 Agent：/health /tools /stats /call /harness/<alias> /ai/chat /ui/status（本机接口仅 127.0.0.1）；支持 Hub 与同网直连
    hub.py       电脑 Hub（中继模式）：路由、ACL、环路/深度保护、超时预算、统计与日志
    client.py    BridgeClient：从电脑或工具内部调用 Hub
    tunnels.py   基于 OpenSSH 的 -L / -R 隧道管理（中继模式）
    cli.py       命令行入口（direct-init/direct-setup/init/deploy/install-app/set-ai-key/up/down/status/setup/pet-harness-config/...）
    pet_state.py 松果灵宠成长/四维/技能/好友/社交/记忆/幂等持久化
    pet_policy.py 松果灵宠 shell/GPIO/删除/密钥路径策略与脱敏
    pet_board.py  松果灵宠 root 板级执行器（shell/fs/process/sys/led/gpio/camera/vision/tts/apps）
    pet_llm.py    松果灵宠 16 个工具 schema、提示词构建与 OpenAI 兼容工具调用解析
    pet_agent.py  松果灵宠 PetEngine（Function Calling 循环、本地反射、屏幕 HITL、tick 与事件流）
    pet_bridge.py 松果灵宠 pet.* 跨板签名工具与 localhost /pet/*、/harness/local/* 处理
  test_local.py       电脑单机双实例自测：Hub 中继模式（13 项）
  test_direct.py      同网直连模式自测：双 Agent 直连互调（8 项）
  test_ai.py          AI 对话互通自测：mock OpenAI 兼容服务、ai.chat、/ai/chat、Key 权限与错误（6 项）
  test_app_logic.py   旧 DeviceBridge 2.x 前台纯逻辑自测（自然语言解析、AI 对话、结果格式化、小屏热区与补光单键，31 项；从 device_bridge/app/ 加载）
  test_small_screen.py 小屏布局与热区约束自测（640×480 无重叠/触控面积/页签切换，9 项）
  test_pet.py         松果灵宠后台内核、权限/HITL、LLM 循环、定时/工具/画面问答、主动生活/日记/成就/周报、语音快车道与 claim-guard 自测（64 项）
  test_ai_setup.py    扫码配对 AI Key / 配对页 HTTP 守卫自测（11 项）
  test_remote.py      远端配置与公网设备注册表（ID/名称唯一、心跳、409 冲突）自测（12 项）
  test_realtime.py    实时 AI 通话会话、PCM 往返与脚本自测（10 项，音频依赖缺失时跳过 1 项）
  pineapet/
    app/main.py       合并版前台应用 PineaPet 3.4（6 Tab + 底部抽屉 + 实时 AI 通话 + 语音排队；与单仓根目录 app/main.py 同一份源码）
    app/app.yaml      version 3.4.0（已合并设备桥 + 抽屉交互 + 实时通话 + 主动生活）
    test_pet_ui.py    灵宠 UI/交互/设备页/抽屉/实时通话/语音队列单测（62 项）
    tools/render_preview.py  界面状态预览渲染（含 9 种底部抽屉）
  device_bridge/app/  历史 DeviceBridge 2.x 前台应用（仅作参考，不再单独安装）
  tools/render_devicebridge_preview.py  旧设备桥 2.x 预览渲染（保留）
  docs/small-screen-ui/  小屏 UX 规划（PLAN.md、mockup.html、previews/）
```

## 快速开始（电脑中继模式：两块板不同网时使用）

以下命令在开发包根目录 `D:\workspace\MinCPM\PineaCAM-开发包\开发包` 执行。

### 1. 生成配置

```powershell
python -B device_bridge/dbridge/cli.py init --a-host <板A地址> --b-host <板B地址>
```

生成 `.maixpy/device_bridge.json`（含随机 token，权限 0600）。默认：

- 设备 `a`：`127.0.0.1:17801` ← SSH 隧道 → 板 A `17800`
- 设备 `b`：`127.0.0.1:17802` ← SSH 隧道 → 板 B `17800`
- ACL：`pc -> [a, b]`、`a -> [b]`、`b -> [a]`，最大嵌套深度 3。

前提：电脑能免密 SSH 到两块板的 `root` 用户；板端 sshd 允许端口转发（默认配置即可）。同网环境直接用上面的 `direct-init` + `direct-setup`，不用看本节。

### 2. 下发并启动板端 Agent

```powershell
python -B device_bridge/dbridge/cli.py deploy --config .maixpy/device_bridge.json
# 只部署某一台：
python -B device_bridge/dbridge/cli.py deploy --device a
```

会把 `dbridge` 代码经 SSH tar 流解包到板上 `/root/devicebridge/`，写 `/root/devicebridge/agent.json`（0600），
后台启动 `python3 -m dbridge.cli agent --config /root/devicebridge/agent.json`，并做健康检查。

### 3. 启动电脑 Hub（含 SSH 隧道）

```powershell
# 推荐：后台启动，关闭终端不会停
python -B device_bridge/dbridge/cli.py up --config .maixpy/device_bridge.json

# 或前台运行（调试用）
python -B device_bridge/dbridge/cli.py hub --config .maixpy/device_bridge.json
```

> 装好板端可视化应用后，日常只需保证电脑后台 Hub 在运行（`up` / `status` / `down`）。

### 4. 调用

```powershell
# 设备列表 / 工具清单 / 连通性
python -B device_bridge/dbridge/cli.py devices --config .maixpy/device_bridge.json
python -B device_bridge/dbridge/cli.py tools --config .maixpy/device_bridge.json --target a
python -B device_bridge/dbridge/cli.py ping --config .maixpy/device_bridge.json --target a --message hi

# 同步调用工具
python -B device_bridge/dbridge/cli.py call --config .maixpy/device_bridge.json --target a --tool sys.info
python -B device_bridge/dbridge/cli.py call --config .maixpy/device_bridge.json --target a --tool led.set --args '{"on": true}'
python -B device_bridge/dbridge/cli.py call --config .maixpy/device_bridge.json --target a --tool camera.capture --args '{"width": 320, "quality": 70, "inline": false}' --timeout-ms 15000
```

### 5. 板 A 主动调板 B（Harness 自定义工具）

每块板的 Agent 会把 `allow` 中允许的对端工具暴露为本机 `POST /harness/<alias>`，例如板 A 上有 `b_ping`、`b_sys_info`、`b_led_set`、`b_camera_capture`、`b_ai_chat`。

生成可直接粘贴到 O5 Harness 配置（`~/.o5-harness/config.json` 的 `customTools`）的片段：

```powershell
python -B device_bridge/dbridge/cli.py harness-config --config .maixpy/device_bridge.json --device a
```

Harness 端点只接受来自板内 `127.0.0.1` 的请求，请求体就是目标工具的参数字典，返回目标工具结果的 JSON 文本：

```powershell
ssh root@<板A地址> "curl -s -X POST http://127.0.0.1:17800/harness/b_ping -H 'Content-Type: application/json' -d '{\"message\":\"from-board-a\"}'"
```

## 内置工具

| 工具 | 参数 | 并发 | 说明 |
| --- | --- | --- | --- |
| `ping` | `message?` | 4 | 连通性测试，返回设备名与回声 |
| `sys.info` | 无 | 4 | 主机名、架构、Python 版本、运行时间、内存、温度、是否 MaixPy |
| `led.set` | `on` (bool) | 1（独占） | 开关补光灯；MaixPy 模块在主线程预导入，Light 进程内复用 |
| `camera.capture` | `width?`(80-1280, 默认 320)、`quality?`(30-95, 默认 70)、`inline?`(默认 true) | 1（独占） | 拍一张 JPEG，存到 `/root/devicebridge/captures/`，返回路径/尺寸/SHA-256，`inline=true` 时附带 base64；结束时 `cam.close()` |
| `ai.chat` | `message`(必填, 1-2000 字)、`history?`(最多 12 条 `{role:user\|assistant, content}`)、`max_tokens?`(16-800) | 2 | 调用本机配置的 OpenAI 兼容 AI 服务（`/chat/completions`，非流式）生成回复，返回 `{reply, model, device, turns}`；回复压缩空白并截断到 1000 字；也供本机 App 的 `POST /ai/chat` 和板间 `harness/<对端>_ai_chat` 使用 |

`test_tools: true` 时额外提供 `sleep` / `hold` / `relay` / `relay2`，仅用于测试超时、busy、嵌套与环路。

## 返回信封

```json
{
  "ok": true,
  "result": {},
  "error": null,
  "elapsed_ms": 12.3,
  "trace_id": "...",
  "request_id": "...",
  "caller": "pc",
  "callee": "a",
  "tool": "ping",
  "chain": ["a:ping"],
  "depth": 1
}
```

错误码：`unauthorized`、`forbidden`、`invalid_request`、`invalid_args`、`unknown_tool`、`busy`、`timeout`、`unavailable`、`bad_gateway`、`loop_detected`、`depth_exceeded`、`tool_error`、`internal_error`。

## 安全与保护

- 所有 Hub/Agent/直连鉴权请求使用 HMAC-SHA256：签名覆盖 `device + method + path + timestamp + nonce + sha256(body)`；nonce 内存防重放，允许时钟偏差 86400 秒（板端重启后时钟可能回退）。`/health`、`/harness/*` 不要求签名，但 `/harness/*` 仅本机可访问；`/ui/status` 仅本机可访问且只返回设备名、链路/中继在线状态、对端/工具别名、运行模式等非敏感摘要，不包含 token 或路径。
- 中继模式下 Agent 与 Hub 默认都只绑定 `127.0.0.1`；直连模式下 Agent 按设计绑定 `0.0.0.0:17800` 供同一局域网的对端访问，`/health` 会暴露设备 ID、模式与工具名，但不包含 token。
- 直连模式使用共享 token 做 HMAC 签名，`allowed_callers` 只接受配置的对端设备 ID（A 只配置 `b`，B 只配置 `a`），签名 device 不在列表内会返回 `forbidden`；调用方身份取签名 device，不会采信请求体里的 `caller` 字段。请保管好配置文件和 token，建议只在可信 Wi-Fi/热点使用，避免公共网络。
- 中继模式 Hub 只路由 ACL 允许的 `(caller, callee)`；直连模式发送端与接收端都检测重复链与最大深度 3；超时报 `timeout`，超时预算逐跳向下传递。
- 板端每个工具独立信号量，独占工具（`led.set`、`camera.capture`、`hold`）忙时立即返回 `busy`；`ai.chat` 并发上限 2。
- AI API Key 只保存在板端 `/root/devicebridge/ai.key`（由 `set-ai-key` 通过 SSH stdin 写入并设为 0600；POSIX 下拒绝符号链接和权限过宽的 Key 文件）；Key 不写入 `agent.json`，不出现在日志、错误消息或工具结果中。`ai.chat` 仅访问配置的 endpoint，默认提示词不包含任何凭证。`POST /ai/chat` 与 `/harness/*` 一样只接受本机回环地址请求；板间调用仍由 HMAC 签名和 `allowed_callers` 保护。
- AI 错误码：`ai_config`（未配置/无 Key/权限过宽/空 Key）、`ai_auth`（HTTP 401/403）、`ai_timeout`、`ai_error`（HTTP 错误、非 JSON、无 choices、连接失败等）；错误正文不回显 Key。
- 每次调用写 JSONL 日志：中继模式 Hub 在 `.maixpy/device_bridge_logs/hub.jsonl`，板端始终在 `/root/devicebridge/logs/agent.jsonl`；本机 `/ai/chat` 调用记录 `local_ai_chat` 日志条目（不记录 Key）。

## 自测与已完成的真机验证

### PineaPet 3.1 底部抽屉交互（2026-12-23）

- 改动：陪伴页移除 `photo`/`vision`/`social` 三个常驻按钮热区与舞台静态说明，改为 4 个带副标题的照顾键 + 「按住说话」+「更多」卡片 + 舞台右上「档案」胶囊；新增 9 种模态底部抽屉（feed/play/train/sleep/more/social/delegate/inbox/dossier），选项含松子/蜂蜜蛋糕（松果币不足时提示）、贴贴/捉光点/找对端玩（对端离线提示）、特训/对端陪练 + 本领熟练度横条、盖被子/叫醒（睡着时主按钮自动高亮）、更多 2×3 瓦片（拍照/识图/串门社交/好友来信/委派对端/朗读）、档案（四维/成长/本领/社交成就/换个名字）、来信（最多 3 条 + 全部已读）。
- 即时回填：照顾动作成功后立刻把 `satiety/mood/energy/affection/nuts/level` 与 `resting`（sleep/wake）写回 `self.pet`，改名成功立刻写回 `name`，不等下一轮 2 秒状态轮询。
- 单测：`cd pineapet && python -B -m unittest test_pet_ui` → **38 项 OK**（新增 `HomeDrawerSheetTests` test_63 几何/标签与主按钮、test_64 开关/模态屏蔽/分派与 `resting` 即时回填、test_65 更多与二级抽屉/档案改名即时回填/来信全部已读、test_66 语音 `open_sheet` 与全部抽屉+首页渲染）；`device_bridge` 既有 **107 项 OK**。预览：`render_preview.py` 输出 20 状态，拼图见 `docs/images/pet31-ui-contact-sheet.png`。
- 板 A 实屏 E2E：`live_test_pet4.py` **13/13 PASS**（`run 20261223-164645-live_test_pet4`）——启动 3.1.0/6 Tab/无抽屉；点喂食键只弹抽屉（`busy` 为 None），点「松子」才发请求；玩耍抽屉 3 行、训练抽屉含本领 `extra`；睡觉→`resting=True`、再开抽屉唯一主按钮为「叫醒」、叫醒→`resting=False`；点面板外关闭无请求；更多 6 瓦片→串门社交二级→`×` 关闭；更多→委派对端二级 3 行→`×` 关闭；档案→「换个名字」名字即时 `栗栗→芽芽`；睡觉抽屉打开时点底部「工具」Tab 位置不切页；语音“打开档案/更多操作/喂食”依次生效；切页自动收抽屉并回陪伴页；退出后 `busy` 清空、无 fatal。
- 板 A 部署：`/maixapp/apps/pineapet` **3.1.0**（安装前备份 `/root/devicebridge/app-backups/pineapet_1798015604_23553`）；测后已 `mode exit`，`launcher_daemon` + `launcher` 驻留首页、`busy` 已清空。实屏截图存 `docs/images/pet31-live-home.jpg`、`pet31-live-feed.jpg`、`pet31-live-more.jpg`、`pet31-live-dossier.jpg`。

### PineaPet 3.0 合并版（2026-12-23）

- 单测：`python -B -m unittest test_ai test_app_logic test_direct test_local test_pet test_small_screen` → **107 项 OK**；`cd pineapet && python -B -m unittest test_pet_ui` → **34 项 OK**（含 `MergedBridgeTabTests`：设备页 6 动作 + 刷新 + 拍照回传预览 + 补光乐观翻转/回滚 + 语音桥接意图 + 错误文案 + 6 Tab 渲染）。
- 板 A（`10.145.25.1`，直连模式，`peers: ["b"]`）实屏 E2E：`live_test_pet3.py` **13/13 PASS**（`run 20261223-160815-live_test_pet3`）——启动 6 Tab / 版本 3.0.0；顶栏按钮与语音“打开设备桥”均切到设备页且不退出；测试连通返回“对端响应超时”（对端 b 离线，属预期降级）；刷新状态显示“状态已刷新 · 本机 a / 直连 · 链路离线 · 对端 b · 可调用 8 项”；补光灯乐观翻转后超时回滚；18 个内建工具、1 个定时任务、对话记录 16 条、实时画面 14.8 fps 且关闭后摄像头释放；退出后 `busy` 已清空。
- 板 A 部署：`/maixapp/apps/pineapet` 3.0.0（旧 2.0 备份于 `/root/devicebridge/app-backups/pineapet_1798013225_13342`）；旧独立应用 `/maixapp/apps/device_bridge` 已归档到 `/root/devicebridge/app-backups/device_bridge_removed_1798013232`，`app.info` 重建后首页仅剩 `[pineapet]` 一项；测后已 `mode exit` 恢复 `launcher_daemon` + `launcher` 驻留。
- 尚未完成：板 B 上线后的真实双板成功路径联测（ping / 系统信息 / 对端拍照回传预览 / 补光灯成功 / AI 互聊 / 问对端 AI），当前仅通过单测 mock 与板 A 端离线降级验证。

### 历史验证（2026-12-22，2.x 时期）

- 中继模式单机自测：`python -B device_bridge/test_local.py -v`，13 项全部通过（双向 relay、超时、busy、参数校验、ACL/鉴权、深度/环路、重放/篡改、Harness 代理、trace 日志、隧道命令形状）。
- 同网直连模式单机自测：`python -B device_bridge/test_direct.py -v`，8 项全部通过（direct-init 配置生成、双 Agent 直连互调、`/ui/status` 链路状态、Harness 本地代理、嵌套 relay 环路/深度、超时、ACL/鉴权/防冒充、离线对端）。
- AI 对话互通单测：`python -B device_bridge/test_ai.py -v`，6 项全部通过（direct-init AI 配置与 `b_ai_chat` Harness 超时；A/B 双向 `ai.chat` 与 history/系统提示词/请求头/model/max_tokens/stream；Harness 与 `/ai/chat`；缺 Key/错误 Key/权限过宽/未配置；超时/HTTP 500/非 JSON/非法 history；日志与结果不泄漏 Key）。
- 板端应用逻辑自测：`python -B device_bridge/test_app_logic.py`，25 项全部通过（既有自然语言指令/否定词/工具别名/结果格式化/直连状态与文案，新增 AI 互聊指令、`parse_ai_message` 多种说法、AI 错误文案、AI payload 格式化、FakeAIClient 驱动的语音提问/history/repeat/空消息/错误、2 轮 AI 互聊 history 与最终状态、本地与对端 AI 错误、互聊重复）。
- 真机 AI 对话互通验证（2026-12-22，`maixcam2-943c` 经 USB `10.145.25.1` 作为板 A；电脑同时运行模拟 B Agent 与本地 mock OpenAI 兼容服务，使用测试假 Key；全程直连，不启动 Hub）：
  - 板 A `/health`：`mode: direct`、工具含 `ai.chat`、`peers: ["b"]`；本机 `POST /ai/chat` 返回 `device: a` 的 mock 回复；经 `harness/b_ai_chat` 调对端 AI 成功，带 2 条 history 的请求返回 `turns: 3`；mock 日志显示 4 次请求 `auth_ok: true`，分别按系统提示词识别为设备 a/b，Key 未出现在日志或响应中。
  - 新版应用（7 按钮）已安装到 `/maixapp/apps/device_bridge/`；helper 真机运行已安装 `main.py`（run `20261222-170611-e2e_ai`，`exit_code: 0`，`E2E_AI_PASS`）：合成触摸点「AI互聊」后依次显示 `AI 互聊 1/2 · 本端思考`、`AI 互聊 1/2 · 本端 AI`、`AI 互聊 2/2 · 本端 AI`，最终标题 `AI 互聊完成 · 2 轮`、正文为对端 AI 最后一句回复；随后本地 SenseVoice 模型 18.2 秒就绪并完成真实录音（0.52 秒 / 16640 字节，送入语音识别；E2E 为稳定复现把识别结果脚本化为“问对端AI：你好”），界面显示标题 `对端 b 的 AI 回复`、正文 `B方AI收到：你好`、`ai_history` 记录 2 条。
  - 点退出按钮后 `app.run` 正常返回：`ai_isp=1`、`busy_exists=False`、语音状态 stopped；两张真机截图 `e2e_ai_auto_done.png`、`e2e_voice_ai_reply.png` 确认新布局与文案正常；随后 `mode exit` 已恢复 launcher 首页。
  - 联调收尾：电脑模拟 B 与 mock AI 服务已停止，板 A 测试假 Key `/root/devicebridge/ai.key` 与本地 `pc_b_ai.key` 已删除；板 A 重新部署为默认 AI 配置（`https://api.modelbest.cn/v1` / `MiniCPM5-1B`，无 Key；本机 `/ai/chat` 返回 `ai_config` 提示运行 `set-ai-key`）。真实 AI 服务调用需由你配置个人 Key。
- 同网直连真机验证（此前完成，仍有效）：板 A 与模拟 B 的 `b_ping`、`b_camera_capture`、`b_led_set`、`a_ping`、`a_sys_info` 互调，直连 ping 往返 22 ms；旧版 6 按钮 UI 与语音拍照 E2E 通过（SenseVoice 17.6 秒就绪，真实录音 0.96 秒 / 30720 字节，语音“拍张照片”触发拍照预览，退出恢复 AI ISP/释放 busy）。
- 中继模式此前真机验证（开发配置，Hub + 隧道）：板 A 与模拟 B 双向 relay、`install-app`、UI 三态快照与端到端语音流程均通过；相关单测保留并全部通过。
- 尚未完成：第二块实体 MaixCAM2 接入后的双真机同网 A↔B 复测；使用真实个人 API Key 访问真实 OpenAI 兼容 AI 服务的联网验证（本次只验证了 mock AI 服务与协议）；正式直连配置 `.maixpy/device_bridge.direct.json` 尚未生成（需两块板连接同一 Wi-Fi/热点后的可达 IP，再执行 `direct-init` + `direct-setup` + `set-ai-key`）。当前板 A 仍为开发联调直连配置（指向已停止的电脑模拟 B），打开应用会显示链路离线，属于预期状态；填入真实板 B 地址重新 `direct-setup`，再运行 `set-ai-key` 写入真实 Key 后即可使用 AI 对话互通。

## 其他命令

```powershell
python -B device_bridge/dbridge/cli.py stop --config .maixpy/device_bridge.json --device a
python -B device_bridge/dbridge/cli.py logs --config .maixpy/device_bridge.json --device a
```

## 已知限制与后续

- 两块板的系统时间若偏差过大（>1 天）会被判 `unauthorized`；板子通常无 RTC，重启后时间可能回退，当前已放宽到 86400 秒，必要时可改为按 nonce 缓存与短窗口校准。
- 同网直连模式依赖两块板所在 Wi-Fi/热点允许客户端互访；如果开 AP 隔离或两块板不在同一网络，需要使用电脑中继模式。
- 电脑 Hub 是单点（仅中继模式）：Hub 不在时设备间不可互调。
- 板端应用的**设备控制语音**为离线固定指令解析（本地 SenseVoice + 关键词意图），无需网络也不消耗云端 Key；AI 对话互通则必须联网访问你配置的 OpenAI 兼容服务，并分别给两块板运行 `set-ai-key` 配置个人 Key（或只在需要调用 AI 的板端配置）。AI 接口默认超时 30 秒（应用调对端 `ai.chat` 为 40 秒），不会自动重试；AI 未配置/鉴权失败/超时会显示对应中文提示。
- AI 对话上下文仅保存在当前应用进程内（问答保留最近 8 条，AI 互聊每轮各自保留最近 8 条），退出应用后清空；`AI互聊` 固定 2 轮，回复最多显示约 400 字（工具层截断 1000 字）。语音模型加载约 16–20 秒，期间可直接用按钮；如设备有其他应用占用 `/maixapp/modelbest/run/busy`，应用会提示设备忙并退出，需先退出占用应用。
- 自然语言一次执行一条指令；如需连续多个动作，分开说或分别点按钮。“问对端AI：…”的识别依赖固定中文句式（见上表），不是本地大模型自由理解；能识别常见问法，意料外的说法可能提示“没听懂”或未触发 AI。
- 后续可在 `tools.py` 增加更多板端工具（如录像、GPIO、串口）；新增后需重新 `deploy`（中继模式还需重启/保持 Hub），并可在 `app/main.py` 的动作表/解析词表中补充对应按钮或指令。
