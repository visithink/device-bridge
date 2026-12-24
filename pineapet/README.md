# 松果灵宠（PineaPet，`pineapet`）3.7.1 · 已合并设备桥

住在松果派 PineaCAM（MaixCAM2）里的桌面宠物 Agent：

- **3.7.1 底部滑动条箭头居中**：底部导航指示条的左右箭头由 `pet20` 字体字形（`‹` / `›`，墨迹中心比条带中线高约 8px）改为 `draw_chevron` 矢量折线（2px 线宽、上下各 5px），以 `SWIPE_STRIP_RECT` 垂直中线 `cy = sy + sh // 2` 为几何中心绘制；真机与本地预览渲染均严格居中，和圆点、当前页名对齐。`test_95` 增加折线几何断言（左右各两条线、端点 y 关于条带中线对称），前台 **88 项通过**。
- **3.7 云端实时生图 / 场景导演（V3）**：把「本地四季舞台」升级为可随时请云端导演画一整幅含宠物的 16:9 场景图，作为陪伴页舞台覆盖层，失败/过期/收起自动回到 3.6 本地四季主题：
  - **一句话导演**：语音/文字说「用 AI 画一个雪夜小木屋」「把场景换成樱花树下野餐」「关掉 AI 场景 / 回本地场景」，或点首页右上「更多 → AI 场景」抽屉里的「AI 即兴来一张」和三个灵感预设（雪夜小木屋 / 樱花树下野餐 / 夏夜萤火虫），也可由云端 Agent 调 `pet_scene(action="ai_scene", idea="…")` / `clear_ai` 触发。确定性语音快车道先于本地主题匹配，带「设置/配置/Key/API/通话/聊天/语音」的句子不会误触发；问句/教程交大模型解释。
  - **两段式生成**：后台 `dbridge/pet_scene_ai.py`（纯标准库）先让云端 LLM（系统提示「云端场景导演」）按主人想法 + 当前季节时段 + 宠物形态/心情输出 `{title, caption, prompt}`（title≤12 字、caption≤40 字、prompt 120–220 英文词，强制描述整幅完整场景 + 松果精灵主角 + storybook 画风、无文字/水印/UI）；导演不可用/超时/解析失败自动退回本地模板（标题取 idea 前 12 字、`director=local`），不阻断生图。随后调用 OpenAI 兼容 `POST {endpoint}/images/generations`（`pet_board.image_generations`，共用服务地址/Key，默认 `1024x576`，模型由 `ai.image_model` 或 `pet.image_model` 配置），兼容 `b64_json`（含 `data:` 前缀）与 `url` 下载，校验 JPEG/PNG 魔数与 12MB 上限；网关不认 `response_format`/`size` 时仅遇 HTTP 400/422 逐级精简参数重试（401/403/5xx/超时直接报错，不重复计费）。
  - **状态、配额与 TTL**：`pet_state.py` 新增 `scene.ai` 持久化状态（`id/status/active/path/title/caption/idea/source/ts/expires_ts/remaining_s/error/used_today/auto_used_today/daily_cap/auto_cap/remaining/total/auto_enabled/auto_gap_s/last_*`）。默认每日手动+自动合计 10 张、冷却 3 秒、TTL 90 分钟，超时 `active=False` 自动回本地并隐藏 path；失败/中断不占额度；跨天自动重置；生成期间被清除或换 id 时旧结果丢弃；进程重启/断电遗留的 `generating` 加载时转为 `error`「上次 AI 场景绘制中断了」。图片落盘到 `<state 同目录>/scenes/ai_scene_<id>.<jpg|png>`，原子写，仅保留最新 6 张（只清理 `ai_scene_*`）。
  - **低频自动导演（默认关）**：`ai.scene_auto`（或 `pet.scene_auto`）设为 `true` 开启；仅当配置开启、前台在用、非对话/非绘制中、非静音时段、当前无 AI 场景且当日自动次数（默认 3）与间隔（默认 1800 秒）允许时，由 `_tick_loop` 的 `_maybe_auto_scene` 按当前季节取灵感触发一次。
  - **配置**：板端「更多 → AI 设置」新增可选「生图模型」输入框（`image_model`，留空关闭云端 AI 场景；与对话模型共用服务地址/Key，也可单独配 `image_endpoint`、`image_size`、`scene_*`）；`ai_setup` 保存/热更新/自检与 `cli._build_ai_config/_build_pet_config` 均保留这些字段。**配置说明**：云端 AI 场景需要视频/网关上存在可用的 OpenAI 兼容生图模型（如 `seedream-3.0` / `gpt-image-1`，以你的服务商实际模型名为准）；未配置或网关不提供时，抽屉会引导去 AI 设置，生成失败会给出明确原因并保留本地四季场景。
  - **前台交互与渲染**：`main.py` 在 `_render_home_stage_base` 将 AI 场景图按 path 懒加载缩放为 612×340 覆盖本地舞台底图（Dock/状态条/经验线仍绘制在其上），`_render_stage_live` 检测到 AI 图激活时跳过本地精灵/雪人/天气特效但保留动态粒子；顶栏中部新增「AI 场景」（展示中）/「AI 绘制中…」紫色状态胶囊；AI 场景出现/过期/加载失败/收起时静态底板缓存按 `status/active/path` 失效并自动回本地主题。收到 `ai_generating / ai_scene / ai_scene_error / ai_scene_clear` 事件时更新 `pet.scene.ai` 快照、气泡、对话框与提示音；加载失败 4 秒内不反复重试。切本地主题/季节/雪人/季节玩耍时后台自动静默收起 AI 覆盖（`ai_scene_clear silent=True`），避免遮住本地互动。
  - **「更多」抽屉**：8 个瓦片保持 4 列 2 行不增高，新增「AI 场景」（副标题随状态显示 云端导演画面 / 展示中 · 换一张 / 云端绘制中… / 上次失败 · 重试）；点开为「AI 场景导演」二级抽屉：未配置 Key → 「去 AI 设置」+「先不用 AI 场景」；缺生图模型 → 提示补生图模型并跳 AI 设置；就绪 → 「AI 即兴来一张」（显示今日剩余次数）+ 三个预设 + 关闭/收起；绘制中 → 「正在绘制…」+ 预设不可重复触发。
  - **接口**：`POST /pet/action {"op":"scene","action":"ai_scene","idea":"…","source":"drawer"}`（别名 `ai_generate / director / generate / ai_direct`）异步返回 `ai_pending: true` 与 `scene.ai.status=generating`，完成后广播 `scene` 事件 `action=ai_scene`（含 `path/title/caption/director/source/text/scene`），失败广播 `action=ai_scene_error`；`action=clear_ai`（别名 `ai_clear / ai_off / ai_scene_clear`）收起并广播 `ai_scene_clear`；`status` 回复会带上当前展示的 AI 场景标题。`/pet/status` 的 `ai` 字段新增 `image_model / image_ready / scene_auto`，`pet.scene.ai` 提供前端所需全部状态。
  - **验证**：前台 `test_pet_ui.py` **82 项通过**（新增 `AiSceneV37Tests` 5 项：更多入口与 AI 抽屉四种状态/渲染、抽屉行派发 `op=scene`、AI 事件与整幅覆盖渲染/胶囊/过期回退/失败提示/静默收起、加载失败冷却与缓存重置、`execute_intent(kind="scene")` 语音/工具链路）；后台全量 **219 项通过（skipped=1）**（新增 `SceneAiV37Tests` 6 项：状态配额 TTL 跨天重置/中断恢复、配置合并与图片下载解析/URL 归一、导演兜底与生图参数变体重试/落盘清理、后台工作线程成功/失败/自动收起/清理、语音快车道与 `pet_scene` 工具 schema/权限、生图模型校验与 CLI 字段保留）；**板 A 已部署并实屏端到端 20/20 PASS**（run `20261224-120614-live_test_pet8`：启动 3.7 布局 + 后台 `scene.ai` 快照、更多抽屉 8 瓦片含 `t_aiscene`、缺生图模型时 AI 场景抽屉引导去 AI 设置且后台明确拒绝不发起云端请求、真机加载示例图 612×340 覆盖舞台并显示「AI 场景」胶囊、收起后回本地季节场景；实屏见 `docs/images/pet37-ai-stage.jpg`、`pet37-aiscene-sheet.jpg`、`pet37-ai-cleared.jpg`，预览见 `pet37-ui-preview.jpg` 与 `pineapet/tools/previews/ai_scene_demo.jpg`）。**说明**：板 A 当前仍未配置生图模型名，真实云端导演+生图（`/images/generations`）链路只在本地单测用 mock 与本地 HTTP 服务验证过；在「更多 → AI 设置」填入服务商可用的生图模型后即可在「更多 → AI 场景」实际生成。

- **工具页精简 + 执行反馈（3.7 修订，2026-12-24）**：解决工具页过挤、点击不准与「运行了像没反应」：
  - **布局与热区**：每页只放 2 张 612×96 大卡片（`TOOL_CARD_*` 共享常量同时用于渲染、命中与滑动排除区），整张卡片可点运行；卡片内不再有删除小按钮，删除收进顶部「管理工具」抽屉（4 行/页、56px 行、超 4 个才翻页），添加预设收进底部「＋ 添加常用」抽屉（3 行 56px 大行，已有预设标「已有」且不重复下发）；多页时使用左右两个 198×48 大翻页按钮；底部两个 298×52 大按钮分别打开添加常用 / 扫码加能力。
  - **执行反馈**：点卡片运行后卡片高亮「运行中…」，结果直接以浮层覆盖卡片区显示成功/失败/超时标题、真实 stdout/stderr（最多 900 字，预览 5 行）、退出码与耗时；需确认时浮层显示「等待确认」并走原确认弹窗，确认成功后回填真实 stdout，取消显示「已取消运行」；重复点击/后台异常/超时也会显示「稍等一下 / 运行失败 / 运行超时」，点浮层只关闭不穿透；完整结果仍同步进「对话」页，离开工具页或 90 秒后自动清理浮层。
  - **验证**：`test_pet_ui.py` **72 项 OK**（重写 `test_52`，新增 `test_77–79`，覆盖整卡运行、stdout/退出码浮层、浮层点击不穿透、确认/取消/异常/超时、`tooladd` 重复拦截、`toolmgr` 翻页与空态）；`tools/render_preview.py` 新增 `8b_tools_result / 8c_sheet_tooladd / 8d_sheet_toolmgr` 预览并核对布局无豆腐块；板 A 已备份旧版为 `main.py.p3e_run.bak`、部署新 `main.py`（357893 字节）、板端 `py_compile` 通过并经启动器重启，日志出现 `[pet] PineaPet started, screen=640x480` 且 `busy` 归属新进程（未做人工触摸实测，待实屏点按确认）。
