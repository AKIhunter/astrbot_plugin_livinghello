# 图片失败后的调整与取消

适用 **LivingHello 2.11.64 + LivingEmotion 0.14.33**。LH 的每轮请求次数与 LE 的重排轮数独立。两边都设为 5 时，首轮最多 6 次，之后最多 5 轮、每轮最多 5 次，共最多 31 次。切换原图或改用文生图也占用请求次数。可修正失败立即入队，下一次扫描执行。任务保存原始需求、逐次失败及调整记录，模型输入过长时优先保留目标和最近的尝试。

明确策略拒绝、鉴权失败、超时及生成或投递结果未知时不自动重发。限流至少等待 5 分钟。仅确认图片送达后扣除图片额度。

仅在上游明确表示描述可修正时尝试调整。
映射关闭、需改变画面或用尽次数后，
拍照、自拍、画图共用日常说明：

> 这张没能弄好，有些内容我暂时做不了。你想改成什么样，还是这次就算了？

具体改过画面仍被内容规则拒绝时：

> 按你刚才改的想法又试了一下，还是没能弄好。想再调整一下，还是这次就算了？

只在确需用户调整且不能自动重试时，把问句放在同一条说明中；
说明不代表已登记、已生成或已送达，实际结果以回执和交接状态为准。
LE 承诺任务的超时、5xx或网络断开等未知结果停止内部重发，由 LE 按回执核对。
灰名单群或其他发送守卫拒绝时仍保持静默。管理员上游故障提醒独立执行，
额度、参数或发送失败不保证触发该故障提醒。

## 开启与操作

在「回复与私聊 → AI生图」配置并开启生图，在 LivingHello 的接入设置中开启
LivingEmotion；LE 保留承诺开关开启。关闭 LE 接入时仍会说明失败，
但无法依靠 LE 保留、恢复或取消原图片，也不会声称已登记等待。

用户给出具体新画面，例如“改成花园里穿外套的自拍”，可恢复原文生图。
明确未开始的失败（内容拒绝、接口失败、限流、额度不足等）可在用户改动后重新调度，
并重新计算调度次数；新轮次仍会完整经过生图、改写与后续守卫。
纯“嗯 / 好的 / 继续 / 再试一次”不构成画面修改；“算了 / 不拍了 / 不画了”取消内容拒绝的等待图片。
多张等待时需明确选择。LE页面可取消等待或未知任务的后续处理，运行中不可取消；
取消不表示上游请求已撤销，也不再次生成或补发未知图片。
等待期限在LE设置为1–168小时，默认24小时；调度次数用尽的图片等待项在LE另计2小时静默收尾，
到期静默取消并保留原请求证据。
实际调用受主模型、关系许可、额度和发送守卫约束，不能把接受登记当作已经交付。

## 分类与处理

| 受控类别 | 行为 |
| --- | --- |
| `content_rejected` | 映射许可通过时沿原事项有限改词；否则等待具体调整或取消 |
| `rate_limited` | 任务具备所需素材且仍有调度次数时，由 LE 延后五分钟 |
| `provider_error` | 描述被上游判无效（`invalid_request_error`/`invalid_parameter`）时先按规则表与改词模型改词重试，用尽后交 LE 按轮重排；鉴权、权限、模型不存在与无标识 4xx 停下核对设置，不自动换上游 |
| `content_policy_violation`（400/200） | 与 `content_rejected` 相同：先按规则表与改词模型重写再重试，用尽后交 LE 按轮续排；仅 451、`content_safety`、`content_filter`、`policy_rejected` 按策略拒绝立即停止 |
| `result_unknown` | 核对是否生成过，禁止重复收费请求 |
| `delivery_unknown` | 核对已有图片是否收到，禁止盲目补发 |
| `quota_exhausted` | 说明当天数量已到上限；不占一次新请求额度 |

上游 `error.code=content_policy_violation` 识别为策略拒绝，429 为限流，
明确不支持编辑或原图无效时，在允许更换素材且有可靠描述时尝试降级。5xx、请求超时及不明异常按结果未知处理。
上游响应正文只供分类，不进入模型、用户说明或日志。
已有图片只有明确 `False` 拒收才可再送同一张一次；异常、撤回与发送计划失败不盲目重发。

