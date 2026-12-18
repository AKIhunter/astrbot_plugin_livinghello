<div align="center">

# LivingHello

![LivingHello 像素机器人与消息判断](.github/img/Banner.png)

[![AstrBot](https://img.shields.io/badge/AstrBot-4.29.1%E2%80%934.31.x-3a8060)](https://docs.astrbot.app/)
[![Version](https://img.shields.io/badge/version-2.11.36-3a8060)](CHANGELOG.md)

**简体中文** · [English](README.en.md)

</div>

让机器人先理解话题，在合适的时候接话。LivingHello先判断参与是否合适，
再交给AstrBot主模型和人格回复；支持连续消息合并、图片理解、分段、引用、语音和独立生图。
开发者：[AKIhunter](https://github.com/AKIhunter)；反馈QQ群：991350637，验证内容：实现AGI。

输入理解、人设隔离和断线补答由LH独立实现；人格与发送沿用AstrBot原生链路。
恢复补答的有效期和未知发送边界见[独立实现说明](docs/independent-runtime.md)。

## 🎯 能做什么

| 需求 | 功能 |
| --- | --- |
| 合适时接话 | 规则预筛、文字判定、视觉补证、语义否决和分数阈值 |
| 等你说完 | 同用户连续碎片合并，安静期与整批总等待上限 |
| 理解图片和媒体 | OCR文字证据、视觉观察、转发与引用链预算 |
| 回复更好读 | 段落与气泡、首条引用和@、标点清理、原生TTS |
| 按需画图 | 先回文字，再独立生成和发送；提示词映射、成功用词复用 |
| 记清图片结果 | 持久生成与发送回执；可按LE原事项ID领取和结算 |
| 找到该配的设置 | 七步「快速开始」，点条目直达对应位置 |
| 看懂为什么没回 | 自动更新的判定、请求追踪、工具和发送阶段 |
| 使用背景与情绪 | 可选LivingMemory、LivingEmotion公开契约 |

<a id="quick-start"></a>

## 🚀 第一次使用

1. 在AstrBot 4.29.1–4.31.x插件管理中通过本仓库地址安装，打开插件页面 `guard`。
2. 点顶部「快速开始」，依次核对闸门模式、判定模型、回复范围和 AstrBot 主模型。
3. 按需调整回复方式、分段、视觉、语音、生图、配套插件和故障提醒。人格在 AstrBot 面板设置。
4. 点「保存更新」，在测试会话发一条消息，到「运行概览 → 最近判定」确认判断、生成和发送结果。

> 引导条目只定位，不会自动修改、保存或试跑。再次点「快速开始」可回到原步骤。

**目录：** [模式](#modes) · [生图](#image-generation) · [文档](#documentation) · [常见问题](#faq) · [兼容性](#compatibility) · [更新日志](#release-notes)

<a id="modes"></a>

## 🧭 模式与发送边界

`enforce`静默时停止主回复；`shadow`记录判定并继续原生生成。两者都保留名单和明确禁聊限制。
原生@有直接路径，仍受碎片和发送检查。私聊是否评分由独立开关控制。
私聊窗口内的新消息可顶替尚未发送的旧回复；已发气泡不回收。
群聊水位默认不生效，总回复有效期仍优先检查。
判定模型留空时跟随会话模型；实际生效的原生配置由 AstrBot 分配。文字试跑调用判定模型，不生成主回复或发送消息。

<a id="image-generation"></a>

## 🎨 独立生图

在「回复与私聊 → 原生配置 → AI生图」选择实际支持生图的连接、协议、尺寸和每日额度。
主模型调用工具后先回文字，再发图片。`prepared`仅准备，`generated`仅生成，
`sent`记录发送接口受理，不表示用户已读。

映射开关、JSON规则和学习开关在同页设置；局部成功词对按实际连接、模型与协议复用。
页面自动显示生效规则数、规则来源与加载失败原因；手工规则、LE修复与历史词对共用画面要点校验。
查看[加载与校验逻辑图](docs/image-prompt-mapping.md#加载与校验逻辑)或打开[在线交互示例](https://akihunter.github.io/astrbot_plugin_livinghello/image-mapping-flow/)。
LE可以对明确拒绝或超长描述有限调整等义词，改变场景须用户确认；未知请求不重复收费。
与LivingEmotion0.6.1配合时可按原promise_id结算，成功后后续轮次读取发送事实。
LH改词次数支持0–10，实际受LE剩余自动重试预算限制；挂起任务可在LE页面取消。

「回复与私聊 → 提示词注入」可查看托管的预置提示词，按需编辑普通提示词。生图风格、私人映射表和学习数据留在本地。
角色/自拍类生图默认读取当前会话人格外貌；也可在 AI生图填写人物角色卡覆盖，留空不注入内置卡。

<a id="documentation"></a>

## ⚙️ 文档

| 要查什么 | 入口 |
| --- | --- |
| 快速开始、模型人格、分段、试跑和排障 | [使用指南](docs/usage.md#打开控制台并保存) |
| 每个配置项、默认值、保存位置和作用 | [配置参考](docs/configuration.md) |
| 技术原理与功能判断流程 | [流程说明](docs/architecture.md)与[判断逻辑](docs/decision-logic.md) |
| 判定与回复历史条数、短流水格式 | [历史说明](docs/history-context.md#主回复模型的lh短流水) |
| 图片映射、重试和成功用词 | [映射说明](docs/image-prompt-mapping.md) |
| 图片回执与原事项结算 | [回执契约](docs/image-delivery-receipts.md) |
| 一键导出近3天的脱敏诊断包 | [诊断日志](docs/diagnostics.md) |
| 判断详情、自动刷新、原样复制与判定规则 | [详情与复验](docs/decision-details.md) |
| 开发、测试与接口 | [开发维护](docs/development.md) |
| 功能边界、依赖与插件重叠 | [边界与重叠](docs/feature-boundaries.md) |
| 全部当前文档 | [文档索引](docs/README.md) |
| 历史变更 | [更新日志](CHANGELOG.md) |

<a id="faq"></a>

## ❓ 常见问题

- 映射表写坏后，查看AI生图状态栏的具体原因；修复JSON即可热恢复。同一路径优先保留本实例的有效旧表，首次无效或缺失时用内置规则。
- 生图超时或结果未知时不会自动补发；核对请求与发送回执后再决定下一步。
- 模型保存后会话未变化时，在AstrBot核对该会话的配置分配。更多排查见[使用指南](docs/usage.md#根据记录排查)。

<a id="compatibility"></a>

## 🧩 兼容性

需要AstrBot 4.29.1–4.31.x；LivingEmotion、LivingMemory均为可选接入。生图承诺修复配套LE≥0.6.1。
装多个主动发送、记忆或回复闸门插件前，先看[功能边界与插件重叠](docs/feature-boundaries.md)。

| 平台 | AstrBot适配器 | 支持范围 |
| --- | --- | --- |
| QQ（OneBot v11，如NapCat） | `aiocqhttp` | 群聊与私聊的参与判断、碎片合并和回复；另有QQ号码名单、管理员QQ提醒和撤回保护 |
| Telegram | `telegram` | 通用参与判断、碎片合并和回复；已有离线会话隔离与发送保护测试 |
| Discord | `discord` | 通用参与判断和回复；已有离线发送保护测试 |

Telegram、Discord尚未完成真实平台收发验收。图片、引用、@和语音发送取决于适配器能力；
QQ撤回保护需收到OneBot撤回通知，并处于碎片等待窗口。
其他AstrBot平台使用通用消息接口，但尚未逐个平台验收，暂不列入支持声明。
详见[平台功能与限制](docs/usage.md#平台功能与限制)。分享排障资料时优先用[脱敏诊断包](docs/diagnostics.md)，注意判定原始输入可能含聊天正文。

## ⌨️ 使用指令

主要入口为插件页面 `guard`。管理命令、调用权限和公开接口见[开发维护](docs/development.md)；
模型在「回复与私聊 → 原生配置」设置，人格在 AstrBot 面板设置。

判定、图片理解、文字试跑、TTS和生图可能产生所选Provider费用。
离线测试使用假模型和假发送，不代表真实模型效果或平台最终送达。

<a id="release-notes"></a>

## 📜 更新日志

**2.11.36** 诊断日志采集器移除对 Python 内置 `logging` 模块的依赖，改为按宿主 logger 的处理器协议挂载；插件运行日志、宿主停止传播标记和流水线警告的采集范围与输出保持不变。详见[更新日志](CHANGELOG.md)。

**2.11.35** 生图工具 `followup_id` 说明与 LE 规则对齐：用户给出新画面或具体修改后，内容拒绝、接口失败、限流或额度不足等明确未开始的失败可恢复原待办并重新调度、重新计算次数；结果未知、发送未知和无法确认是否已开始的失败仍须核对。详见[更新日志](CHANGELOG.md)。

**2.11.34** 修复合并转发的图片交接：主回复复用已下载的图片，单张下载失败时保留已识别的文字，不会再把失败的旧链接交给主模型。详见[更新日志](CHANGELOG.md)。

**2.11.32** 其他插件直发私聊后可通过 `note_outbound_message` 登记正文，LH 下一轮以临时块注入并消费；按 umo 隔离，最多 8 条、30 分钟过期，支持 message_id 或来源+正文去重，日志不打印正文。同时把 `astrbot_version` 放宽为 `>=4.29.1,<4.32`，支持 4.31.x。详见[更新日志](CHANGELOG.md)。

**2.11.31** 合并转发图片补进回复闸门，判定模型请求看图时不再误报 `image_unavailable`；steering 收紧为同 owner 且在碎片窗口内才允许打断，其他发送者或窗口外消息改为独立轮次；cron 的 `send_message_to_user` 纯文本按回复分段口径逐条发送，附件不拆，部分失败只补未发段。详见[更新日志](CHANGELOG.md)。

**2.11.30** 修复回复重试阶段被窗口外新消息误判为 `context_changed` 而取消的问题：retry 现在只走 `_stale_reason`，仅撤回、过期或同 owner 水位窗口内顶替会取消，窗口外继续重试。同步修复同一条入站消息把 `context_revision` 加两次的问题。生产只读日志确认原请求为 `CancelledError`/`aborted`，全量离线 1449 项新增失败 0。详见[更新日志](CHANGELOG.md)。

**2.11.29** 修复 `find_current_runner` 在 AstrBot 4.30.2 上定位不到当前运行器，导致 `reply_retry` 只记录 `uncollected/unsupported_runner`、主模型首输出超时和重试不生效的问题。新逻辑优先从运行上下文携带的运行时/会话表定位，并校验运行上下文身份与运行器能力；旧版栈扫描保留为兜底，同时识别公开步骤、内部步骤和原生内部步骤三种帧名。诊断记录区分“找不到运行器”和“运行器能力不兼容”。新增 6 项回归测试，全量离线测试新增失败 0。详见[更新日志](CHANGELOG.md)。

**2.11.28** 预 gate 默认关闭，不再额外调用判断模型；关闭时只保留最终 gate 和正常回复路径。升级时会把旧配置里显式开启的 `fragment_pre_gate_enabled` 一次性改为关闭，并写入 `config_migration_version` 标记；之后手动重新开启会保持开启。详见[更新日志](CHANGELOG.md)。

**2.11.27** 闸门异常改为 fail-closed：不启动主模型、用户侧不回复、管理员告警；闸门放行后必须可见回复；静默消息仍进入会话上下文。黑白灰名单总开关覆盖群和 QQ 号，关闭后群聊与私聊都按普通消息处理；用户侧不再暴露主动判定三种模式。详见[更新日志](CHANGELOG.md)。

**2.11.26** 生图失败新增显式 v2 交接：451/`content_safety` 归为 `policy_rejected`，不再做 5 次同句重试；取消/重载先持久化 pending，启动时重试交接。详见[更新日志](CHANGELOG.md)。

**2.11.25** 空正文/推理-only 补答不再被后续消息顶替；预 gate 新增总预算，视觉超时 fail-open；模型失败告警按上游+模型聚合 incident。详见[更新日志](CHANGELOG.md)。

**2.11.24** 模型失败告警新增“会话”行：群聊显示群号、私聊显示对方 QQ，取不到时显示 `-`。详见[更新日志](CHANGELOG.md)。

**2.11.23** 新增发送前内容校验（`log` 默认只记录），补回执上下文、结构化回复和校验超时处理。详见[更新日志](CHANGELOG.md)。

**2.11.22** 修复碎片预 gate 的内部方法被误注册为事件处理器导致每条消息报 `missing 2 required positional arguments`；保留三参数内部调用，预 gate 行为不变。详见[更新日志](CHANGELOG.md)。

**2.11.21** 模型失败告警补齐管理员私聊四字段并按「模型+错误类别」10 分钟限频，成功调用后重置；cron 回复健康收尾只处理主代理，子代理不再误结束主轮。同步新增新手引导、发送前内容校验、轮次水位、碎片预 gate/条数封批与称呼边界匹配，私聊默认由 LH 接管。详见[更新日志](CHANGELOG.md)。

**2.11.20** 补齐 AstrBot 4.30 的 cron 标记：`AgentWakeupEvent(source=cron)` 在普通消息处理前回填 `cron_job`，定时生图、回复健康和情绪桥接不再因缺少标记而漏判；4.29 的 `CronMessageEvent` 与已有 `cron_job` 原样保留，普通消息不受影响。详见[更新日志](CHANGELOG.md)。

**2.11.19** 修复群聊水位顶替误伤明确呼叫：普通群消息不再取消正在处理的 @ 或配置称呼回复，窗口内新的明确呼叫仍可顶替，私聊规则与默认配置不变。详见[更新日志](CHANGELOG.md)。

**2.11.17** 同时兼容 AstrBot 4.29.1–4.30.2：人格解析器按宿主签名适配四参数/四元组与两参数/三元组；原生模型、人格配置同时识别 `agent_runner.config.*` 和 `agent.config.*`，运行器同时识别 `runner_type == "local"` 与 `runtime == "astrbot"`；断线补答按宿主版本传入 `agent_runtimes`。详见[更新日志](CHANGELOG.md)。

**2.11.16** 清理回复链路的标点处理与旧技术名：事件状态键统一为 `_livinghello_*`，跨插件读取的键保留一版旧名双写；移除无调用的旧打分入口，并同步测试、页面示例和文档。标点清理与本次改名均见[更新日志](CHANGELOG.md)。

**2.11.15** QQ 原生表情按 id 映射成中文名，纯表情消息从 `[表情:14]` 变成 `[表情:微笑]`，判定和主模型都能直接读懂；内置 294 条常用名称，宿主有表情目录时优先用目录覆盖，未知 id 保留编号。消息链路和群聊行为不变。详见[更新日志](CHANGELOG.md)。

## 交流群
LivingEmotion & LivingHello 插件鱼群（QQ 群 991350637），扫码加入：
<img src="assets/qq-group-991350637.png" alt="LivingEmotion & LivingHello 插件鱼群 QQ 群二维码" width="140">