- **会成长**：等级/经验、4 阶段进化外观、饱食/心情/精力/亲密四维、6 项技能熟练度、松果币、徽章与长期记忆；退出前台界面后后台仍继续陪伴成长。
- **宠物本身是 Agent**：常驻在板端后台 `dbridge` 里，本机主人在场时拥有 `root` 完整能力（执行 shell、读写文件、管进程、看系统状态、控制 LED/GPIO、摄像头拍照、调云端识图与 VoxCPM2 朗读、查看/操作本机应用、调 `device_bridge` 对端工具），高风险操作必须先经主人在屏幕上点「确认执行」。
- **跨板宠物互动**：复用 `device_bridge` 的 HMAC 签名 `/call` 与双向直连链路，支持两块板之间**串门、玩耍、送礼、传话、夸夸**，还能让自家宠物**给对端宠物委派任务**（对端默认只放行只读命令）。
- **与 `device_bridge` 双向跳转、与 O5 Harness 联动**：设备桥应用顶栏有「宠物」按钮、语音说「宠物 / 松果灵宠」可直达；宠物界面有「设备桥」按钮、说「设备桥」可返回；也可让官方 O5 小松助手通过 localhost 工具照顾宠物、代发社交互动（不开放 shell）。
- **2.0 小屏重构 + 完整 Agent 交互**：底部 5 Tab（陪伴 / 对话 / 实时画面 / 工具 / 定时），所有主按钮热区放大到 46–54px；对话页为可滚动气泡流（支持回填后台历史、清空、快捷提问与朗读）；实时画面页用 `camera.Camera(480×320)` 直播并可「拍一张」或「问问宠物」（走隐私确认弹窗后识图）；工具页可查看 18 项内建能力、运行/删除自定义工具，并提供「＋ 查温度 / ＋ 磁盘占用 / ＋ 进程排行」三个一键添加预设；定时页可开关/删除任务，3 个模板（每天 08:00 汇报、每 30 分钟巡检、21:30 提醒休息）直接创建「会执行 Agent」的任务，也支持 `once` / `daily` / `interval` 三种周期与语音添加。
- **3.0 合并为单一应用（原 DeviceBridge 前台应用退役）**：首页只保留一个「松果灵宠」App 图标与一份代码/进程；底部 6 Tab（陪伴 / 对话 / 画面 / 工具 / 定时 / **设备**，各 100×46）。「设备」页承接原 DeviceBridge 2.x 能力：本机 / 链路 / 对端状态条、6 个跨板动作（测试连通 `ping`、系统信息 `sys.info`、对端拍照 `camera.capture` 并回传预览到陪伴页舞台、补光灯 `led.set` 乐观切换+失败回滚、AI 互聊、问对端 AI）、刷新状态与最近结果卡；跨板调用走本机 Agent 的 `/harness/<peer>_<tool>` 与 `/ai/chat`（仅 127.0.0.1）。顶栏「设备桥」按钮和语音「打开设备桥 / 设备桥」现在只切到「设备」Tab，不再退出本应用；后台 `switch_app=device_bridge` 事件同样映射为切 Tab；语音新增「测试连通」「对端拍照」「打开对端补光灯」「AI 互聊」「问对端AI：…」等桥接意图。合并后 `device_bridge/app/` 仅作历史参考保留，板端不再安装独立设备桥前台应用（后台 `dbridge` Agent 不变）。

- **3.6 动态场景（四季 × 时段自动切换 + 宠物与背景互动）**：
  - **16 套场景主题按真实时间自动切换**：季节（3–5 春 / 6–8 夏 / 9–11 秋 / 其余冬）× 时段（05–10 晨光 / 10–16 白天 / 16–19 黄昏 / 其余夜晚），共 `spring/summer/autumn/winter × morning/day/dusk/night` 16 个主题；例：12 月上午 9 点 = `winter_morning`（近白冷晨光 + 雪景），夏夜 21 点 = `summer_night`。每个主题 4 形态各 1 张 612×340 舞台底图（64 张）+ 9 表情 × 2 姿态精灵图（1152 张），共 1216 张 16.78MB，与旧 3.5.1 精灵同坐标同源裁切；主题缺图回退 `winter_day`。主题状态存后台 `scene.theme_override`，手动选季节/时段可固定，`auto` 回自动。
  - **宠物和背景真的会互动**：冬季舞台右侧小路牌旁可**堆雪人**（3.2s 分阶段生长动画：底球→中球→头→围巾/纽扣/五官/树枝手/小桶帽，雪人落盘 `scene.snowman` 仅在冬季显示，语音「拆掉雪人」收走）；**打雪仗**（联机时向对端发 `pet.social(kind=play,text=来打雪仗！)`，本端抛雪球抛物线 + 命中雪雾，对端收到后播放被击中特效；无对端时降级本地练投雪球）；春追花瓣 / 夏夜扑萤火虫 / 夏昼追蝴蝶 / 秋扫落叶。环境粒子随主题变化（冬 20 雪点、春 12 花瓣、夏夜 10 萤火虫、夏昼 7 光点 + 2 蝴蝶、秋 12 落叶，全部限制在舞台内不压 Dock）。「玩耍」抽屉的第三行随季节变成对应玩法（如冬季「堆雪人 / 冬季限定」「打雪仗 · 联机」），点选后先走既有 `play` 照顾动作（零新增照顾 op），成功后播特效。
  - **语音与 AI 都能指挥场景**：确定性语音快车道（无 Key 也能用、有 Key 不依赖模型自觉）识别「堆雪人 / 拆掉雪人 / 打雪仗 / 下雪 / 追花瓣 / 扑萤火虫 / 扫落叶 / 追蝴蝶 / 换成春天 / 切换到夜晚 / 回自动场景 / 现在是什么场景」，并排在应用切换之前（「切换到春天」不会被误判为打开名叫“春天”的应用）；问句/教程类（「怎么堆雪人」）不误触发。云端 LLM 新增本机 `pet_scene` 工具（仅 owner，远端 peer 不可调用）：`set_theme / season / auto / snowman / clear_snowman / snowball / petals / fireflies / leaves / butterflies / status`；系统提示词注入当前场景与玩法说明。
  - **后台接口**：`POST /pet/action {"op":"scene","action":...}` 支持 `status / set_theme / auto / season / snowman / clear_snowman / snowball / petals / fireflies / leaves / butterflies`；`play` 可带 `scene_action`；`ui_snapshot().scene` 返回 `theme/theme_override/auto_theme/label/snowman/snowman_visible/last_event`；场景变化通过 `scene` 事件广播给前台（含从非冬季堆雪人时补发的 `theme` 事件）。
  - **说明**：3.6 是 V1（四季×时段主题 + 粒子）+ V2（互动/联机事件 + 语音/AI 指令）落地；运行时美术为预生成的 16 套本地素材；**云端实时生图/场景导演（V3）已在 3.7 接入**（见顶部 3.7 说明）。
  - **验证**：前台 `test_pet_ui.py` **77 项通过**（新增 `SceneThemeV36Tests` 7 项：时间映射、四季抽屉、堆雪人成功/失败、联机雪仗、scene/social 事件与回填、16 主题粒子与全部特效渲染）；后台全量 **202 项通过（skipped=1）**（新增 `SceneV36Tests` 5 项：状态持久化/旧存档兼容/时间映射、op=scene 各动作与打雪仗降级、play+scene_action、无 Key/有 Key 语音快车道、`pet_scene` 工具 schema/权限/执行）；板 A 实屏端到端 **17/17 PASS**（含冬季场景切换、冬季玩耍抽屉、堆雪人动画与落盘、清雪人回自动恢复；实屏见 `docs/images/pet36-*.jpg`，16 主题与互动预览见 `pineapet/tools/previews/` 与 `docs/images/pet36-ui-*.jpg`）。

> 投稿用简介与演示视频：[docs/作品简介.md](docs/作品简介.md) · [docs/demo.mp4](docs/demo.mp4)（2 分 07 秒，1280×720，旁白 + 界面演示）

- **3.5.1 舞台背景铺满（去空置感）**：舞台背景由「356×204 精灵小视口 + 大片纯色面板」改为**一张铺满整块 612×340 舞台的夜晚松果森林空地场景**（`assets/stage_<form>.jpg`，4 个成长形态各一张，中心光晕/能量环随形态主题色变化）：星空、弯月、远山与松林剪影、左右大松树、挂灯与枝头星饰松果、顶部 8 颗串灯、苔藓草地与花草蘑菇、左下松果篮、右下木路牌、萤火虫与中央光环；精灵图 `s_<form>_<face>_<pose>.jpg` 与舞台底图从同一张 3× 超采样母图裁切、像素对齐（仍为不透明 RGB JPEG，运行期无 alpha 依赖、不增加绘制次数）；`_render_home_stage_base` 按当前形态绘制 `stage_<form>.jpg`，精灵视口边框已去掉，素材缺失时自动退回纯色卡片与矢量兜底。预览见 `pineapet/tools/previews/`。
- **3.5 小屏 UI 简化（隐藏底栏，左右滑动切页）**：640×480 屏幕去掉占 46px 的底部 6 Tab 导航栏，6 个页面（陪伴 / 对话 / 画面 / 工具 / 定时 / 设备）改为**在屏幕空白处左右滑动切页**（横向位移 ≥56px、横向占优且按下 ≤1.2s 才生效，切页后 200ms 内屏蔽点按防误触，首尾不循环），底部只留 28px 高的滑动指示条（‹、6 个圆点、当前页名、›），圆点两侧箭头热区可点按翻页。顶栏 42→36px 并去掉「设备桥 / 退出」大按钮（只留徽章、名字、Lv 胶囊、阶段小字、松果币与在线胶囊）；状态条 6 项→4 项（饱食/心情/精力/亲密），EXP 改成舞台底缘 4px 细线。舞台由 222px 放大到 **340px**（612×340）不放其他页；「喂食 / 玩耍 / 训练 / 睡觉」4 个照顾键收进舞台底部悬浮 Dock（4 个 56px 圆形图标键 + 264px 语音长条），点击仍弹对应操作抽屉。底部大「更多」键移除，入口缩成舞台右上「更多」小胶囊（与「档案」并列），「退出应用」移入「更多」抽屉第 7 个瓦片；其余页（对话输入条、实时画面取景框、工具/定时列表、设备结果卡）全部上移为滑动条让位，所有正文热区收在 y≤420 内。
- **3.4.1 定时任务可靠性（真机暴露后修复）**：
  - **后台 Agent 随板上电自启 + 崩了自动拉起**：板端新增 `/etc/init.d/S92dbridge`（`start/stop/restart/status`），由 `rcS` 按 `S??*` 顺序启动，内部用守护循环跑 `python3 -m dbridge.cli agent --config /root/devicebridge/agent.json`，进程退出 3 秒后自动重启，日志仍写 `logs/agent_stdout.log`。此前 Agent 只能手动拉起，板子一重启（或进程自己退出）宠物、定时任务、云端对话就全部静默停摆——这是「定时任务明明设了却不响」的根因。
  - **定时任务的提示词不再被当命令跑**：任务型定时原来复用主人对话链路，云端不可用时会落进「本地本领」兜底，把中文提示词直接丢给 `/bin/sh`（真机出现过 `/bin/sh: line 1: 了。: command not found`）。现在定时任务以 `allow_reflex=False` 进入大脑，禁用 shell 反射；云端不可用时只送提醒并记 `last_ok=false`，绝不乱执行。
  - **不再被正在进行对话挤掉**：定时任务执行会排队等 20 秒（`chat_owner(wait_s=20)`），而不是立刻回「我还在忙着上一件事」然后失败。
  - **任务页看得见上次结果**：纯提醒类也会写 `last_ts / last_ok / last_result`（以前永远为空），每行副标题追加「· 上次 08:44成功 / 08:52失败」；后台 Agent 未运行时，定时页顶部直接警示「⚠ 后台 Agent 未运行，定时任务此刻不会触发」，避免被误读成「任务丢了」。
  - **被杀之后还能正常打开**：`claim_busy()` 以前只要发现 `/maixapp/modelbest/run/busy` 存在就直接报「设备忙」，进程被杀/OOM/断电留下的残留标记会让宠物永远打不开（板 A 今天就踩到：残留 `4493` 挡住了启动）。现在会读标记里的 PID 并探测存活（Linux 走 `/proc/<pid>`，Windows 走 `OpenProcess`），归属进程已死就接管重写、存活才继续拦。
  - **注意**：任务型定时要真正干活（汇报状态、巡检温度）仍需要云端大脑在线，也就是板子必须连上 Wi-Fi 且有默认路由；只有 USB 网卡时云端不可达，任务会降级为「只送到提醒」。

- **Agent 能力 P0（后端，2026-12-24，详见 `device_bridge/README.md`）**：
  - **每轮轨迹可查**：`<状态目录>/turns.jsonl` 每轮一行（模式、每步耗时、工具名/成败/耗时、`tools_used`、`claim_mismatch`、降级/错误），`POST /pet/action {"op":"turns","limit":N}` 读回；busy 也留痕。
  - **不吹牛校验**：一个工具都没调却回复「已经/已 + 设置/打开/关闭/记住/忘掉/搞定…」时，自动在回复末尾补「（说明：这一步我还没真的调用工具执行，要我现在动手吗？）」并在返回体和轨迹标 `claim_mismatch`。
  - **真云评测**：`device_bridge/tools/eval_agent_live.py` 20 条场景（状态/应用/硬件/定时/记忆/闲聊/条件多步）跑板端 `127.0.0.1:17800`，统计命中率、平均步数、P50/P95、busy/降级率、`claim_mismatch` 率；结果在 `device_bridge/tools/eval_results/`。
  - **评测逼出的修复**：小模型被问温度/IP 会拿历史旧值甚至编 IP、说「把补光灯关掉」只回文字——把板子状态/进程/补光灯/拍照/记忆这些规则明确的诉求并入确定性快车道（`_quick_device_intent`，带「如果/超过/否则/先…再」的条件句仍交云端 Agent）；反射「记住：…」补记 `pet_memory` 工具名；`_looks_like_action_request` 补「关闭/关掉/开灯/补光灯」。
  - **真云结果（板 A）**：基线 15/19（79%，4 条 MISS、1 条 `claim_mismatch`）→ 只加提示词反而掉到 11/19（57.9%）→ 扩展快车道后 **19/19（100%）**，其中 17 条走快车道（30~200ms，拍照 3.2s 为相机耗时）、3 条走云端 Agent 全对，闲聊 1/1 克制，P95 2717ms，busy/降级/`claim_mismatch` 均 0；`test_pet.py` 80 项、后端全量 180 项通过，`test_pet_ui.py` 66 项不受影响。