## 交接与迁移

`images/guard_image_failure.py` 提供分类，`guard_image_settings.py` 组织说明与发送；
`guard_image_contract.py` 保存旧版内置工具说明常量，供兼容与迁移；实际工具说明取「提示词注入」保存的文字，默认使用新的简短内置说明。
`integrations/guard_livingemotion.py` 只通过版本契约调用 LE，不读取对方配置或数据库。

需要用户调整内容且不能自动改词时，失败说明与调整问句只发一条，确认后把 `adjustment_asked=true` 交给
`livingemotion.image-followup.v1`。LE 持久保存已问状态，避免再问；
LH 不追加第二条“记下 / 等待”说明。发送失败或结果未知不声称已问成功。
设置错误、额度耗尽和结果未知只说明对应原因，不记为已询问调整，也不承诺稍后重拍。
普通回复、后台图片和到期图片沿用原归属，到期执行直接返回结构化失败，避免再新建一份。

生图工具的可选 `followup_id` 仅恢复当前会话中用户已具体调整的原文生图，
不新建、不立即重复生成；恢复后由 LE 重新调度并重置本轮次数。
用户明确要求重试或旧调用未指定动作且只是追问进度（如“拍的照片呢”）而没有新要求时，同样填 `followup_id` 且 `prompt` 留空，
由 LE 按原画面原样恢复一次（只限明确未开始的失败），不要让用户重新描述或改画面。
定时任务、参考图和结果未知/发送未知等无法确认未开始的失败不能用它强行恢复。
开启 LE 接入时用 `livingemotion.image-policy.v1` 核验关系许可，无法核验则婉拒；
关闭接入时仍用原独立情绪规则。

升级两插件并按宿主提示加载，原配置、额度和缓存继续沿用。
通知、回执和绑定字段按缺省迁移；配置与业务数据库保留，源码通过Git版本恢复。
详细状态机见 [LE 承诺说明](https://github.com/AKIhunter/astrbot_plugin_livingemotion/blob/main/docs/promise.md)，
原事项收费前领取与结算见[回执](image-delivery-receipts.md)。

## 离线验收

历史计数与旧失败对照统一见[更新日志](../CHANGELOG.md)。
测试模型和发送均打桩，协议测试只用本地HTTP，不代表真实平台送达。

普通独立用例由现有 `run_offline_tests.py` 自动发现。
实际门面放在 `tests/promise_adjustment_handoff.py`，单独执行，
LH 独立 CI 不需要相邻 LE 仓库。显式验收需 Python 3.12、两仓库同级，
LE 目录名为 `astrbot_plugin_livingemotion`，并准备 AstrBot 的隔离源码和已有测试依赖：

```bash
export ASTRBOT_NATIVE_SOURCE=/path/to/astrbot
PYTHONPATH=".:tests:$(dirname "$ASTRBOT_NATIVE_SOURCE")" \
  python -m unittest test_promise_adjustment_notice promise_adjustment_handoff test_image_generation
PYTHONPATH=".:tests:$(dirname "$ASTRBOT_NATIVE_SOURCE")" \
  python -m unittest test_image_failure_contract
```

双插件用例固定隔离关系许可，以保证每次实际执行到内容拒绝。
冷启动等待预算为 5 秒，运行时关系核验 0.5 秒不变；此用例验证交接内容及去重，
不验收生产时延或已读状态。维护时应先比对同环境基线，再核对新用例实际走到的失败类别。

2.9.6 延迟门面同时返回 `reason_code`、`exception_type` 和 `requested`；权限或参数预检失败为 `requested=false`。LE 延迟图片遇到未知结果停止内部重发；明确内容拒绝沿用原描述最多请求3次，失败后仍只交接一次。

用户没有指定图片时，只统计符合本次操作条件的待办。仅有一张可原样恢复时使用其原 ID，多张可恢复时先确认目标。用户明确指定的图片不能恢复时，不替换成另一张。

恢复原图片时指定 followup_id 和 material_choice=existing。兼容将素材操作写成 resume。followup_action=retry_original 表示请求原样重拍，adjust 表示调整画面，status 仅查询暂停状态。仅告知更换了模型不授权重拍。恢复成功只表示已排期，是否出图、是否投递要分别看实际回执。
