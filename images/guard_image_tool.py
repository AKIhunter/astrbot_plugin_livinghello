"""原生 FunctionTool 包装，供当前主模型按需选择文生图或图生图。"""
from dataclasses import field
from typing import Any

from pydantic.dataclasses import dataclass
from astrbot.core.agent.tool import FunctionTool
from astrbot.core.astr_agent_context import AstrAgentContext
try:
    from ..reply.guard_prompt_injection import IMAGE_DESCRIPTION
except ImportError:  # 兼容插件现有单文件/顶层包测试入口。
    from reply.guard_prompt_injection import IMAGE_DESCRIPTION


@dataclass
class GenerateImageTool(FunctionTool[AstrAgentContext]):
    __pydantic_config__ = {"arbitrary_types_allowed": True}
    service: Any = None
    name: str = "livinghello_generate_image"
    description: str = IMAGE_DESCRIPTION
    parameters: dict = field(default_factory=lambda: {
        "type": "object",
        "properties": {
            "prompt": {"type": "string", "description": (
                "内部画面描述。以用户最终想看到的画面为准：把当前请求和关联上文中已明确的主体、穿搭、"
                "场景、姿势、视角、光线写清楚；用户明确要求的细节要延续，不要丢掉。"
                "用户没指定姿势、动作、视角或构图时，要主动换一个和本会话最近 1～2 张不同的姿势、动作、"
                "视角或画面重点，不要复述上一张；用户明确指定姿势或动作时才沿用。"
                "不要用固定示例替换已确认的细节；只加与请求有关的细节，简短清楚。"
                "用具体、可画的描写（材质、动作、光线、构图），避免抽象感受与含糊比喻。"
                "不要把描述复述在给对方的正文里。")},
            "use_reference": {"type": "boolean", "description": "true使用本次输入图片做图生图；false文生图"},
            "promise_id": {"type": "string", "description": (
                "本轮兑现当前会话已经接受、尚未执行的图片事项时填写原ID。"
                "发送成功才完成该项；暂停项须先按followup_id规则恢复，不绕过未知结果。")},
            "followup_id": {"type": "string", "description": (
                "用户给出新画面或具体修改后，填当前会话待办ID，恢复原待办并重新调度。"
                "仅限文生图；内容拒绝、接口失败、限流或额度不足等明确未开始的失败可以恢复；"
                "结果未知、发送未知和无法确认是否已开始的失败不能用它强行重试。")},
        },
        "required": ["prompt"],
        "additionalProperties": False,
    })
    execution_timeout: float | None = None

    def __post_init__(self):
        if self.execution_timeout is None and self.service is not None:
            getter = getattr(self.service, "image_tool_timeout", None)
            if callable(getter):
                self.execution_timeout = getter()

    async def call(self, context, **kwargs):
        node = context
        for _ in range(5):
            if callable(getattr(node, "get_sender_id", None)):
                break
            node = getattr(node, "event", None) or getattr(node, "context", None)
            if node is None:
                return "缺少当前会话，不能生图或发送图片。"
        if not callable(getattr(node, "get_sender_id", None)) or self.service is None:
            return "缺少当前会话或生图能力。"
        pid = kwargs.get("promise_id")
        if pid is not None:
            if (not isinstance(pid, str) or not 1 <= len(pid) <= 128
                    or kwargs.get("followup_id") is not None
                    or kwargs.get("use_reference", False) or node.get_extra("cron_job")):
                return "原图片事项参数无效；暂停项先按原规则恢复，不要绕过。"
        cached = node.get_extra("_livinghello_image_job")
        if cached and cached.get("promise_id") != pid:
            return "本轮已有另一张图片决定；这次事项未执行，不要声称已完成。"
        node.set_extra("_livinghello_requested_promise", pid)
        if kwargs.get("followup_id") is not None:
            if kwargs.get("use_reference", False) or node.get_extra("cron_job"):
                return "该待办需要用户新一轮调整文生图需求，不能用参考图或定时任务强行恢复。"
            try:
                from ..integrations.guard_livingemotion import image_followup
            except ImportError:
                from integrations.guard_livingemotion import image_followup
            receipt = await image_followup(
                self.service.context, node, getattr(self.service.plugin, "config", None),
                promise_id=kwargs["followup_id"], prompt=kwargs.get("prompt"))
            if receipt and receipt.get("status") == "resumed":
                return "已用用户调整后的画面恢复原待办，稍后由原任务交付，不要重复生图或新建承诺。"
            return "原待办没有恢复，需要明确调整画面，或先核对未知结果；不要再调用生图绕过。"
        if node.get_extra("cron_job"):
            # 定时主代理没有普通回复发送阶段，不能把图片挂着等 after-sent。
            if kwargs.get("use_reference", False):
                return "定时生图没有本次用户参考图片，请使用文生图。"
            result = await self.service.plugin.execute_deferred_image(node, kwargs.get("prompt"))
            if result.get("status") == "sent":
                detail = str(result.get("revised") or "")
                return "图片已发送到当前会话。" + (f"实际画面：{detail}。" if detail else "")
            return "定时图片未确认发送，请勿再次调用生图工具。"
        return await self.service.generate(node, kwargs.get("prompt"), kwargs.get("use_reference", False))