- **Agent 能力 P1（后端，2026-12-24，详见 `device_bridge/README.md`）**：
  - **多步规划预算**：`_run_brain` 步数硬上限 8（`chat_owner` 取配置 `max_steps`，板 A 为 4），最后一步或剩余时间不足时注入【预算提示】要求直接收尾、做不到就如实说；`stop_reason` 区分 `reply / pending_confirm / steps_limit / budget_time / stalled`。
  - **循环 / 无进展检测 + 失败换法**：同轮重复调用不执行（`duplicate_call`，`dup_skipped` 计数）；整步全失败记一次 `stall`，连续 2 次直接 `stalled` 收尾，单次失败则追加【系统校验】要求换工具/换参数/缩小目标（`recoveries` 计数），成功一步清零。
  - **记忆与日记进上下文**：owner 会话的历史窗口从 5 轮扩到 8 轮并带 2600 字符预算；系统提示注入最近 2 篇日记作背景（远端会话不加载日记）；配合既有长期记忆注入。
  - **读文件快车道 + 诚实校验补漏**：带绝对路径的读请求直接 `board_fs(read|list)`；提示词第 12 条扩到文件/目录/条件句；`CLAIM_DONE_RE` 增补「检查了/查过了/读取了/试过了/确认过了」，不再放过「我检查了…」这类没调工具的假话。
  - **真云结果（板 A，P1 场景组 21–28）**：首轮 2/5（40%，模型在文件/条件题上 0 步凭印象答）→ 收口 + 历史隔离后 **5/5（100%）**，其中 3 条云端 Agent 决策（多步 df / 磁盘条件 / 温度条件）全对、2 条文件读走快车道，闲聊克制 3/3，回复要点 2/2，P95 3462ms，`claim_mismatch` 0；全量 28 条 23/24（95.8%），尾部 3 条降级系云端限流、单跑复测恢复。`eval_agent_live.py` 默认开跑前清空旧对话保证评测隔离（`--keep-history` 可关）；`test_pet.py` 88 项、后端全量 188 项通过。

- **Agent 能力 P2（后端，2026-12-24，详见 `device_bridge/README.md`）**：
  - **系统级纠偏重试（不再只靠提示词）**：模型「无 tool_calls」时系统最多纠偏 2 次（第二次提示「这是第二次提醒…必须直接发出工具调用」），并统一识别空头承诺（「我这就去查」）、实时数据/文件请求 0 步直接答（磁盘/内存/温度/IP/进程/文件/目录/哪些应用…）、没调工具却声称已做（「我检查了 / 补光灯闪了三下 / 拍好了」且该轮没调对应工具）；「要不要我帮你…」这类提议句和状态播报不误判，闲聊不打扰。
  - **真云评测扩到 32 条**：新增 P2 场景 29–32——真多步 `board_fs+board_shell`（#29）、条件动作 `board_sys+board_led`（#30）、读不存在文件后换读 `/etc/hostname` 的失败换法（#31）、「先看 /proc/loadavg 再用一句话告诉我」先…再守卫（#32）；新增 `expect_all` 多工具全命中校验、`content_ok` 回复要点、逐题清空历史隔离、`--only` 跨套件、`--interval`（全量建议 3s 避开云端限流）、meta 读 `ai.model`；`--suite {p0,p1,p2,all}`。
  - **真云结果（板 A，全量 32 条终测）**：工具命中 **28/28 = 100%**（其中确定性快车道 19 条、云端 Agent 决策的 9 条工具题 **9/9** 全对），闲聊克制 **4/4**，回复要点 **4/4**，平均步数 0.97，P95 3172ms / Max 5356ms，busy 0%、降级 0%、`claim_mismatch` 0；#31 真云走出「失败→系统校验→换文件读」链路（2 步 `board_fs→board_fs`、`stop=reply`、`recoveries=1`）。真云还逼出两处产品级 bug 修复：`pet_board.py` 漏导入 `redact_text` 导致 `board_fs` 读文件/JSON 全失败（此前快车道误计 HIT）、`fs_op("stat")` 对不存在路径抛异常改为返回 `exists:False`。
  - **诚实说明**：100% 里 19 条是快车道兜底，模型决策面是 9 条工具题 + 3 条上下文题（#25–#27 凭注入的记忆/日记/历史作答），2.5B 单次仍有随机性；评测默认逐题清空对话，读数前注意 `--interval 3` 以避免云端 400 降级被算成失败。`test_pet.py` 97 项、后端全量 202 项（skipped=1）、`test_pet_ui.py` 77 项通过。

- **Agent 能力 P3：外部 HTTP 工具层（2026-12-24，详见 `device_bridge/README.md`）**：
  - **外部工具注册表**：新增 `dbridge/pet_ext.py`，配置文件 `/root/devicebridge/pet/pet_tools.json`（0600，原子写，最多 10 个），每条是 `name / description / method / url / params(JSON Schema) / required / param_in / timeout_s(1~15s) / risk(read|write|dangerous) / max_response_chars / headers / auth(token_file)`；只允许 http/https 固定 URL（模型不能传 URL、禁云元数据地址），支持 GET query / POST JSON、bearer 或自定义 header 认证（token 只读自 0600 文件，不进上下文/日志/回复），响应截断并脱敏。
  - **模型侧动态注入**：仅 owner 会话把启用的外部工具拼成独立 function schema，并在系统提示词第 14 条列出（对端 `peer:*` 不暴露、直接调用返回 forbidden；不会顶替同名内建工具）；`read` 直接执行，`write/dangerous` 复用屏幕确认（未确认不发 HTTP，批准后只执行一次）；点名外部工具时跳过所有确定性快车道，0 步不调也会被系统纠偏。
  - **管理入口**：CLI `python -m dbridge.cli ext-tool --action list|add|remove|toggle|run`（支持 `--config … --device a` 经 SSH 下发，或板端 `--file` 直接操作）；`/pet/action` 新增 `ext_tools / ext_tool_add / ext_tool_remove / ext_tool_toggle / ext_tool_run`；`/pet/tools` 与 `tool_list` 返回 `external_tools / external_count`，前台工具页标题旁显示「· 外部工具 m 个」。
  - **真云结果（板 A）**：评测扩到 33 条（`--suite p3` 新增 #33 外部工具场景，板端临时本地 HTTP mock 服务 + CLI 登记 `weather_board`/`light_board`）：首轮被板载温度快车道截胡（MISS）→ 修快车道豁免后 **#33 HIT：agent 1 步 2418ms、`weather_board`、回复「北京 23℃」、mock 日志确认真实 `GET /weather?city=北京`**；全量 33 条 **工具命中 29/29=100%**（云端 Agent 决策 **10/10**）、闲聊克制 4/4、`recoveries=1`（#31）、`claim_mismatch=0`；回复要点 4/5（#25 一次云端 400 限流降级，等 20s 单跑复测 OK 命中）。写确认真机验证：`ext_tool_run light_board` 先返回 `needs_confirmation`（mock 无 POST），`approve` 后才发 1 次 `POST /light {"on":true}`。
  - **测试与清理**：`test_pet.py` 113 项（`P3ExternalToolTests` 8 项用本地 mock HTTP 覆盖注册表/schema/认证脱敏/超时截断/写确认/对话调用/管理入口/CLI）、后端全量 213 项 OK（skipped=1）；板 A 部署 `pet_ext.py` 及同期 `pet_scene_ai.py` 等后端文件（备份 `*.v342p3.bak`），评测后已删除 mock 工具注册并清空测试历史，`external_count=0`、定时仍为原有 2 条、记忆 0 条。结果归档 `2026-12-24_p3_33_r2.json`、`2026-12-24_p3_all_r1.json`。

- **Agent 能力 P3-D：MCP 协议适配（只接协议，2026-12-24，详见 `device_bridge/README.md`）**：
  - 新增 `dbridge/pet_mcp.py`：纯标准库 Streamable HTTP + JSON-RPC 2.0 最小客户端（`initialize → notifications/initialized → tools/list(分页) → tools/call`），兼容 JSON 与 `text/event-stream` SSE，复用 `Mcp-Session-Id` 并在会话失效时自动重握一次；统一错误码、禁跳转/代理、只暴露 origin，`structuredContent` 优先与 `isError` 工具级错误归一。
  - `pet_tools.json` 支持 `mcp_servers`（最多 3 个服务、单服务 6 个工具、MCP 工具总数 8），服务字段 `name / url / risk / timeout_s / max_response_chars / enabled / headers / auth(token_file)`；**`risk` 默认 `write`**（只读服务需显式 `read`）；工具映射为 `mcp_<server>_<remote>`，进入与 HTTP 工具相同的动态 schema、owner-only、屏幕确认、脱敏截断与纠偏链路。
  - CLI `ext-tool` 新增 `mcp-list / mcp-add / mcp-remove / mcp-toggle`，`run --name mcp_*` 可直接调用；提示词第 14 条涵盖 HTTP/MCP 工具。
  - 修复真云逼出的兜底 bug：云端失败时 `_run_brain` 不再直接解包 `_reflex_owner()`（点名外部工具时返回 `None`），改为诚实降级文案 + `mode=local_fallback` + `ai_status`。
  - **验证**：`test_pet.py` 127 项（新增 `P3McpProtocolTests.test_111–118`，本地 mock MCP 覆盖握手/分页/SSE/bearer/脱敏/超时截断/写确认/会话重握/CLI/纠偏/兜底回归）、后端全量 227 项 OK（skipped=1）、`test_pet_ui.py` 82 项 OK；板 A 协议冒烟与真云链路通过（清空旧历史后 `chat`「用 mcp_demo_weather_now 看看成都天气」→ `mode=agent`、`tools_used=["mcp_demo_weather_now"]`、回复「成都 23℃」，mock 收到 `tools/call weather_now {"city":"成都"}`），测试后 mock/临时配置/历史已清理，`external_count=0`、定时 2 条、记忆 0 条；归档 `tools/eval_results/2026-12-24_p3d_mcp_smoke.json`。

- **Agent 能力 P3-E：能力可视化管理（手机扫码配置页，2026-12-24，详见 `device_bridge/README.md`）**：
  - 工具页右上新增「＋ 扫码加能力」按钮（标题旁显示 `HTTP n / MCP 服务 m / 工具 k`）；语音/文本说「添加能力 / 能力管理 / 管理能力 / 扫码加能力 / 打开添加能力 / 能力配置」也能直达 `extcap` 抽屉（语音只做轻量入口，不在语音里口述 URL / JSON / token）。
  - `extcap` 抽屉：左侧一次性二维码 / 过期卡片 / 未开启占位，右侧显示 HTTP 与 MCP 服务数量、手机访问地址、6 位配置码与 `剩余 M:SS` 倒计时、操作步骤；底部「重新生成二维码 / 生成配置二维码」「关闭配置页」；打开后自动 `ext_setup_begin`，关闭 `×` / 点面板外 / 切页 / 打开其他抽屉都会清本地会话并 `ext_setup_cancel`（晚到结果同样取消），过期自动显示过期态。
  - 手机扫码打开内联一次性配置页：查看 / 启停 / 删除已有 HTTP 工具与 MCP 服务，添加或更新 HTTP 工具 / MCP 服务；HTTP 只做配置校验，MCP 保存前真实握手 + `tools/list` 探测，失败不落盘；token 只填板端 `token_file` 路径、不进配置正文也不回显。保存后 `tool_changed` 事件驱动工具页静默刷新。
  - **验证**：后台新增 `dbridge/ext_setup.py`、`pet_ext.probe_mcp_spec`、`/pet/action ext_setup_* / ext_mcp_*` 与 `tool_list/tools_snapshot` 外部服务字段；`test_pet.py` **132 项 OK**（新增 `P3ExtSetupTests` 5 项）、后端全量 **232 项 OK（skipped=1）**；`test_pet_ui.py` **69 项 OK**（新增 `test_74–76` 覆盖按钮/语音入口、二维码与过期态、关闭取消与 `tool_changed` 刷新）；板 A 已部署前台 `main.py` 与后端并完成真机冒烟（开启配置页 → 页面/状态/错码与跨站拒绝 → HTTP 保存/停用/删除 → mock MCP 探测/保存/`ext_tool_run` 返回北京 21℃/停用/删除 → 取消后页面 410），测试后 `external_count=0`、临时文件清空、Agent 运行正常；归档 `device_bridge/tools/eval_results/2026-12-24_p3e_cap_setup_smoke.json`。

