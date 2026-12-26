"""原生 FunctionTool 包装，供当前主模型按需选择文生图或图生图。"""
from dataclasses import field
from typing import Any

from pydantic.dataclasses import dataclass
from astrbot.core.agent.tool import FunctionTool
from astrbot.core.astr_agent_context import AstrAgentContext
from .guard_image_contract import IMAGE_SUBJECT, IMAGE_SUBJECTS

try:
    from ..reply.guard_prompt_injection import IMAGE_DESCRIPTION
except ImportError:  # 兼容插件现有单文件/顶层包测试入口。
    from reply.guard_prompt_injection import IMAGE_DESCRIPTION


@dataclass
class GenerateImageTool(FunctionTool[AstrAgentContext]):
    __pydantic_config__ = {"arbitrary_types_allowed": True}
    service: Any = None
    feedback_only: bool = False
    name: str = "livinghello_generate_image"
    description: str = IMAGE_DESCRIPTION
    parameters: dict = field(default_factory=lambda: {
        "type": "object",
        "properties": {
            "prompt": {"type": "string", "description": (
                "转交用户本轮想看的画面与上文已明确的要求，不复述给用户。"
                "反馈操作时写明本次具体问题或想怎样修；确认修好时写一句确认。")},
            "subject": {"type": "string", "enum": list(IMAGE_SUBJECTS), "description": (
                "livinghello=LH 出镜；other=其他主体；previous=明确沿用上一张主体。"
                "主体不清楚时先确认。")},
            "feedback_action": {"type": "string", "enum": ["record", "redraw", "confirm"],
                                "description": "record 只记缺陷；redraw 用户明确要修正后再画；confirm 用户明确说修好了。"},
            "feedback_image_id": {"type": "string", "description": "已发图片的回执ID。能确认对应图片时填写；不要猜。"},
            "use_reference": {"type": "boolean", "description": "true使用本轮用户输入图片；false时沿用上图的请求自动引用上次成图"},
            "require_previous_image": {"type": "boolean", "description": "必须严格依赖上张原图时设为true，不允许文生图替代。"},
            "promise_id": {"type": "string", "description": (
                "本轮兑现当前会话已经接受、尚未执行的图片事项时填写原ID。"
                "发送成功才完成该项；暂停项须先按followup_id规则恢复，不绕过未知结果。")},
            "followup_id": {"type": "string", "description": (
                "用户给出新画面或具体修改后，填当前会话待办ID，恢复原待办并重新调度。"
                "仅限文生图；内容拒绝、接口失败、限流或额度不足等明确未开始的失败可以恢复；"
                "结果未知、发送未知和无法确认是否已开始的失败不能用它强行重试。")},
        },
        "required": ["prompt", "subject"],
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
        if (not self.feedback_only and kwargs.get("feedback_action") not in ("record", "confirm")
                and kwargs.get("followup_id") is None and not node.get_extra("cron_job")):
            from .execution_audit import observe
            observe(node, "tool")
        subject = kwargs.get("subject")
        strict = kwargs.get("require_previous_image", False)
        if type(strict) is not bool or (strict and (kwargs.get("use_reference") or kwargs.get("promise_id")
                or kwargs.get("followup_id") or node.get_extra("cron_job")
                or (subject != "previous" and kwargs.get("feedback_action") != "redraw"))):
            return "请确认要保留的上一张图片，本次未生图。"
        if "subject" in kwargs and (not isinstance(subject, str) or subject not in IMAGE_SUBJECTS):
            return "生图主体无效，本次未生图。"
        if self.feedback_only and kwargs.get("feedback_action") not in ("record", "confirm"):
            return "当前只能记录已发图片的问题或确认修正，本次未出图。"
        if "feedback_action" in kwargs or "feedback_image_id" in kwargs:
            if (kwargs.get("feedback_action") not in ("record", "redraw", "confirm")
                    or kwargs.get("promise_id") is not None or kwargs.get("followup_id") is not None
                    or kwargs.get("use_reference", False) or node.get_extra("cron_job")):
                return "图片反馈参数不匹配，本次未生图。"
            return await self.service.apply_feedback(
                node, kwargs["feedback_action"], kwargs.get("feedback_image_id"),
                kwargs.get("prompt"), subject, strict=strict)
        pid = kwargs.get("promise_id")
        if pid is not None:
            if (not isinstance(pid, str) or not 1 <= len(pid) <= 128
                    or kwargs.get("followup_id") is not None
                    or kwargs.get("use_reference", False) or node.get_extra("cron_job")):
                return "原图片事项参数无效；暂停项先按原规则恢复，不要绕过。"
        cached = node.get_extra("_livinghello_image_job")
        if cached and cached.get("promise_id") != pid:
            return "本轮已有另一张图片决定；这次事项未执行，不要声称已完成。"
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
        if subject == "previous" and not (cached or pid or node.get_extra("cron_job") or kwargs.get("use_reference")):
            return await self.service.apply_feedback(node, "continue", None, kwargs.get("prompt"), subject, strict=strict)
        if subject == "previous":
            subject = self.service.previous_image_subject(node)
            if subject is None:
                return "没能确认上一张的主体，本次未生图。若用户是在让你自己出镜（你/宝贝/你穿什么），请改用 subject=livinghello 重新调用一次；其他情况自然确认要画谁，不要承诺。"
        if cached and cached.get("subject") != subject:
            return "本轮已有一张图片决定；新主体未执行，不要声称已完成。"
        if not cached and not node.get_extra("_livinghello_pending_image"):
            from .continuation import KEY
            node.set_extra(KEY, None)
            node.set_extra("_livinghello_image_feedback", None)
        node.set_extra("_livinghello_requested_promise", pid)
        node.set_extra(IMAGE_SUBJECT, subject)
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
