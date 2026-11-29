# bilibili-video-parser（B站视频解析）

MaiBot 插件 `org.mai-mai.bilibili-video-parser` v1.3.2。自动识别聊天中的 B 站视频
（BV/av 号、bilibili.com 链接、b23.tv 短链、QQ 小程序分享卡片），解析内容并注入消息
上下文供 bot 理解讨论；另提供 `/bili` 命令、`/bili zoom` 按时间段回看画面细节
（需自装 ffmpeg）与 `parse_bilibili_video` 工具。

参考：[YukiSakiko/content_understanding_plugin](https://github.com/YukiSakiko/content_understanding_plugin)
（hook 注入形态）、[Mettafy/bilibili_video_parser](https://github.com/Mettafy/bilibili_video_parser)
（降级链思想）。

> **版本细节见 [CHANGELOG.md](CHANGELOG.md)** —— 本文件只写「怎么用、怎么装、怎么排障」。

## 功能

- **自动检测（上下文注入，不刷屏）**：群聊/私聊出现 B 站视频链接时，自动解析并把
  结果追加到该消息的 `processed_plain_text`，bot 查看上下文即可理解视频内容并参与讨论，
  不会额外发送卡片消息。
- **`/bili <目标>` 命令**：显式解析，直接返回完整结果文本。
- **`/bili zoom <时间段>` 命令**：对上一个看过的视频按时间段取原始流高清帧细看，
  支持 `1:12` / `12:30-12:35` / `90` 三种写法。需自装 ffmpeg。
- **`parse_bilibili_video` 工具**：供 Planner/Replyer 按需调用，支持 `from`/`to`/`detail` 细看。
- 单条消息最多解析 2 个视频；同一视频 30 分钟内缓存复用。

### 细节回看（`/bili zoom`）

自动检测路径拿到的是 B 站官方雪碧图（分辨率固定、有黑槽），看不清细节。
`/bili zoom` 走的是**原始视频流**，按时间段取高清帧：

```
/bili zoom 12:30-12:35     # 指定区间
/bili zoom 1:12             # 单点
/bili zoom 90               # 第 90 秒
```

行为要点：

- 记住「上次看的是哪个视频」（会话级，上下文落盘，保留 `zoom.context_ttl_days` 天）；
  换视频后需先 `/bili` 一次。
- 清晰度受账号权限限制：匿名最高只有 480P，登录后可达 720P/1080P（`zoom.preferred_qn`）。
- 取帧耗时随 CDN 节点浮动（实测 1.29s ~ 13.89s），插件内部**并发**取候选帧以压缩总耗时。
- 需自装 ffmpeg；探测不到只影响本功能，不影响 L1/L2 解析。

## 三级降级链

| 级别 | 内容 | 条件 |
|---|---|---|
| L1 | B 站官方 AI 总结 + 章节 | 视频已有官方总结（配 SESSDATA 命中率更高） |
| L2 | 关键帧 VLM 识别 + 宿主总结（官方雪碧图切帧，无需 ffmpeg）／ CC 字幕节选 ／ 简介文本 | 按可用性依次尝试；关键帧需视频 ≥60s 且已配置视觉任务（hook 路径下异步识别，完成后注入后续请求上下文） |
| L3 | 纯基础信息（标题/UP主/时长/播放/弹幕/点赞/投币/分P） | 始终可用 |

每次解析的命中级别会写入插件日志，注入文本头部带来源标记（`[AI总结]`/`[关键帧总结]`/`[字幕节选]`/`[简介]`）。

## 安装

```bash
# 依赖已在 _manifest.json 声明（httpx、pillow），Host 会自动安装；
# 手动安装：
pip install httpx pillow
```

把 `bilibili-video-parser/` 整目录放入 MaiBot `plugins/`，**完整重启 MaiBot**
（manifest 变更热重载不生效）。

## 配置

无需手动创建 `config.toml`，Runner 首次启动自动生成，WebUI 可视化编辑。

| 配置项 | 默认 | 说明 |
|---|---|---|
| `plugin.enabled` | true | 插件总开关 |
| `plugin.summary_task` | "" | 关键帧总结宿主任务名（留空走默认 utils） |
| `plugin.vision_task` | "" | 关键帧识别宿主视觉任务名（留空走默认） |
| `plugin.vision_model_name` | "" | 视觉模型名（覆盖任务，须在 model_config.toml） |
| `parse.enable_in_group` / `enable_in_private` | true | 群聊/私聊自动检测开关 |
| `parse.cache_ttl_seconds` | 1800 | 解析缓存时长 |
| `parse.request_timeout_sec` | 15 | B 站 API 单请求超时 |
| `parse.enable_ai_summary` | true | L1 开关 |
| `parse.enable_frame_vision` | true | L2 关键帧开关 |
| `parse.enable_subtitle` | true | L2 字幕开关 |
| `parse.max_frames` | 4 | 关键帧张数（1~9） |
| `parse.min_video_duration_sec` | 60 | 低于该时长跳过关键帧 |
| `credential.sessdata` | "" | B 站 SESSDATA（可选） |
| `trigger.hook_total_timeout_sec` | 8 | 自动检测链总预算（v1.0.1 由 25 下调，避免阻塞消息主流程） |
| `trigger.command_total_timeout_sec` | 150 | /bili 命令链总预算 |
| `trigger.enable_frame_vision_in_hook` | true | hook 路径是否后台识别关键帧并把总结**注入后续上下文**（不发消息；命令/Tool 路径不受限） |
| `zoom.enabled` | true | 细节回看总开关（`/bili zoom` 与 Tool 的 detail 分支） |
| `zoom.ffmpeg_path` | "" | ffmpeg 路径，留空从 PATH 探测；探测不到只影响回看，不影响 L1/L2 |
| `zoom.preferred_qn` | 80 | 期望清晰度（80=1080P / 64=720P / 32=480P，受账号限制） |
| `zoom.window_max_sec` | 60 | 单次回看最长覆盖秒数（5~300） |
| `zoom.max_cells` | 3 | 单次回看最多取几帧（1~6） |
| `zoom.sharpness_pick` | true | 段内 3 候选比锐度（更清晰，耗时约 3 倍） |
| `zoom.progress_hint` | true | 取帧前先回一句"我看看…"，避免长时间无响应 |
| `zoom.context_ttl_days` | 7 | 会话上下文（记住"上次看的是哪个视频"）保留天数 |

## 权限/能力

- capabilities：`send.text`（命令回复）、`llm.generate`（L2 关键帧识别与总结）、`api.call`（小程序卡片 NapCat get_msg 回查，v1.0.5 起声明）
- **v1.1.0 未新增任何 capability**：细节回看走的是外部 `ffmpeg` 子进程，不是宿主能力。
  代价是宿主对这条链路**完全不可见**（`check_plugin` 的能力表里没有"启动子进程"一项），
  所以护栏全部写在 `frame_zoom.py` 里：可执行路径只来自配置/PATH、`-ss` 强制数值化、
  单进程 15s 超时、单帧 8MB 上限、并发 3。
- 不调用适配器 HTTP API，不需要 NapCat 开 HTTP 服务器；get_msg 走插件 API 隧道
  （Host 转发到 Napcat-Adapter 插件暴露的 `adapter.napcat.message.get_msg`）
- Napcat-Adapter 需为官方 Mai-with-u 版 v1.2.0+（该版本起暴露插件 API）

## 本地门禁（4 道）

用 devkit venv 跑前三道；第四道必须用**真机 Host 自带的 Python**。

| # | 命令 | 验的是什么 |
|---|---|---|
| ① | `python -m pytest tests/ -q` | 行为与回归（**280 条**，含安全/卫生审计用例） |
| ② | `python tests/smoke_test.py` | fakehost 端到端：组件注册 + 命令/工具/hook 实际调用 |
| ③ | `python ~/.workbuddy/skills/maibot-plugin-prep/scripts/check_plugin.py`（**cwd = 插件目录，不带参数**） | manifest / 组件 / 依赖 / 命名规范静态检查 |
| ④ | `<host>/python-env/python.exe tests/host_load_probe.py` | **真机宿主加载闸**（见下） |

> ③ 认准上面这个副本。`check_plugin.py` 在本机有多份拷贝，`~/maibot-dev-tools/` 下那份是
> **较早的简版**（输出 `[OK]` 且多 24 条），拿它跑出来的数字和历次门禁记录对不上。

用例分布（`tests/` 共 280 条）：

| 文件 | 条数 | 覆盖 |
|---|---|---|
| `tests/test_parser.py` | 128 | 主链路行为/回归（v1.0.1 ~ v1.0.18 逐版修复项） |
| `tests/test_v110_zoom_plugin.py` | 45 | `/bili zoom` 命令链路（v1.1.0） |
| `tests/test_v110_zoom_guard.py` | 18 | 回看护栏（超时 / 路径 / 体积上限，v1.1.0） |
| `tests/test_v1019_hygiene.py` | 16 | 文档一致性、版本对齐、注入块守卫、命令正则 |
| `tests/test_v1020_perf.py` | 16 | 性能/内存专项（v1.0.20/21：空队列短路、预筛、TTL、留痕） |
| `tests/test_v1019_egress.py` | 15 | 出站安全：凭据不外发、逐跳白名单、日志脱敏、同步 CPU 卸载 |
| `tests/test_v110_sprite_slots.py` | 14 | 雪碧图「声明槽位 ≠ 实际帧数」两个缺陷（v1.1.0） |
| `tests/test_v110_context_store.py` | 12 | 会话上下文落盘（坏文件不炸 / 原子写 / LRU+TTL 双收敛） |
| `tests/test_v110_dash_pick.py` | 10 | dash 流选择与降级信号补出（v1.1.0） |
| `tests/test_webui_display.py` | 6 | WebUI 显示为中文标签而非原始键名 |


### 为什么需要 ④ `host_load_probe.py`

`smoke_test.py` 用的是自建 fakehost，**走不到宿主的两道硬闸**：

1. `ManifestValidator` 按 `host_version` 校验 `host_application.min/max_version`
   —— Host 升级后 `max_version` 过低会直接被拒；
2. `PluginLoader._validate_sdk_plugin_contract()` 要求 `on_load` / `on_unload` /
   `on_config_update` **都被覆写**，且 `get_config_reload_subscriptions()` 可调用。

这两道闸只有在真机 Host 上才跑得出来，所以本地 fakehost 永远是绿的。
`host_load_probe.py` 直接 import 宿主 `src.plugin_runtime.runner.plugin_loader`，
对本插件跑一遍 `discover_candidates()` + `load_candidate()`，再核对
`instance.get_components()` 的组件计数，等于**部署前的真机级预演**。

自动定位 Host 根目录（OneKey 的实例目录名不固定，脚本会兜底扫
`%APPDATA%/MaiBotOneKeyDesktop/*/modules/MaiBot`），也可用位置参数或
`MAIBOT_HOST_ROOT` 指定；找不到时**以退出码 0 跳过**（本地无实例不算失败）。

退出码：`0` 通过/跳过、`2` 未发现插件、`3` 加载失败、`4` 组件数不符。
只加载本插件，不触碰同目录其它插件。

v1.0.19 实测（Host 1.3.0 / SDK 2.7.0 / Python 3.12）—— 见 CHANGELOG
[v1.0.19](CHANGELOG.md#v1019-安全修复重定向会让凭据外发--白名单失效上线前全检发现)：

```
[host] version = 1.3.0
[loaded] org.mai-mai.bilibili-video-parser v1.0.19 type=extension
[loaded] capabilities = ['send.text', 'llm.generate', 'api.call']
[components] {'COMMAND': 1, 'HOOK_HANDLER': 3, 'TOOL': 1}
  [COMMAND] bili_parse  (handler=cmd_bili)
  [HOOK_HANDLER] inject_planner_frame_summary
  [HOOK_HANDLER] inject_replyer_frame_summary
  [HOOK_HANDLER] bili_video_detect  (handler=on_incoming_message)
  [TOOL] parse_bilibili_video
[PASS] 宿主加载门禁通过：manifest 兼容 + SDK 契约 + 组件注册全部符合预期
```

v1.0.19 四道门禁：`pytest 159/159`、`smoke PASS`、`check_plugin PASS37 WARN4 FAIL0`、
`host_load_probe PASS`；新增 31 条安全/卫生用例在**宿主自带 Python（3.12 / SDK 2.7.0 /
httpx 0.28.1）**上同样 `31/31`，无 SDK 版本漂移。

## 故障排查

| 症状 | 处置 |
|---|---|
| 群里发链接 bot 没反应 | 查日志 `org.mai-mai.bilibili-video-parser`；确认 `parse.enable_in_group`；确认消息文本含可识别目标（日志有 `视频解析命中` 字样即链路正常，注入后是否回复由 bot 主流程决定） |
| 全是 L3 基础信息 | 未配 SESSDATA 时官方总结命中率低；配 `credential.sessdata`（建议小号）。L2 关键帧需宿主已配置视觉任务 |
| 关键帧识别超时 | 调小 `parse.max_frames`；确认视觉模型可用 |
| HTTPS 证书错误（CERTIFICATE_VERIFY_FAILED） | 运行机存在 TLS MITM 代理时会给 httpx 指定信任链，或将 api.bilibili.com / hdslb 域加入代理白名单 |
| 字幕拿不到 | CC 字幕需 UP 主上传；`SESSDATA` 获取字幕可能触发风控（建议小号） |
| 关键帧总结没进上下文 | 按顺序查日志：① 有没有 `关键帧后台任务已孵化`（没有 → 看紧随的 `后台关键帧跳过：…` 写明的原因：开关关/视觉管理器缺失/30 分钟冷却）；② 有没有 `关键帧后台任务完成（耗时 …：分级耗时）`；③ 有没有 `关键帧总结已入待注入队列`；④ 有没有 `关键帧总结已注入planner/replyer上下文`。任一步缺失都能直接定位到级；`关键帧后台任务失败（阶段：…）` 会指明卡在哪一级 |
| 注入上下文后回复内容仍与视频无关 | 确认后台任务完成时间晚于 bot 首次回复（见 CHANGELOG [v1.0.13「已知时序特性」](CHANGELOG.md#v1013-修复后台链路可观测性原来整段是黑箱)：实测 63.7s，第 1 轮 planner 消息到达后 27s 就开始了）；内容会在该会话下一次模型请求时补上，replyer 链路是兜底注入点 |
| 队列里明明有总结，注入日志却始终不出现 | 见 CHANGELOG [v1.0.15](CHANGELOG.md#v1015-修复注入链路诊断hook-探针--未命中分级告警--会话键对账) 起的**三行日志对账**：① `关键帧注入探针：{channel} hook 首次触发…实例 0x…` 有没有出现 —— **没有 = hook 根本没执行**；② 探针的**实例 id** 与 `关键帧总结已入待注入队列（会话 …；实例 0x…）` 是否一致 —— **不一致 = 插件重载过，队列被 `on_unload` 清空**；③ 探针的 `session_id` 与入队日志的**完整会话键**是否逐字一致 —— **不一致 = 入队/注入两侧 session_id 不同源**。此外 `关键帧注入未命中：…` 告警会直接写明属于哪一种，无需再猜 |
| 三行对账**全部一致**却仍不注入（v1.0.15 的死角） | 出口只剩**判重**。v1.0.16 起判重命中会打 `关键帧总结已在上下文中，跳过重复注入并按已投递处理（{channel}）: {video_id}` —— 看到它说明**该视频总结已在上下文里**（正常）；若看到的是**别的** video_id 命中而本视频没进，则是 v1.0.16 之前的全局 marker bug（升级即可修）。注意 v1.0.16 前判重是**完全静默**的，属于唯一查不到原因的出口。详见 CHANGELOG [v1.0.16](CHANGELOG.md#v1016-修复逐视频判重全局-marker-会永久压掉后续所有视频) |

## 许可证

MIT