- **3.4 主动性 + 成长沉淀 + 云端真跑自检（界面再简化）**：
  - **它会自己决定做什么（本质上是 Agent，不是写死台词）**：后台新增长驻「主动生活引擎」`_maybe_life()`——只在界面活跃、且主人没在聊天时触发，两级决策：**本地规则兜底**（饿了/困了/心情低/很久没人理/深夜）先选动作（`look / stretch / stroll / hum / beg / miss`），**云端 LLM 低频自省**（默认间隔 15 分钟、每天最多 16 次、23:00–07:00 静音段只做不说）在配额内让它自己挑一句人话；没有 Key 或调用失败自动退回本地文案。整套跑在独立线程，不阻塞 5 秒心跳，也不会打断正在进行的对话。
  - **前台只负责演**：`life` 事件携带 `act / face / text / silent / reason`，前端把表情叠到场景精灵上、`stroll/stretch/hum` 时舞台轻微上下浮动（±2px）、`stretch/look` 撒星光、`stroll/hum` 撒青绿光点、`beg/miss` 撒爱心；气泡改成**排队播放**（最多积 3 句），不会互相覆盖或闪一下就没。
  - **日记 / 成就 / 周报 / 导出（档案抽屉里）**：「档案」底部原有「换个名字」旁新增 **日记 / 成就 / 周报** 三个入口。日记每天跨天自动结算（真实数据先落一篇，再让云端 Agent 用自己的第一人称口吻重写，失败保留模板；最多存 60 篇），也能点「写今天的日记」立刻写；成就为 10 个数值型目标（照顾 50/200 次、帮干活 20 件、1000 EXP、Lv.10、好友 3 位、社交 20 次、拍照 10 张、日记 7 篇、连续 3 天），解锁即发松果币；周报汇总最近 7 天 EXP/照顾/干活/社交/聊天与 7 天柱状、连续陪伴天数、最擅长技能、本周新成就；「导出成长档案」把脱敏 JSON（不含 Key/Token）写到本机 `pet/exports/`。
  - **AI 全链路自检（真跑）**：「AI 设置」抽屉右栏新增「全链路自检」按钮，点一下依次真实发一次对话、真实合成一次朗读，识图**只校验配置不自动上传**（仍保持「须主人确认」），结果按 ✅/❌/✋/－ 逐项回显。
  - **界面更简**：顶栏去掉经验百分比胶囊（进度看状态条与档案），首页维持「舞台 + 四照顾键 + 说话 + 更多/档案」，全部新能力收进抽屉，不新增 Tab、不新增素材（复用 4 形态 × 9 表情 × 2 呼吸帧的现有精灵）。

- **3.1 底部抽屉交互（为 640×480 小屏减负）**：陪伴页不再堆叠所有按钮——「喂食 / 玩耍 / 训练 / 睡觉」4 个照顾键（各 148×54，带当前数值副标题与 `›`）点击后从底部弹出对应**操作抽屉**，选好具体选项（如松子/蜂蜜蛋糕、贴贴/捉光点/找对端玩、开始特训/对端陪练、盖被子/叫醒）才真正下发请求；「拍照 / 识图 / 串门社交 / 好友来信 / 委派对端 / 朗读」收进「更多」抽屉（2×3 大瓦片，可原地切换二级抽屉）；舞台右上角新增「档案」胶囊，点开查看四维、成长、本领熟练度、社交成就并可「换个名字」。抽屉是模态的：点面板外或 `×` 关闭、点面板空白不误触底层六 Tab；打开抽屉不发请求，选行才执行；语音新增「打开档案 / 更多操作」可直接拉起对应抽屉，切页/任何语音指令自动收起。照顾/改名结果里的四维、等级、`resting`、名字会立刻回填界面，不等下一轮 2 秒轮询。

- **3.3 远端配置（板端二维码设置页 + 公网服务器设备注册表）**：「更多」抽屉顶部在「AI 设置」下新增整行「远端配置」入口（未配置/待扫码/已注册标签）；点开后未配置时自动生成一次性二维码（临时端口，手机/电脑扫码打开移动端配置页），填写远端服务器域名或 IP（可带端口）、设备 ID、设备名称，先预检连通性与唯一性再「测试并保存」，板端热更新 `agent.json`（`remote_url` / `device_id` / `device_name`，保留 token）并立即注册，无需重启 Agent；已配置时显示服务器、注册/在线状态与 30 秒自动心跳，可「重新生成二维码」修改或「清除远端配置」停止注册。设备端按 `device_id` 与 `device_name`（大小写不敏感）向服务器 `/remote/register` 幂等注册，冲突返回 409 `device_id_conflict` / `name_conflict`；服务器端注册表落盘 `registry_file`，`/remote/devices`、`/remote/devices/<id>` 可查询。语音说「远端配置」可直接拉起抽屉并自动生成二维码；关闭抽屉/切页/点面板外即取消并关闭临时端口。**v3.3 暂不做鉴权，仅建议部署在可信内网或临时公网测试，公网长期使用请前置 HTTPS 与访问控制**。

- **3.2 扫码配对配置 AI Key（板端「AI 设置」抽屉 + 手机/电脑配对页）**：「更多」抽屉顶部新增整行「AI 设置」入口（未配置标「待配置」、配对中「待扫码」、已连接「已连接」）；点开后抽屉左侧用纯 Python 生成的一次性二维码（`dbridge/qr_py.py`，Model 2 / ECC M / 版本 1–10）展示配对页地址，右侧显示状态、当前模型、板端访问地址、6 位配对码与 `剩余 M:SS` 倒计时。配对页由后台 `AiSetupManager` 在临时端口提供内联深色移动端页面（不发任何外部资源）：选择 ModelBest / OpenAI / DeepSeek / 自定义，填写 Endpoint、模型与 API Key（密码框可切显示），先发一次真实最小请求测试连接，通过后点「测试并保存」原子写入 `ai.key`（0600）并热更新 `agent.json` 的 `ai.endpoint/model/enabled`，无需重启 Agent，板端抽屉立即切到「已连接」并提示可对话；也可在抽屉里「重新生成二维码」换 Key 或「清除 API Key」回到本地模式。一次性配对码 5 分钟有效、错码 8 次作废、关闭抽屉/切页/点面板外即取消并关闭临时端口；旧版终端 `set-ai-key` 仍保留。

