"""原生 FunctionTool 包装，供当前主模型按需选择文生图或图生图。"""
from dataclasses import field
from typing import Any

from pydantic.dataclasses import dataclass
from astrbot.core.agent.tool import FunctionTool
from astrbot.core.astr_agent_context import AstrAgentContext
from .guard_image_contract import (
    IMAGE_COLOR_PRECEDENCE_RULE,
    IMAGE_FOOT_FRAMING_RULE,
    IMAGE_FRAMING_RULE,
    IMAGE_PRESENTATION_RULE,
    IMAGE_SUBJECT,
    IMAGE_SUBJECTS,
)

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
                "场景、姿势、视角、光线写清楚。"
                + IMAGE_PRESENTATION_RULE +
                "用户没指定姿势、动作、视角或构图时，要主动换一个和本会话最近 1～2 张不同的姿势、动作、"
                "视角或画面重点，不要复述上一张；用户明确指定姿势或动作时才沿用。"
                "每张图只写一个主姿势，最多再写一个手部动作；不要同时叠加跪、趴、撑床、回头、另一只手做事等多个动作，"
                "不写「没撑稳」这类不稳定支撑。"
                "景别必须与入画范围一致：特写只写脸或局部；半身写腰部以上，不写膝盖、双腿、双脚；"
                "全身写从头顶到脚完整入画；不写「半身加脚入画」这类混合景别。"
                + IMAGE_FRAMING_RULE +
                "手不要遮住脸、眼睛或嘴，写清手放在哪里，并写「五指自然清晰」。"
                + IMAGE_FOOT_FRAMING_RULE
                + IMAGE_COLOR_PRECEDENCE_RULE +
                "写清可见四肢的位置、遮挡关系和放松状态，用「手指自然清晰」「四肢比例自然」这类正向描述。"
                "LH 出镜时，人物外貌由系统固定人物卡补充，不要重复发色、瞳色、耳朵、角、翼、尾等设定。"
                "画其他人物时，保留用户对该人物的描述，不要套用 LH 外貌。"
                "不要用固定示例替换已确认的细节；只加与请求有关的细节，简短清楚。"
                "用具体、可画的描写（材质、动作、光线、构图），避免抽象感受与含糊比喻。"
                "不要把描述复述在给对方的正文里。")},
            "subject": {"type": "string", "enum": list(IMAGE_SUBJECTS), "description": (
                "先根据本轮和紧接的上文判断谁出镜。"
                "livinghello：确定是你（LH）出镜，包括连续出图只改穿搭、动作、场景或镜头，例如接着你的自拍说「换黑色丝袜」。"
                "previous：本轮明确要沿用上一张的主体、未要求换人，且本轮历史回执为对应的上一张标记了 previous_subject；"
                "只因有旧图不能选 previous。"
                "other：明确画别人、没有你出镜，或换到无关的新画面。即使画法是自拍也选 other。"
                "主体关键信息不清楚时先简短确认。")},
            "use_reference": {"type": "boolean", "description": "true使用本次输入图片做图生图；false文生图"},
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
        subject = kwargs.get("subject")
        if "subject" in kwargs and (not isinstance(subject, str) or subject not in IMAGE_SUBJECTS):
            return "生图主体无效，本次未生图。"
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
        if subject == "previous":
            subject = self.service.previous_image_subject(node)
            if subject is None:
                return "没能确认上一张的主体，本次未生图。若用户是在让你自己出镜（你/宝贝/你穿什么），请改用 subject=livinghello 重新调用一次；其他情况自然确认要画谁，不要承诺。"
        if cached and cached.get("subject") != subject:
            return "本轮已有一张图片决定；新主体未执行，不要声称已完成。"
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