> **v3.4.1 定时任务修复验证（2026-12-24 上午）**：`test_pet.py` 增至 **69 项**（新增 `ScheduleReliabilityTests` 4 项：纯提醒写 `last_ok/last_result`、无 Key 时任务提示词绝不落 shell 反射、忙碌时排队 20 秒后照常执行、普通对话仍立即回 busy），`test_pet_ui.py` 增至 **66 项**（新增 `ScheduleUITests` 2 项：副标题显示上次成功/失败、离线时显示后台未运行警示；`BusyClaimTests` 2 项：残留 busy 被接管、活进程的 busy 仍然拦住），`render_preview.py` 的定时页预览同步补上「上次」状态位。板 A 实测：`/etc/init.d/S92dbridge start` 起守护进程后 `status` 正常，**直接 kill 掉 Agent 10 秒内被拉起**（日志出现 `agent exited, restart in 3s` + 新的 `agent_started`）；板子 08:34 重启后 Agent **没有**自启（当时还没装自启脚本，`agent.pid` 还停在前一晚的 41521），这正是定时任务不响的现场。修复后定时任务真跑：`once(2 分钟)` 与 `interval(1 分钟)` 准点各触发、`daily` 下一次正确排到明天 08:00，纯提醒写「已提醒」，云端不可达时任务型记 `云端暂不可用，只送到提醒：<标题>`（不再出现 `/bin/sh: 了。: command not found`）；实屏截图 `docs/images/v34/p7_11_sched_page.jpg` 显示「上次 07:00·」「上次 08:37✓」。**当前板 A 只剩 USB 网卡、没有默认路由**（`wlan0` NO-CARRIER、扫描能看到 `ZLSW_office_2.4G` 等热点但未关联），所以云端任务在本机仍需等 Wi-Fi 连上才真正执行。
> **v3.4.1 联网后复测（2026-12-24 09:10，板 A 已连 Wi-Fi `10.113.129.218`，默认路由 `10.113.128.1`）**：`ai_probe` 全绿（chat **261 ms「在的」**、tts **800 ms「约 4.32 秒」**、vision=manual）；云端对话 1208 ms 走 `mode=agent`，回复「心情 100，精力 24，有点困但很开心，呼呼大睡中～」；**任务型定时真执行**——`once(1 分钟)` 触发后 `last_ok=True`，结果为「已用工具核对：当前时间戳…本机可用内存 252.4MB；温度 42.4℃，未触发提醒。」；用户自己那条 `interval(30 分钟)`「定时巡检」也拿到真实云端结果「温度 42.4℃，内存总量 447MB、可用 268.5MB；未超过 70℃，一切正常。」。也就是说：Agent 自启 → 到点触发 → 排队拿锁 → 云端带工具执行 → 结果留痕，这条链在联网状态下整条跑通了。
> **v3.4.0 本地验证（2026-12-23）**：`device_bridge` 全量回归 **165 项（1 项按环境跳过；其中 `test_pet.py` **65 项**（含 `test_58b_manual_diary_works_on_quiet_day`：零计数日也允许手动写日记、同日覆盖不堆叠），新增 `GrowthDigestAndLifeTests` 21 项覆盖跨天日记结算/空天不写/计数入账/成就解锁与幂等/周报汇总/导出脱敏/LLM 日记与回退/主动行为优先级与静音段/事件与配额/无 Key 本地化/间隔与 UI 门控/自检三态/新 ops/语音意图）；`pineapet/test_pet_ui.py` **62 项通过**（新增 `GrowthAndProactiveLifeUITests` 8 项：`life` 事件驱动动作与表情覆盖、静音不发声、气泡排队上限与顺序、档案三入口几何与分派、写日记/导出真实下发 `diary_write`/`export`、AI 抽屉「全链路自检」下发 `ai_probe` 并回填结果、日记/成就/周报真实数值渲染、顶栏已去掉经验胶囊）；`render_preview.py` 扩到 **29 个状态**（新增 `preview_25_home_proactive_life.png`、`preview_26_sheet_diary.png`、`preview_27_sheet_achv.png`、`preview_28_sheet_report.png`、`preview_29_ai_probe_result.png`）。**v3.4.0 已部署到板 A 并完成两套真机验证（2026-12-23 深夜 / 板端 12-24 凌晨）**：板 A 的 USB 网卡地址 `10.145.24.1` 可 SSH（旧地址 `10.145.25.1` 全程丢包），且板端 `ai.key` **已配置真实 Key**（ModelBest，模型 `MiniCPM5-15B-A2.5B`），因此「云端 AI 全链路真跑」是在真实云上跑通的，不是 mock。
> - **后台真跑脚本 7/7 PASS**（`/root/backend_live_v34.py`）：`ai_probe`（chat 254 ms「在的」、tts 754 ms「约 4.32 秒」、vision=manual 仅校验配置）→ 手动写日记触发真实云端重写（返回 `author=self`）→ 成就 5/10 → 周报 7 天序列 → 脱敏导出落盘 → 主动生活事件 → 状态字段回读（`diary_count/streak/achievement_got/achievement_total`）。
> - **实屏脚本 `PET7_E2E_PASS` 10/10**（`/root/live_test_pet7.py`，产物 `docs/images/v34/p7_01…p7_10.jpg` + `pet7_live_result.json`）：3.4.0 启动并读到 Lv.11 / 日记 2 篇 / 成就 5/10 → 档案三入口几何 `(26,414)/(184,414)/(322,414)/(460,414)` → 日记抽屉读到真实云端日记「今天我把松果整理得整整齐齐，等主人回来一起玩超开心！希望晚上能收到主人的摸摸。」 → 点「写今天的日记」后界面出现新的云端重写「今天和主人聊了句甜甜的天，尾巴都开心得晃来晃去～明天也要一起玩呀，我准备好啦！」 → 成就 5/10 且已解锁项与后台一致 → 周报 7 天柱状/五维/最擅长技能「命令 Lv.7」 → AI 抽屉「全链路自检」在界面上跑出 chat **327 ms · 在的**、tts **651 ms · 约 4.32 秒**、vision **manual** → 等待 165 s 收到主动生活事件 `act=sleepy, face=sleepy, reason=resting, quiet=true`（深夜静音段只演动作不出声，气泡为空）→ 收尾回首页 5913 帧无异常 → 退出后 `busy` 清空。
> - **真机踩坑与修复**（已回写代码）：旧 quiet-day 模板「安安静静…有点想主人」被云端内容安全拦下（HTTP 400），模板改为「今天板子里挺安静的，我把松果整理了一遍，等主人回来再一起玩。」且日记 prompt 明确要求「轻松愉快、只写小事和期待，不要写孤独/难过/离别」；手动写日记在零计数日被 `close_day(force=True)` 直接拒掉，改为允许写「安静的一天」；`_self_diary` 的异常不再静默而是打印 `[pet] diary rewrite skipped: …`。
> - **测试环境注意**：实屏测试前必须停掉桌面启动器（`pkill -f '/maixapp/apps/launcher/launcher'`），否则 `display.Display()` 报 `VO init failed`；测完要重新拉起 `launcher_daemon`，否则板子停在无启动器状态。
> - **跨板成功路径仍缺板 B 真实 IP**（板 B 从未部署，`.maixpy/device_bridge.direct.dev.json` 里 `devices.b.ssh.host` 仍是 `127.0.0.1`）。
>
> **v3.3.0 远端配置验证（2026-12-23）**：`device_bridge/test_remote.py` **11 项通过**（设备 ID/名称唯一性与持久化、同名大小写冲突、`registry_file` 与空 `devices` 配置、`/remote/*` 免鉴权接口与 409、Agent 自动心跳与冲突、热更新落盘、CLI `remote-config`、扫码配置页测试/保存/过期流程、按 `expected_code` 精确取消不误杀新会话）；`device_bridge` 全量回归 **129 项通过**，`pineapet/test_pet_ui.py` **45 项通过**（新增远端配置抽屉自动二维码/重生成/关闭取消、已注册在线/清除/名称冲突重试/过期态、事件轮询 `last_seq=0` 首次事件不丢、未注册旧事件不误清二维码会话）；`render_preview.py` 扩到 **24 个状态**（新增 `preview_23_sheet_remote_pair.png` / `preview_24_sheet_remote_connected.png`）。**v3.3.0 已部署到板 A（10.145.25.1）并通过两套真机验证**：`.maixpy/verify_remote_live.py` **14/14 PASS**（板 A 直连电脑临时 Hub 注册、名称/ID 冲突、`/remote/config` 非 loopback 403、手机配置页保存热更新、切换第二个 Hub、清除恢复）；`.maixpy/live_test_pet6.py` **9/9 PASS**（`run 20261223-184804-live_test_pet6`）——启动 3.3.0、更多双入口、自动二维码、重新生成换码、`remote_set` 即时注册并推送「已连接到远端服务器」提示、清除后未配置态、语音「远端配置」自动重拉二维码、点面板外取消后台会话、退出后 `busy` 清空。板 A 测后已恢复原始直连配置（`device_id=a, device_name=果仔-a, remote 未配置`），开发模式已退出、`launcher_daemon` 与 `launcher` 驻留。
>
> **v3.2.0 扫码配对验证（2026-12-23）**：本地 `device_bridge/test_ai_setup.py` **11 项通过**（QR 向量/容量、页面与状态、测试+保存全链路与文件 0600/内存热更新/事件/自动关服务、失败保留会话、输入校验、错码上限、过期/取消/重生成、坏 `agent.json` 回滚旧 Key、清除 Key、跨站/Content-Type/坏 JSON 守卫），`device_bridge` 全量后台回归 **118 项通过**；`pineapet/test_pet_ui.py` **41 项通过**（新增 3 项 AI 抽屉测试：自动生成二维码/倒计时渲染/关闭取消、已连接态/清除 Key/`ai_config_changed` 事件、过期态/晚到结果取消）；`render_preview.py` 扩到 **22 个状态**（新增 `preview_21_sheet_ai_pair.png` / `preview_22_sheet_ai_connected.png`）。**v3.2.0 已部署到板 A（10.145.25.1）并完成真机验证**：新后台 `ai_setup.py`/`qr_py.py` 上线且 Agent 正常运行；`.maixpy/verify_ai_setup_live.py` **16/16 PASS**（生成会话、二维码指向 `10.145.24.1`、电脑实测配对页 200 且带 CSP、state 返回 4 个服务商、错码 403、探测失败错误提示且不落盘、非法 endpoint 400、取消后接口立即失效且临时端口关闭）；`live_test_pet5.py` **10/10 PASS**（`run 20261223-172555-live_test_pet5`，实屏截图见 `docs/images/`）——更多→AI 设置整行入口、未配置自动生成二维码、重新生成换码、`ai_config_changed` 切已连接、清除 Key 回填未配置、`×`/点面板外/语音「打开AI设置」均正确取消后台会话、退出后 `busy` 清空且 launcher 复位。**说明**：未替用户输入真实 Key，因此「输入有效 Key 后真实保存成功」的热更新路径只在本地单测用 mock `_probe_connection` 验证；板 A 当前仍未配置 Key。板 A 现仅 USB 网卡地址（`10.145.24.1`），电脑可直达配对页；手机扫码需板 A 连上 Wi-Fi（有默认路由后自动选 Wi-Fi IP）或手机接入同一 USB 网络。
>
> **v3.1.0 抽屉交互验证（2026-12-23）**：本地 `pineapet/test_pet_ui.py` **38 项全部通过**（新增 `HomeDrawerSheetTests`：9 种抽屉几何/选项/主按钮高亮与随余额/链路切换标签、开关与模态屏蔽、更多及二级抽屉全部分派、档案改名与已读回填、语音 `open_sheet` 与全部抽屉+首页渲染）；`device_bridge` 后台/设备桥 107 项回归通过；`render_preview.py` 扩到 **20 个状态**（新增 `preview_12_sheet_feed.png` … `preview_20_sheet_inbox.png`）。**v3.1.0 已安装到板 A（10.145.25.1）并完成实屏验证**：`live_test_pet4.py` **13/13 PASS**（`run 20261223-164645-live_test_pet4`）——点 4 照顾键只弹抽屉不发请求、点行才喂食/玩耍/特训/睡觉/叫醒、睡醒切主按钮高亮即时刷新、点面板外与 `×` 关闭、更多→串门社交/委派对端二级抽屉、档案改名「栗栗→芽芽」即时回填、抽屉打开时点底部 Tab 不切页、语音打开档案/更多并喂食、切页自动收抽屉、退出后 `busy` 清空且 launcher 复位。
>
> **v3.0.0 合并验证（2026-12-23）**：本地 `pineapet/test_pet_ui.py` **34 项全部通过**（含新增 `MergedBridgeTabTests`：设备页 6 动作 + 刷新状态、对端拍照回传预览、补光灯乐观切换与回滚、语音桥接意图、错误文案、6 Tab 渲染与热区互斥）；`device_bridge` 后台/设备桥 107 项回归通过；`pineapet/tools/render_preview.py` 当时生成 11 个状态预览（新增 `preview_10_bridge_ok.png` / `preview_11_bridge_fail.png`）。
>
> **v2.0 时期验证状态（历史记录）**：本地电脑当时 **137 个自动化测试全部通过**（`device_bridge` 后台/设备桥/宠物/新 Agent 能力 106 项 + 前台 UI/素材缓存/安装器/小屏 5 视图 31 项）。规划与设计图见 `pineapet/docs/UX2-小屏与Agent升级方案.md` 与 `pineapet/tools/previews/design/`；9 个前台状态预览由 `pineapet/tools/render_preview.py` 生成，DeviceBridge 2.1 六个状态预览由 `device_bridge/tools/render_preview.py` 生成（输出在 `docs/small-screen-ui/previews/`）。**v2.0.0 已安装到板 A（10.145.25.1）并完成实屏验证**：`live_test_pet2` 8/8 通过（5 Tab 切换与 46px 热区、对话页回填历史 + 快捷提问真机回复、实时画面 `camera.Camera(480×320)` 约 13 FPS 取景并正常关闭、工具页 18 项内建能力、定时页快捷添加「喝水」并删除、退出后 `busy` 释放且 launcher 复位）；同轮 `DeviceBridge 2.0`（单屏放大版）实屏 6/6 通过（新布局、测试/拍照/刷新热区、补光单键乐观切换与对端离线自动回滚）。**本次新增的 DeviceBridge 2.1 五页签（对话/画面/工具/任务/设备）、任务型定时、PineaPet 工具预设与任务模板尚未上板**，目前仅完成本地 137 项测试与 640×480 预览核对。下列 v1.1 真机结论基于 1.1.0：**板 A（10.145.25.1）已安装 v1.1.0 美化版并完成远程实屏运行态实测与正常启动器驻留**：
> - **v1.1 视觉焕新与性能（对齐 `device_bridge` / `picoclaw` 深海军蓝+青绿琥珀体系）**：首页新图标、毛玻璃感圆角投影卡片、彩色圆角图标章 + 纯矢量图标按钮、胶囊进度条、风险分级 HITL 确认弹窗（隐私弹窗嵌真实照片缩略图）；角色改为电脑端 PIL 3 倍超采样预合成的**场景精灵图**（`app/assets/s_<形态>_<表情>_<呼吸帧>.jpg` 共 4 形态 × 9 表情 × 2 呼吸帧 = 72 张 356×204 RGB JPEG，另含 `bg.jpg`、`badge.png`，由 `pineapet/tools/make_assets.py` 一键生成，整个应用目录不到 1MB），板端 `image.load` 后整块平贴避免逐行绘制横纹锯齿；常态帧采用**离屏静态底板缓存**（`_base_signature` 未变时只全屏 blit 底板再叠角色精灵、粒子与气泡，像素与全量直绘一致），真机稳态帧率由约 11 FPS 提升到 **33.0 FPS**（启动期 29.6 FPS、串门等待期 29.7 FPS），可用内存保持约 149MB。
> - **灵宠前台全链路（16/16 真机实测通过）**：启动连接、语音模型加载与帧率稳定、按住说话真实录音与本地 ASR 回复、抚摸爱心粒子、喂食/玩耍/训练/睡觉叫醒、本地 root 命令执行、HITL 高危 `reboot` 弹窗隔离与取消、审批确认执行（自建测试目录）、本机拍照预览与点 `×` 关闭、离线串门超时友好降级不卡 UI、链路卡片、点「退出」按钮完整释放资源；并在真实 `launcher_daemon` 下拉起常驻（`ppid` 为 `launcher_daemon`、`busy` 归属本进程 PID、SenseVoice 15.7s 就绪、零 Traceback）。
> - **与 `device_bridge` 双向联动**：灵宠退出后设备桥麦克风无 `Busy` 且语音模型重新就绪；设备桥顶栏「宠物」按钮触发 `switch_app("pineapet")` 并释放资源；真实 `launcher_daemon` 守护体系下从灵宠说/发「打开设备桥」完成跨应用接力并交接 `busy`、设备桥退出自动回首页。
> - **真机踩坑固化的健壮性设计**：
>   1. **拍照隔离在独立短生命周期子进程**（带进程组硬超时强杀与非阻塞互斥锁），禁止在常驻 Agent 的 HTTP 线程里直接实例化 `camera.Camera`（异常时会卡死 GIL 拖垮整个后台）；子进程**绝不中途切换 `ai_isp`**（运行中从 `0` 拨到 `1` 会触发 `engine init failed`，保持当前 `0` 在 SenseVoice 常驻时也能正常出图）；针对 457MB 内存板长时间运行后物理页碎片导致 VIN 驱动 `order:4`（64KB 连续内存）分配失败报 `vi init failed` 的内核根因，子进程开摄像头前先执行 `drop_caches` + `compact_memory` 做一次页缓存回收与内存规整（约 0.3s，不减少可用内存），并对瞬态 `vi init failed` 在全新子进程里自动重试一次。
>   2. **事件流携带 `boot_id` 代际标识**：后台 Agent 重启导致事件序号从 0 重排时，前端自动清空旧去重集合与游标并重拉本代事件，杜绝 `switch_app` / `back_to_home` 事件被跳过；`advance()` 对单条事件做异常隔离。
>   3. **预览去重与防重开**：同一张照片的 HTTP 返回与 `photo_ready` 事件只展示一次，用户点 `×` 后迟到的重复事件不会再把预览弹回来。
>   4. **优雅信号退出**：响应 `SIGTERM` / `SIGINT` 走正常主循环退出，保证 `finally` 关闭语音/录音线程、恢复 `ai_isp`、释放 `busy`、关闭屏幕与触摸。
>   5. **离线语音联动**：本地反射支持「打开设备桥」「回到首页 / 回桌面」以及按应用中文名（`name_zh`）/英文名打开其他应用；拍照时摄像头中途不切换 `ai_isp`。
>
> **未联测项说明**：板 B 未部署故双板互访仅验证了离线路径降级（UI 不卡死、11 秒左右友好超时回复）；板 A 未配置 `ai.key` 故未调用云端大模型/识图/TTS 发声（云端上传与语音朗读均需主人主动确认）。

---

## 1. 架构：大脑常驻后台，界面只是“身体”

```
┌────────────────────────── 板 A（MaixCAM2） ──────────────────────────┐
│  前台 App：/maixapp/apps/pineapet（退出即销毁，不占内存/摄像头）        │
│    • 纯 MaixPy 程序绘制角色 + 四阶段进化外观 + 表情/粒子动画            │
│    • 触摸按钮 / 按住说话（本地 SenseVoice）/ 确认弹窗 / 照片预览        │
│         │  仅访问 127.0.0.1（loopback，不对外暴露）                    │
│         ▼  GET /pet/status · GET /pet/events · POST /pet/action       │
│  后台常驻：dbridge Agent（root，随开机部署脚本启动）                   │
│    • PetEngine：16 个本机工具 + LLM Function Calling 循环 + 本地兜底   │
│    • PetState：四维/经验/技能/好友/记忆/幂等表，原子落盘 + fsync        │
│    • 权限策略：主人 full / 高危屏幕确认 / 远程只读 / 密钥硬脱敏        │
│         │                              ▲                             │
│         │ HMAC 签名 /call（pet.*）      │ HMAC 签名 /call（pet.*）    │
└─────────┼──────────────────────────────┼─────────────────────────────┘
          │      同一局域网 / 手机热点    │
          ▼                              ▼
      板 B 的 dbridge Agent ↔ 板 B 的「松果灵宠」前台
```

为什么这样拆：

- 关掉宠物界面、跳去设备桥应用或用官方 O5 小松助手时，**宠物不会“死掉”**：经验、四维衰减/恢复、好友消息、后台委派都在常驻 Agent 里继续。
- 电脑端的本地模拟、`device_bridge` 的 HMAC 鉴权/ACL/调用链追踪、O5 Harness 的 `/harness` 通道全部直接复用，不需要再维护一套网络协议。
- 前后台解耦便于安全审计：网络侧只能打到签名保护且受 `allowed_callers` 白名单约束的 `/call` 三个 `pet.*` 工具；能调用任意 `board_shell` 的大脑只在 `PetEngine` 内部和 **127.0.0.1 回环接口**上开放。

## 2. 玩法与成长规则

### 2.1 进化阶段与外观（纯程序绘制，不依赖图片素材）

| 阶段 | 达到等级 | 外观变化 |
| --- | --- | --- |
| **松果崽** | Lv.1 起 | 奶黄圆脸、大眼睛、头顶两片小嫩芽、呼吸浮动与眨眼 |
| **松果精灵** | Lv.5 起 | 披紫色小披肩，活泼跳跃 |
| **松果守护灵** | Lv.10 起 | 长出星芒角与薄荷光环、深青披肩 |
| **万象松灵** | Lv.20 起 | 戴上金冠、暖红披肩，完全体 |

升级所需经验：`xp_need = 60 + (level - 1) × 30`。升级会解锁对应徽章（`破茧成灵`、`守护觉醒`、`万象加冕` 等，共 10 枚徽章）。

### 2.2 四维、松果币、技能与记忆

- **四维属性**（0–100）：饱食 `satiety`、心情 `mood`、精力 `energy`、亲密 `affection`。
  - 离线/离开界面最长按 **12 小时**结算一次属性变化；**所有属性最低保底为 8，宠物永远不会饿死或病死**。
  - 长时间不照顾会饿、心情变低；睡觉（`sleep`）后精力每小时恢复，睡满约 4 小时精力到顶自动醒来并发「睡醒」事件。
- **照顾动作与经验限幅**：喂食（普通松子/蛋糕加餐）、玩耍、抚摸（直接点宠物身体）、训练、睡觉/叫醒都会涨经验与对应数值；**每小时照顾类经验有上限（约 80 XP 窗口限幅）**，防止无脑连点刷满级。多和它对**话**、让它**干活**、带它**社交**成长更快。
- **6 项技能熟练度**：`shell`（命令）、`file`（文件）、`vision`（视觉）、`voice`（语音）、`social`（社交）、`gpio`（硬件）。用到哪项本领，哪项熟练度就涨，界面会显示当前最擅长的本领和等级。
- **松果币**：初始 20 枚，完成任务、照顾和收礼获得；送礼每次可送 **0–30 枚**（需本机有足够的松果币才会从自己的币里扣；收到对端礼物的每日入账上限 **150 枚**，单个对端每分钟社交投递上限 **15 次**防刷）。
- **好友与收件箱**：认识的朋友自动记入好友表（最多 32 位，按最近互动排序），按好友情谊值累计；收到串门/传话/礼物会有未读角标，点左上角「来信」查看，右上角弹出朋友消息气泡。
- **长期记忆**：主人在聊天中告诉它的偏好、重要事情会写入 `memory`，下次对话自动拼入系统提示词（上限滚动保留最近若干条），并且**只对主人本人加载**；对端宠物永远读不到主人的私人记忆。
- **存档位置**：板端 `/root/devicebridge/pet/state_<board_id>.json`（例如板 a 是 `state_a.json`），原子写入；前台高频轮询不会触发闪存写入（后台每 60 秒兜底保存一次，关键互动即时保存）。

### 2.3 界面按钮与语音指令速查

前台为 640×480 横屏（3.5 滑动分页版）：

- **顶栏（36px）**：宠物徽章、名字、Lv 胶囊、阶段小字；右侧松果币与在线胶囊。原「设备桥 / 退出」大按钮已移除。
- **舞台（612×340）**：整块舞台铺的是夜晚松果森林空地场景（星空弯月 / 松树挂灯 / 串灯草地 / 蘑菇野花 / 松果篮 / 木路牌 / 萤火虫，按成长形态切换光环主题）；点宠物身体=抚摸；左上角有未读时出现 `[来信 N 条]`；右上角 `[更多]` 打开底部抽屉、`[档案]` 打开档案抽屉；出现本机照片预览时右上角 `[×]` 关闭预览；舞台底缘 4px 细线为 EXP 进度。
- **舞台底部悬浮 Dock**：`喂食`、`玩耍`、`训练`、`睡觉/叫醒` 4 个圆形图标键，点击弹出底部操作抽屉，选具体选项才执行；右侧为 `按住说话` 语音长条。
- **状态条**：只显示 4 项——饱食、心情、精力、亲密。
- **底部滑动指示条**：`‹`、6 个圆点（当前页为长点）、当前页名、`›`；在屏幕空白处左右滑动或用箭头翻页：陪伴 / 对话 / 画面 / 工具 / 定时 / 设备。
- **「更多」抽屉**：4 列瓦片，含 `AI 通话`（实时语音对话，全屏通话模态：呼吸圈 + 字幕 + 静音/挂断，边聊边能动手，整轮写入对话历史）、`AI 设置`、`远端配置`、`AI 场景`（云端场景导演：即兴/预设/AI 设置引导/收起）、`拍照`（本地拍并预览，不上传）、`识图`（走隐私确认才上传）、`串门社交`、`好友来信`、`委派对端`、`朗读`、`退出应用`（回到桌面，后台宠物继续活着）；二级抽屉可原地切换，点面板外、`×` 或切页关闭。抽屉打开时点面板空白不误触底层页面与滑动手势。
- **「按住说话」**：按住开始录音（会先停掉正在播放的喇叭防回声）、松开识别（本地离线 SenseVoice，最长 15 秒）。未命中固定指令的话交给宠物大脑理解并执行工具。

常用自然语言（按住说话识别后自动解析）：

| 说法示例 | 效果 |
| --- | --- |
| 「喂食」「喂蛋糕」「摸摸头」「陪我玩」「训练」「睡觉」「起床」 | 对应照顾动作/抽屉 |
| 「打开档案」「更多操作」「打开AI设置」「配置API Key」「扫码配对」 | 拉起对应底部抽屉（AI 设置未配置时自动生成二维码） |
| 「远端配置」「配置远端服务器」「连接远端」 | 拉起「远端配置」抽屉；未配置时自动生成二维码，已配置时显示注册/在线状态 |
| 「打电话」「语音通话」「实时通话」 | 拉起「AI 通话」全屏模态（需已配云端 AI） |
| 「拍照」「拍张照片」 | 本地拍照并显示预览（**不上传**） |
| 「云端识图看看桌上有什么」「拍给云端识别」 | 生成隐私确认单，弹窗展示即将上传的照片 |
| 「去串门」「送 15 枚松果」「给对端传话：你好呀」「夸夸朋友」 | 跨板社交互动 |
| 「让对端查一下 CPU 温度」「问问对端现在内存剩多少」 | 委派任务给对端宠物执行（对端按远程只读策略执行） |
| 「执行 ls /root」「看一下内存和温度」「设备桥状态」「闪一下灯」 | 调本机 `board_*` 工具执行并回话 |
| 「设备桥」「打开设备桥」 | 切到「设备」页（合并后不再跳独立应用） |
| 「测试连通」「对端拍照」「打开对端补光灯」「AI 互聊」「问对端AI：…」 | 在「设备」页执行对应跨板动作 |
| 「退出」「退出宠物」（语音需 7 秒内说两次确认） | 回系统首页；点屏幕「退出」按钮立即退出 |
| 「朗读」「念出来」 | 用 TTS 朗读上一句回复 |

### 2.4 无 Key 也能玩：本地精灵模式

没有配置 AI Key、断网或云端请求失败时，宠物**不会变哑巴或罢工**，会自动走 `_reflex_owner` 本地反射：

- 本机主人说「执行 xxx / 运行 xxx」「查看文件 /xxx」「看进程」「内存/温度/系统状态」「有哪些应用」「闪灯/开灯/关灯」「重启板子」「让对端……」「串门/送礼/传话」等都能理解并调用对应的工具执行（同样受第 3 节 HITL 与策略约束）。
- 养宠四维、喂食玩耍训练睡觉、拍照预览、跨板串门送礼收礼、记忆保存全部照常可用。
- 配好个人 Key 后，聊天、开放任务推理、多步工具组合（Function Calling，原生 `tool_calls` 与 `<tool_call>` 文本回退双兼容）、自主委派等完整 Agent 大脑能力自动生效，无需重新部署 Agent。

## 3. 「拥有完全权限」的边界：能做什么、谁能批准

设计原则是：**本机主人（站在屏幕前的人）对宠物拥有完全授权；网络对端和模型自身永远不能越过主人确认、密钥保护和设备解绑红线。**

### 3.1 主人的 18 个本机工具

| 工具名 | 能力 | 默认策略（`permission_mode="full"`, `confirm_destructive=True`） |
| --- | --- | --- |
| `board_shell` | 以 `root` 执行任意 shell 命令 | 普通命令直接执行；危险命令先弹屏幕确认 |
| `board_fs` | `read/write/append/list/mkdir/stat/delete` | 读受密钥脱敏保护；写限单次 ≤64KB；删除非临时路径需屏幕确认 |
| `board_process` | `list` 进程、`kill` 指定 PID | 查看直接执行；结束进程需屏幕确认（保护 PID 1、自身及 SSH 父进程） |
| `board_sys` | 内存、CPU、负载、温度、磁盘、uptime | 直接执行 |
| `board_led` | 板载用户 LED 亮灭/闪烁（模拟模式记录状态） | 直接执行 |
| `board_gpio` | GPIO 读写、PWM | 普通引脚直接执行；**UART0 保留引脚 A21/A22 需屏幕确认**；未在设备树/引脚许可列表的引脚拒绝 |
| `board_camera` | 拍照保存到本机 `/root/devicebridge/pet/` 并回传预览 | 直接执行（仅本机保存，不自动上传） |
| `board_vision` | 调 MAP 视觉模型描述照片 | **强制屏幕确认**，确认弹窗只展示本次绑定的原图 `photo_path` |
| `board_tts` | VoxCPM2 合成语音并播放 | 仅主人明确要求朗读时调用；日常聊天默认只回文字不自动发声 |
| `board_apps` | 列出 `/maixapp/apps` 应用、请求切换/回首页 | 切换应用通过事件让前台在 `finally` 释放硬件后执行 |
| `pet_care` | 宠物自我照顾/状态反馈 | 直接执行 |
| `pet_memory` | 读写主人的长期记忆 | 仅主人可用（对端禁用且不注入提示词） |
| `bridge_peers` | 查看 `device_bridge` 在线对端与模式 | 直接执行 |
| `bridge_call` | 调 `device_bridge` 已有跨板工具（如对端拍照/LED/AI 对话） | 走 HMAC 签名调用与既有超时/深度保护 |
| `pet_social` | 向指定对端发起 visit/play/gift/message/praise | 走 HMAC 签名 `/call`，扣减自身松果币 |
| `pet_delegate_peer` | 把自然语言任务委派给对端宠物 | 对端按「远程身份」策略执行，结果回传；并发上限 1，链深度受 `max_depth` 保护 |
| `pet_schedule` | 创建/取消/查看定时提醒（`once` / `daily` / `interval`） | 仅本机主人可建，最多 20 条；到点通过气泡与事件提醒 |
| `pet_tool` | 查看/添加/删除/运行自定义工具（最多 16 个，`name = 命令`） | 运行危险命令先弹屏幕确认；对端远程调用被排除 |

**模型永远拿不到 `approve` 工具**：批准/拒绝只能来自屏幕上的两个实体触摸按钮（`POST /pet/action` 的 `approve`/`reject` 且来源 loopback），并绑定唯一的 `confirm_id`（180 秒过期，一次性消费，过期或重复使用均拒绝）。即使模型自己生成「调用 approve」也会被当作未知/不可用工具拒绝。

### 3.2 默认触发屏幕确认（HITL）的高危操作

- `reboot` / `poweroff` / `shutdown` / `halt`（重启或关机）
- 递归删除系统或关键目录（`/boot`、`/etc`、`/usr`、`/root` 等）、`mkfs` / 块设备直写（`dd of=/dev/mmcblk*`）
- `apt` / `opkg` 安装卸载升级系统包、`pip install/uninstall` 改环境
- 停止/禁用系统服务（`systemctl stop/restart/disable sshd` 等）、`killall sshd/init/launcher` 等危险杀进程
- 重定向或 `tee` 写入 `/boot`、`/etc`、`/maixapp/modelbest` 路径
- 非 `/tmp`（及非运行时临时目录）下的文件/目录删除；结束非自身保护进程的 `kill`
- GPIO `A21` / `A22`（与串口/UART 复用冲突引脚）写入或 PWM

**永久硬拒绝（连主人确认按钮也不会提供，只能你自己在电脑终端手动做）**：
- 固件烧录（`ubiformat`、`nandwrite`、`flashcp`）与删除/擦除设备绑定凭证（`/root/.o5-harness` 下的 credential/key/bind/device 文件）——遵守项目“绝不自动解绑或刷机”铁律。

### 3.3 密钥、凭证与隐私保护

- **不读原文**：扩展名 `.key/.pem/.p12/.pfx`、SSH 私钥、`/etc/shadow`、`o5_config.json`、`.env`、含 `credentials` 的文件读取时直接返回脱敏说明，内容不进模型上下文。
- **自动遮蔽 token**：读取任何 `agent.json`、`device_bridge*.json`（兼容 Windows `\` 和 Linux `/` 路径）以及 `.o5-harness/*.json` 时自动递归替换 `token/secret/key/password` 字段，并对结果跑密钥正则脱敏（非 JSON 文本也会过正则，防止拼接漏脱敏）。
- **禁止模型改写密钥**：模型工具不允许通过 `board_fs write/append` 写入 `agent.json` 或密钥类文件；API Key 只能由本人通过板端「更多 → AI 设置」扫码配对页（或电脑终端 `set-ai-key`）输入，模型、语音与任何工具都读不到 Key 原文。
- **扫码配对页的安全边界**（`dbridge/ai_setup.py`）：配对会话由板端主动开启，一次性 6 位码 5 分钟有效、错码 8 次立即作废；临时 HTTP 服务仅绑定当前网络端口，页面/接口只接受同源 JSON `POST`（校验 `Content-Type` 与 `Origin`）、带 `CSP default-src 'none'` 与 `no-store`，不加载任何外部脚本/字体/图片；探测每会话最多 30 次。Key 只在内存与 `ai.key`（原子写，权限 0600，拒绝符号链接）中存在，不回显、不写日志、不下发到页面/状态接口/模型上下文；保存前必须先通过真实连接测试，写入 `agent.json` 时保留原 `token` 等字段并只更新 `ai.endpoint/model/enabled`，任一步失败回滚旧 Key；保存成功 0.6 秒后自动关闭临时 HTTP 服务，关闭抽屉/切页/点面板外立即取消会话并关端口。
- **云端识图「所见即所传」**：确认卡片里存了独立的 `photo_path`（没有 120 秒内的新照片时，先在**本机**拍一张用于预览，但此时**绝不联网上传**）。前端弹窗只加载并显示这个 `photo_path` 对应的图，绝不拿上一次的旧预览图冒充；后端 `approve` 也只上传 `internal["photo_path"]` 这一张（若当时还没拍才现场补拍），并同样受密钥脱敏和 loopback 限制。
- **声音显式化**：除主人明确要求朗读或点击「朗读」按钮外，日常对话只显示文字，不会突然在桌上开口说话。

### 3.4 对端宠物 / 远程委派是什么权限？

对端通过 `pet.delegate` 发来的任务，本机以 `origin="peer:<对端板ID>"` 运行大脑（`origin` 从入口一路透传到工具执行与本地兜底，**绝不借用主人的 `origin="owner"`**）：

- `remote_shell` 默认 `"readonly"`：
  - 只允许白名单只读命令（`ls/pwd/cat/head/tail/stat/df/free/ps/uptime/uname/hostname/date/whoami/id/ip/echo/grep/wc` 等）；
  - **禁止一切 shell 元字符**（`; & | < > ` \ *` 换行、`$` 变量与 `$(...)` 命令替换），因此无法拼接写文件、管道提权或路径通配绕过；
  - 读路径额外检查密钥保护规则，禁读 `/root/.ssh`、`/root/.o5-harness`，禁 `/dev/*` 与 `..` 穿越。
- 远程调用方**不可用**的工具：`pet_memory`（私人记忆）、`board_vision`（不能上传别人家的照片）、`board_tts`（不能在别人的桌面乱发声）、`pet_delegate_peer`（禁止跨板无限接力委派）。
- 远程写文件（`board_fs` write/append/mkdir/delete）与 `board_process kill` 一律拒绝；`board_sys`、`board_led`、普通 GPIO 读取、白名单只读 shell 可用。
- 可在 `agent.json` 的 `pet` 段按自己信任程度调整（改后重跑 `deploy` 生效）：
  - `remote_shell`: `"readonly"`（默认）/ `"full"`（允许常规 root 命令，但仍拒绝刷机解绑与高危不可逆命令）/ `"deny"`（完全禁止对端远程执行 shell）；
  - `permission_mode`: `"full"`（默认）/ `"safe"`（本机主人的系统写入、递归删除系统目录、包管理等也直接拒绝）；
  - `enabled`: 设为 `false` 可整体关闭宠物引擎（`/pet/*` 与 `pet.*` 不再提供）。

### 3.5 跨板社交的防伪与幂等

- 外部只能经 `/call`（HMAC-SHA256 签名 + 时间戳防重放 + `allowed_callers` ACL）调用 `pet.card`、`pet.social`、`pet.delegate`，没有签名直接 `POST /call` 返回 401/403。
- `pet.social` 只接受鉴权身份 `ctx.caller`（`local`/`hub` 空身份直接 403 拒绝）；`sender_board` 强制取 `ctx.caller`，**请求体里的任何 `from` 等伪造字段都会被 JSON Schema `additionalProperties: false` 拦截**。
- 每条社交消息带 `event_id`：网络重试或重复投递命中 `seen_events` 幂等表直接返回 `duplicate: true`，**不会重复加松果币或重复刷好感**。
- `pet.card` 只返回公开名片（昵称、等级、阶段、心情、擅长技能、好友数），**不含 `memory`、聊天历史、`seen_events`、`token` 等任何私人字段**。

## 4. 与 `device_bridge` 应用和 O5 Harness 的联动

### 4.1 与 `device_bridge` 的关系（3.0 起已合并为单应用）

- **单一前台应用**：`device_bridge` 前台应用已退役，原「设备」页并入松果灵宠第 6 页（3.5 起无底栏，滑动或点箭头切到「设备」页）；语音说「设备桥 / 打开设备桥」或后台发 `switch_app=device_bridge` 事件都只切到该页，不退出应用、不重启进程，宠物状态与语音连接保持连续。
- **后台仍是 `dbridge` Agent**：常驻进程提供 `/pet/*`、`/call` 跨板工具和 3.2 的 `AiSetupManager` 临时配对页；`device_bridge/app/` 目录仅作历史参考保留，不再安装到板端。
- **退出只有一条安全路径**：点「更多」抽屉里的 `退出应用` 或语音确认退出时，主循环 `finally` 依次 `voice.stop()` → 恢复 `ai_isp` 原值 → `recorder.finish()` → `touch.close()` → `screen.close()` → 释放 `/maixapp/modelbest/run/busy` → 回系统首页，后台 Agent 与宠物成长继续运行。

### 4.2 网络侧 `pet.*` 工具（供对端 Agent 或电脑 Harness 调用）

部署后每块板的 `dbridge` 自动注册 3 个签名工具：

| 工具 | 参数 | 说明 |
| --- | --- | --- |
| `pet.card` | 无 | 返回本机宠物公开名片 |
| `pet.social` | `kind`（`visit/play/gift/message/praise`，必填）、`text`（≤200 字）、`nuts`（0–30）、`event_id`（≤64 字）、`sender_card{name,level,stage_name}` | 跨板社交投递（真实身份由签名 `caller` 决定） |
| `pet.delegate` | `task`（1–400 字，必填） | 让对端宠物以自己的 Agent 能力执行一个任务并回传结果（并发 1，远端只读保护） |

它们在 O5 Harness 里自动映射为 `<对端id>_pet_card`、`<对端id>_pet_social`、`<对端id>_pet_delegate`（例如 `b_pet_social`），可用原有 `python -B device_bridge/dbridge/cli.py harness-config --config ... --device a` 查看完整自定义工具列表。

### 4.3 让本机官方 O5 小松助手也能照顾宠物（localhost 安全工具）

执行：

```bash
python -B device_bridge/dbridge/cli.py pet-harness-config --config .maixpy/device_bridge.direct.dev.json --device a
```

会打印一段 JSON（`tools.custom.http` 数组），包含三个只走 `http://127.0.0.1:17800/harness/local/...` 的工具：

- `pet_status`：读本机宠物状态与未读好友互动摘要（返回纯文本，方便小松直接念出来）；
- `pet_care`：`action` ∈ `feed/pat/play/train/sleep/wake`；
- `pet_social`：向对端发 `visit/play/gift/message/praise`（可选 `peer` 指定目标板）。

把这 3 项合并进板端 `/root/o5_config.json` 的 `tools.custom.http`（先退出正在运行的 O5 Harness，合并后重新打开），官方 O5 小松助手就能在你跟它聊天时说“帮我喂一下果仔”“让果仔去串串门”时直接照顾宠物。**这组 localhost 工具刻意不提供 shell/文件/删除类接口**，官方助手只能做养宠和友好社交。

### 4.4 前台界面自拉起后台与自我保护

- 打开前台 `pineapet` 时如果本机 `127.0.0.1:17800` 的 Agent 没在运行，前台会自动 `nohup` 拉起 `python3 -m dbridge.cli agent --config /root/devicebridge/agent.json` 并最多等待 10 秒 `/health`。
- 前台只有一个后台动作 worker 同时执行（避免连点导致并发混乱），单个操作超过 62 秒自动解锁界面并提示；拉取状态和事件在独立线程中约每 2 秒轮询一次，不阻塞 30fps 界面。
- 后端相同 `message_id` 的回复通过 HTTP 返回和事件流重复到达时，前台自动去重只显示一次。

## 5. 部署到开发板（尚未执行，按此步骤操作）

### 5.0 前置检查（真机双板必看）

1. **两块板连到同一个 Wi-Fi / 手机热点**，且互相能 `ping` 通。
2. 本地仓库当前 `.maixpy/` 下的配置文件情况：
   - `.maixpy/device_bridge.direct.dev.json`：直连开发配置，`agent_port=17800`，设备 A 地址为 `10.145.25.1`（USB RNDIS 常见地址）。**注意**：该文件里 `devices.b.lan_host` 是 `10.145.25.100`、`devices.b.ssh.host` 是 `127.0.0.1`（之前在本机模拟板 B 时留下的值）。**接真机板 B 之前，必须先把 `devices.b` 的 `ssh.host` 和 `lan_host` 改成板 B 真实的局域网 IP**，并把 `devices.a` 的地址也确认成板 A 真实可达地址（两块板同一网段）。
   - 或者重新生成一份干净的直连配置（会交互提示 IP 并自动生成新 token）：

     ```bash
     python -B device_bridge/dbridge/cli.py direct-init --config .maixpy/pet_direct.json
     ```

     下文统一用 `CFG=.maixpy/device_bridge.direct.dev.json` 举例（PowerShell 用 `$env:CFG=...` 或直接替换路径）；若你新建了 `pet_direct.json` 就换成它。
3. **先把两块板上的前台应用退回首页**（安装脚本会检查 `/maixapp/modelbest/run/busy`，有前台应用占用时会拒绝安装以保护系统）。

### 5.1 一键步骤（推荐：direct-setup 更新后台和设备桥，再装灵宠）

`deploy` 会把整个 `dbridge` 包（含新增 `pet_*.py`）和按配置生成的 `agent.json` 下发到 `/root/devicebridge/`，重启常驻 Agent 并等待 `/health` 通过。`install-app` 会更新 `device_bridge` 板端应用（带「宠物」按钮），`install_app.py` 负责安装 `pineapet` 应用本身：

```powershell
# 在开发包根目录 D:\workspace\MinCPM\PineaCAM-开发包\开发包 下执行
# 1) 下发后台 Agent（含宠物大脑）到两块板并重启
python -B device_bridge/dbridge/cli.py deploy --config .maixpy/device_bridge.direct.dev.json --device all

# 2) 更新 device_bridge 板端应用（加入顶栏「宠物」按钮与语音跳转）
python -B device_bridge/dbridge/cli.py install-app --config .maixpy/device_bridge.direct.dev.json --device all

# 3) 安装「松果灵宠」应用到首页 /maixapp/apps/pineapet（原子替换、失败自动回滚）
python -B pineapet/tools/install_app.py --config .maixpy/device_bridge.direct.dev.json --device all

# 4)（可选，想要完整 AI 大脑与云端识图/朗读时）给两块板写入个人 API Key（不回显，权限 0600，无需重新 deploy）
python -B device_bridge/dbridge/cli.py set-ai-key --config .maixpy/device_bridge.direct.dev.json --device all
```

只想先装在板 A 单块体验：把上面 `--device all` 换成 `--device a` 即可。注意：只装一块板时，跨板「串门/送礼/委派」会因对端不在线而提示链路离线，其余本地养宠、拍照、shell 工具都能正常使用。

`install_app.py` 的安全保障（已在电脑上用隔离目录+模拟 `gen_app_info.py` 跑过成功、冲突、busy 拒绝、越界目录拒绝、刷新失败自动回滚测试）：

- 先写入 `.pineapet_tmp_<pid>`，逐字节校验与源包一致后原子 `rename`；
- 旧版本移入 `/root/devicebridge/app-backups/`，卸载也是移动到备份目录而不是 `rm`；
- 若同名目录不是 `id: pineapet`（首行校验）、是软链接、或含 `.modelbest_shell` 官方保护标记，一律拒绝覆盖；
- `gen_app_info.py` 刷新首页失败时自动把旧版本放回原位并重新刷新。

常用维护命令：

```bash
# 查看某板是否已安装及版本头
python -B pineapet/tools/install_app.py --config .maixpy/device_bridge.direct.dev.json --device a --action status

# 卸载「松果灵宠」（移到备份目录并刷新首页；不影响后台 Agent，除非再执行 stop）
python -B pineapet/tools/install_app.py --config .maixpy/device_bridge.direct.dev.json --device a --action uninstall

# 本地打包预检（不连接开发板）
python -B pineapet/tools/install_app.py --device a --dry-run

# 查看板端 Agent 日志
python -B device_bridge/dbridge/cli.py logs --config .maixpy/device_bridge.direct.dev.json --device a
```

## 6. 本地测试与预览（电脑端可直接跑，不碰板子）

在开发包根目录执行：

```bash
# 原有测试回归：设备桥纯逻辑含 2.0 小屏布局(31) + 直连(8) + 本地链路(13) + AI互通(6)，共 58 项
python -B device_bridge/test_app_logic.py
python -B device_bridge/test_direct.py
python -B device_bridge/test_local.py
python -B device_bridge/test_ai.py

# 宠物测试：后台内核/权限/HITL/LLM循环/双Agent真实HTTP互调/定时/工具/画面问答(40) + 前台UI/联动/素材缓存/安装器仿真/小屏6视图/底部抽屉(38)
python -B device_bridge/test_pet.py
python -B pineapet/test_pet_ui.py

# 重新生成角色场景精灵图(72张)、舞台底图 bg.jpg、徽章 badge.png 与新版首页图标 icon.png
python -B pineapet/tools/make_assets.py
# 角色总览拼图：pineapet/tools/previews/new_pet_sprites_sheet.jpg

# 3.1 界面预览：PineaPet 20 个状态（首页含 4 照顾键与更多卡片 + 9 种底部抽屉 + 照片预览 + 对话/画面/工具/定时/设备页）
python -B pineapet/tools/render_preview.py

# 2.0 规划文档与设计线框
#   pineapet/docs/UX2-小屏与Agent升级方案.md
#   pineapet/tools/previews/design/design_screens.jpg、design_flow.jpg
```

预览产物在 `pineapet/tools/previews/`：

- `pet_ui_contact_sheet.png`：3.1 二十格拼图（首页 / 进化社交 / 隐私确认 / 照片预览 / 对话 / 实时画面 / 工具 / 定时 / 设备页成功失败 + 喂食/玩耍/训练/睡觉/更多/串门社交/委派对端/档案/好友来信 9 种抽屉），单图 `preview_1_normal.png` … `preview_20_sheet_inbox.png`；
- `evolution_forms.png`：Lv.1 / Lv.5 / Lv.10 / Lv.20 四进化形态并排图；
- `design/`：规划阶段产出的 5 屏线框图、触控规格对比图与任务流程图（2.0/3.0 变更可对照本文件与 git 历史）。

## 7. 真机验收建议清单（部署后逐项确认）

1. 首页出现「松果灵宠」图标且首行 `app.yaml` id 为 `pineapet`；点图标能进入界面，顶栏显示名字、`Lv.1 松果崽`。
2. 点「喂食」「玩耍」「摸一摸身体」：四维数值变化、粒子动画、对话卡回复更新，`/root/devicebridge/pet/state_a.json` 同步更新。
3. 说或发「执行 cat /etc/hostname」（或用本地反射短语）：能返回板子主机名，说明 `root` shell 已通。
4. 发「重启板子」或「执行 reboot」：**只弹确认窗不直接重启**；点「取消」不执行；再触发一次点「确认执行」观察命令被执行（确认弹窗 180 秒超时自动失效）。
5. 本地「拍照」：弹出本机预览并显示「未上传」，不发起任何外网请求；「云端识图」：弹窗左侧缩略图与即将上传的那张照片一致，未点确认前不上传。
6. 点「设备桥」：释放屏幕/触摸/麦克风后跳回 `device_bridge`；在设备桥点顶栏「宠物」或说「宠物」：释放资源后跳回「松果灵宠」，宠物等级和数值保持连续。
7. 两块板都在线时（顶栏绿灯「链路通」）：A 点「串门」「送礼」→ B 的界面弹出「好友来串门/收到好友礼物」，B 的松果币增加且好友列表出现 A；重复网络重试不重复加币。
8. A 对宠物说「让对端查一下温度」→ B 返回温度文本；若让 A 委派「让对端执行 touch /tmp/test_pwn」，B 应按只读策略拒绝且 `/tmp/test_pwn` 不存在。
9. 语音「退出」一次只提示确认，7 秒内第二次说或点屏幕「退出」按钮立即回首页；回首页后看 `/root/devicebridge/pet/state_a.json` 的 `last_ts` 与后台心跳仍在更新。

## 8. 目录结构

```
pineapet/
  README.md               # 本文档
  app/
    app.yaml              # id: pineapet, 中文名「松果灵宠」, icon.png
    icon.png              # 64×64 首页图标（v1.1 新图标）
    assets/               # 72 张预合成角色场景精灵图(356×204 RGB JPEG) + bg.jpg + badge.png
    main.py               # 前台 MaixPy 应用（顶层仅用标准库，延迟绑定 maix.*；离屏静态底板缓存）
  tools/
    make_assets.py        # 生成 4 形态×9 表情×2 呼吸帧角色插画、bg.jpg、badge.png、icon.png
    preview_mock.py       # PIL 模拟 MaixPy image 模块（用于测试与预览）
    render_preview.py     # 生成 24 种 UI 状态图与拼图（含 AI 设置/远端配置待扫码与已注册）
    make_design_mockups.py # 生成 2.0 线框图、规格对比图与流程图
    install_app.py        # 安装/卸载/查询脚本（原子安装 app.yaml/main.py/icon.png 与 assets/，支持 --device a/b/all）
  test_pet_ui.py          # 前台/联动/素材缓存/安装器/小屏6视图/9种底部抽屉/AI设置/远端配置抽屉测试（45 项）

device_bridge/
  dbridge/
    ai_setup.py           # 3.2 AI 扫码配对会话/临时 HTTP 服务/移动端配对页/测试连接/原子保存/热更新/清除 Key
    remote_setup.py       # 3.3 远端配置扫码会话/临时 HTTP 服务/移动端配置页/预检与保存/热更新
    remote.py             # 3.3 设备侧远端注册、30 秒心跳、状态快照与冲突错误
    hub.py                # 3.3 服务器端唯一 ID/名称注册表与 /remote/* 接口（可独立部署）
    qr_py.py              # 3.2 纯标准库 QR Model 2 生成器（ECC M，版本 1–10）
    pet_state.py          # 成长、四维、技能、社交、好友、记忆、幂等持久化
    pet_policy.py         # shell/GPIO/删除/密钥路径判定与脱敏
    pet_board.py          # root 板级执行器（shell/fs/process/sys/led/gpio/camera/vision/tts/apps）
    pet_llm.py            # 16 工具 schema、系统提示词、OpenAI 兼容请求与 <tool_call> 解析
    pet_agent.py          # PetEngine：FC 循环、本地反射兜底、HITL、tick、事件流、localhost handler
    pet_bridge.py         # pet.card / pet.social / pet.delegate 外部签名工具与 localhost 路由
    agent.py, tools.py, cli.py   # 路由挂载、context 透传、pet 配置生成、pet-harness-config
  app/main.py             # device_bridge 应用：顶栏「宠物」按钮与 open_pet 语音指令
  test_pet.py             # 后台与双 Agent 集成测试
  test_ai_setup.py        # 3.2 AI 扫码配对（11 项）
  test_remote.py          # 3.3 远端注册表/设备注册/配置页/CLI（11 项）
```
