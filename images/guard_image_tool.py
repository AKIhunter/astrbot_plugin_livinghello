"""原生 FunctionTool 包装，供当前主模型按需选择文生图或图生图。"""
from dataclasses import field
import hashlib
import json
from typing import Any

from pydantic.dataclasses import dataclass
from astrbot.core.agent.tool import FunctionTool
from astrbot.core.astr_agent_context import AstrAgentContext
from .guard_image_contract import IMAGE_SUBJECT, IMAGE_SUBJECTS
from .reference_choice import RECOVERED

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
            "material_choice": {"type":"string","enum":["new","choose","previous","ask","resume","cancel","existing"],
                "description":"普通生图必须选择：独立文生图 new；明确选本次附件或引用 choose；明确改你的上次成图 previous；"
                              "原图/成图/素材有歧义或要组合多图 ask，不猜最近图。只说风格不指定底图。"
                              "用户补选之前待定请求 resume；取消 cancel。反馈、定时或待办工具操作填 existing。"},
            "material_source": {"type":"string","enum":["any","direct","quoted"],"description":(
                "素材来源：direct=用户这条消息直接附带的图；quoted=用户引用或转发消息里的图；"
                "any=不确定或任一即可（默认）。拿不准就填 any，不要猜。")},
            "material_number": {"type":"integer","minimum":1,"description":"用户明确指定的那条消息内的图片序号，从1起，不替用户猜序号。"},
            "material_update": {"type":"string","description":"补引用时用户另提的明确修改；只说这张则不填。"},
            "require_previous_image": {"type": "boolean", "description": "必须严格依赖上张原图时设为true，不允许文生图替代。"},
            "promise_id": {"type": "string", "description": (
                "本轮兑现当前会话已经接受、尚未执行的图片事项时填写原ID。"
                "发送成功才完成该项；暂停项须先按followup_id规则恢复，不绕过未知结果。")},
            "followup_action": {"type": "string", "enum": ["retry_original", "adjust", "status"],
                "description": "仅与 followup_id 一起用，素材填 existing。明确原样重试选 retry_original，"
                               "prompt 为空；具体修改选 adjust。仅问状态、说明换了模型选 status，不重拍。"},
            "followup_id": {"type": "string", "description": (
                "用户给出新画面或具体修改后，填当前会话待办ID，恢复原待办并重新调度。"
                "原有参考图由原任务保留；内容拒绝须调整，结果明确未开始时可按原要求重试；"
                "结果未知、发送未知和无法确认是否已开始的失败不能用它强行重试。"
                "用户要求再试而没有新要求时，只选可原样恢复的一项，填 followup_id，"
                "prompt 必须留空，插件会按原画面原样恢复一次（不要把用户那句追问填进 prompt）；"
                "不要要求用户重新描述，也不要说没画面拍不了。")},
        },
        "required": ["prompt", "subject", "material_choice"],
        "additionalProperties": False,
    })
    execution_timeout: float | None = None

    def __post_init__(self):
        if self.execution_timeout is None and self.service is not None:
            getter = getattr(self.service, "image_tool_timeout", None)
            if callable(getter):
                self.execution_timeout = getter()

    def _reject(self, node, reason, kwargs):
        """入口拒绝必须留痕。
        2027-01-01 08:00 定时自拍：主模型已调用生图工具，却因参数校验在入口
        被拒，20ms 返回，既无日志也无轨迹和回执，只能靠排除法定位。这里统一
        记录原因与参数（不含画面描述），并保留原返回文案。
        """
        if not node.get_extra("cron_job") and not node.get_extra("_livinghello_image_receipt_text"):
            node.set_extra("_livinghello_image_receipt_text", "这次还没开始拍，我没能确认要用的画面或素材。")
        try:
            self.service.plugin.logger.warning(
                "[LH-img] 工具入口未执行 reason=%s cron=%s args=%s", reason,
                bool(node.get_extra("cron_job")),
                json.dumps({k: v for k, v in kwargs.items() if k != "prompt"},
                           ensure_ascii=False, default=str)[:300])
        except Exception:
            pass
        return reason

    async def call(self, context, **kwargs):
        result = await self._call(context, **kwargs)
        # 每次调用都留下有效入参与返回值。2027-01-01 13:54 两次调用被入口挡回，
        # 既没有日志也没有轨迹，无法判断主模型到底传了什么。
        try:
            self.service.plugin.logger.warning(
                "[LH-img] 工具调用 args=%s -> %s",
                json.dumps({k: v for k, v in kwargs.items() if k != "prompt"},
                           ensure_ascii=False, default=str)[:300],
                str(result)[:240])
        except Exception:
            pass
        return result

    async def _call(self, context, **kwargs):
        node = context
        for _ in range(5):
            if callable(getattr(node, "get_sender_id", None)):
                break
            node = getattr(node, "event", None) or getattr(node, "context", None)
            if node is None:
                return "缺少当前会话，不能生图或发送图片。"
        if not callable(getattr(node, "get_sender_id", None)) or self.service is None:
            return "缺少当前会话或生图能力。"
        if (not node.get_extra("cron_job") and not node.get_extra("livingemotion:promise_id")
                and self.service.material_choices.bare_original(node)):
            return "本轮只收到了图片，尚无生图要求。可以谈图片内容，本轮不生图。"
        if (not self.feedback_only and kwargs.get("feedback_action") not in ("record", "confirm")
                and kwargs.get("followup_id") is None and not node.get_extra("cron_job")):
            from .execution_audit import observe
            observe(node, "tool")
        subject = kwargs.get("subject")
        if node.get_extra("_livinghello_followup_closed"):
            return "本轮已经处理了图片待办，不能重复生图或重新登记。"
        if kwargs.get("followup_action") is not None and not kwargs.get("followup_id"):
            return self._reject(node, "需要明确暂停的图片事项，本轮未执行。", kwargs)
        if kwargs.get("followup_id") is not None:
            if (not kwargs["followup_id"] or node.get_extra("_livinghello_image_job")
                    or (kwargs.get("followup_action") in ("status", "retry_original")
                        and kwargs.get("use_reference"))
                    or node.get_extra("_livinghello_pending_image")
                    or any(kwargs.get(k) is not None for k in (
                        "promise_id", "feedback_action", "feedback_image_id", "material_number"))
                    or kwargs.get("material_source") not in (None, "any") or kwargs.get("material_update")
                    or (kwargs.get("material_choice") == "resume" and kwargs.get("use_reference"))):
                return self._reject(node, "恢复待办不能同时选择其他操作或素材，未执行。", kwargs)
            # 在指定暂停 ID 时 resume 与 existing 都指取回原任务，绝不重选底图。
            if kwargs.get("material_choice") == "resume":
                kwargs["material_choice"] = "existing"
        special = (self.feedback_only or node.get_extra("cron_job") or any(
                kwargs.get(k) for k in ("feedback_action","feedback_image_id","followup_id","promise_id")))
        if special and kwargs.get("material_choice") not in (None, "existing", "previous"):
            if node.get_extra("cron_job") and not kwargs.get("feedback_action"):
                # 定时任务没有本轮用户素材；主模型按工具说明给普通生图填 new
                # 是合理的，按 existing 执行，不能因此把整次定时拍照拒掉。
                kwargs["material_choice"] = "existing"
            else:
                return self._reject(node, "素材选择与反馈或待办操作冲突；未执行，请按本次意图选择一种操作。", kwargs)
        if (not special and node.get_extra(RECOVERED) is not None
                and kwargs.get("material_choice") not in ("new", "ask", "cancel", "resume")):
            # 引用图已经找回：素材参数统一按“使用这张引用图”执行。
            # 主模型对 choose/previous/缺省的选词差异、顺手填的来源或序号，都不该把改图挡回。
            kwargs["material_choice"] = "choose"
            kwargs["use_reference"] = True
            kwargs.pop("material_source", None)
            kwargs.pop("material_number", None)
            kwargs.pop("require_previous_image", None)
        if (not special and not node.get_extra("_livinghello_image_job")
                and not node.get_extra("_livinghello_pending_image")):
            if reason := self.service.material_choices.resolve(node, kwargs):
                return reason
            subject = kwargs.get("subject")
        strict = kwargs.get("require_previous_image", False)
        if type(strict) is not bool or (strict and (kwargs.get("use_reference") or kwargs.get("promise_id")
                or kwargs.get("followup_id") or node.get_extra("cron_job")
                or (subject != "previous" and kwargs.get("feedback_action") != "redraw"))):
            return self._reject(node, "请确认要保留的上一张图片，本次未生图。", kwargs)
        if "subject" in kwargs and (not isinstance(subject, str) or subject not in IMAGE_SUBJECTS):
            return self._reject(node, "生图主体无效，本次未生图。", kwargs)
        if self.feedback_only and kwargs.get("feedback_action") not in ("record", "confirm"):
            return self._reject(node, "当前只能记录已发图片的问题或确认修正，本次未出图。", kwargs)
        if kwargs.get("material_choice") == "previous" and kwargs.get("feedback_action") == "redraw":
            strict = True
        if "feedback_action" in kwargs or "feedback_image_id" in kwargs:
            if (kwargs.get("feedback_action") not in ("record", "redraw", "confirm")
                    or kwargs.get("promise_id") is not None or kwargs.get("followup_id") is not None
                    or kwargs.get("use_reference", False) or node.get_extra("cron_job")):
                return self._reject(node, "图片反馈参数不匹配，本次未生图。", kwargs)
            return await self.service.apply_feedback(
                node, kwargs["feedback_action"], kwargs.get("feedback_image_id"),
                kwargs.get("prompt"), subject, strict=strict)
        pid = kwargs.get("promise_id")
        if pid is not None:
            if (not isinstance(pid, str) or not 1 <= len(pid) <= 128
                    or kwargs.get("followup_id") is not None
                    or node.get_extra("cron_job")):
                return self._reject(node, "原图片事项参数无效；暂停项先按原规则恢复，不要绕过。", kwargs)
        cached = node.get_extra("_livinghello_image_job")
        if cached and cached.get("promise_id") != pid:
            return self._reject(node, "本轮已有另一张图片决定；这次事项未执行，不要声称已完成。", kwargs)
        if kwargs.get("followup_id") is not None:
            if node.get_extra("cron_job"):
                return self._reject(node, "该待办需要用户新一轮调整文生图需求，不能用定时任务强行恢复。", kwargs)
            asset = ""
            if kwargs.get("use_reference", False):
                refs = self.service.references(node)
                if not refs:
                    return self._reject(node, "图生图需要本次消息或引用中的图片，请用户补充图片。", kwargs)
                try:
                    reference = await self.service._reference_data(refs[0], self.service.values)
                except Exception:
                    return self._reject(node, "指定的素材没能读取；请用户重新发或引用该图。", kwargs)
                key = hashlib.sha256(
                    ("followup|" + str(getattr(node, "unified_msg_origin", "")) + "|"
                     + str(getattr(getattr(node, "message_obj", None), "message_id", "")) + "|"
                     + str(kwargs.get("prompt") or "")).encode()).hexdigest()
                asset = self.service.save_reference_asset(key, reference)
                if not asset:
                    return self._reject(node, "参考图暂存失败，请稍后再试。", kwargs)
            try:
                from ..integrations.guard_livingemotion import image_followup
            except ImportError:
                from integrations.guard_livingemotion import image_followup
            node.set_extra("_livinghello_followup_closed", True)
            receipt = await image_followup(
                self.service.context, node, getattr(self.service.plugin, "config", None),
                promise_id=kwargs["followup_id"], prompt=kwargs.get("prompt"),
                reference_asset=asset or None, followup_action=kwargs.get("followup_action"))
            # 门面超时也可能已经落库，禁止在同一轮重新领取或改走独立生图。
            if receipt and receipt.get("status") == "resumed":
                # 已排期：模型本轮自己写的承接语（draft.reply）优先；只有没写时才用回退句，
                # 不再用系统口吻的固定回执顶掉主模型的自然回复。
                node.set_extra("_livinghello_image_receipt_soft", True)
                node.set_extra("_livinghello_image_receipt_text", "好，我这就去拍，等下发你。")
                return "已恢复原待办，已排期但尚未出图，不要重复生图或新建承诺。"
            detail = (receipt or {}).get("detail") or (receipt or {}).get("reason")
            public = {
                "ambiguous_image_adjustment": "你指的是哪张照片？我先确认一下，这次还没重拍。",
                "result_unknown": "上次的结果还没确认，我先不重复拍。",
                "policy_rejected": "这张受安全限制，不能按原样重拍。",
                "reference_missing": "原来的参考图找不到了，可以再发我一次吗？",
                "restore_used": "这张已经按原样重试过一次了，这次没再拍。",
                "user_adjustment_required": "这次还没重拍。要按原来的画面再试一次吗？",
                "adjustment_required": "这次还没重拍。你想按原来的画面再试，还是改一下？",
                "duplicate_event": "这条消息已经处理过了，我没再重复拍。",
                "status_only": "这张还暂停着，这次没有重新拍。要按原来的画面再试吗？",
            }.get(detail, "我还没确认这张有没有重新排上，先不重复拍。")
            node.set_extra("_livinghello_image_receipt_text", public)
            hint = {
                "status_only": "只查状态，未重拍。",
                "ambiguous_image_adjustment": "请确认用户指的是哪张图，无需更改画面。",
                "result_unknown": "上次生成或发送结果未知，须先核对，不能强行重拍。",
                "policy_rejected": "原请求受安全限制，不能重试。",
                "reference_missing": "缺少原参考图，请用户补发或引用。",
                "restore_used": "这张已按原画面重试过一次，不能再次原样重拍。",
                "user_adjustment_required": "未确认用户的重试或修改意愿，不自行更改画面。",
                "adjustment_required": "该项当前不能原样恢复，先确认状态和用户需求。",
                "duplicate_event": "同一条消息已经处理，请等待原任务。",
            }.get(detail, "恢复状态未确认，先核对原任务。")
            return "原待办没有恢复成功的回执。" + hint + "不要重复调用或另建任务。"
        if subject == "previous" and not (cached or pid or node.get_extra("cron_job") or kwargs.get("use_reference")):
            result = await self.service.apply_feedback(node, "continue", None, kwargs.get("prompt"), subject, strict=strict)
            if kwargs.get("material_choice") == "previous" and result.startswith("请确认你说的是哪张"):
                self.service.material_choices.unreadable(node, kwargs.get("prompt"), subject)
                return "没找到唯一可用的上次成图，请用户引用目标图。已保留本次修改要求。"
            return result
        if subject == "previous":
            subject = self.service.previous_image_subject(node)
            if subject is None and node.get_extra(RECOVERED) is not None:
                # 引用的就是那张图：是本插件发过的成图则主体仍是 LH 出镜，否则是其他主体。
                subject = "livinghello" if self.service.receipt_path(node) else "other"
            if subject is None:
                return self._reject(node, "没能确认上一张的主体，本次未生图。若用户是在让你自己出镜（你/宝贝/你穿什么），请改用 subject=livinghello 重新调用一次；其他情况自然确认要画谁，不要承诺。", kwargs)
        if cached and cached.get("subject") != subject:
            return self._reject(node, "本轮已有一张图片决定；新主体未执行，不要声称已完成。", kwargs)
        if not cached and not node.get_extra("_livinghello_pending_image"):
            from .continuation import KEY
            node.set_extra(KEY, None)
            node.set_extra("_livinghello_image_feedback", None)
        node.set_extra("_livinghello_requested_promise", pid)
        node.set_extra(IMAGE_SUBJECT, subject)
        if node.get_extra("cron_job"):
            # 定时主代理没有普通回复发送阶段，不能把图片挂着等 after-sent。
            if kwargs.get("use_reference", False):
                # 定时任务同样可能由主模型顺手填 use_reference；忽略该开关按文生图执行。
                kwargs["use_reference"] = False
            result = await self.service.plugin.execute_deferred_image(node, kwargs.get("prompt"))
            if result.get("status") == "sent":
                detail = str(result.get("revised") or "")
                return "这张照片已经拍好并发到当前会话。" + (f"实际画面：{detail}。" if detail else "")
            # 未拍成时把原因交给主模型，并要求它用生活化的话说明，而不是沉默或声称已拍。
            failure = result.get("failure") if isinstance(result.get("failure"), dict) else {}
            why = str(result.get("reason") or failure.get("reason_code") or failure.get("kind")
                      or result.get("status") or "unknown")
            if result.get("status") == "unknown" and why in ("already_attempted", "claim_failed"):
                # 同一轮已经调用过，结果未确认：不能再说“没拍出来”，也不能诱导再拍一次。
                return ("这次调用没有重复拍：同一轮定时任务已经调用过一次照片，结果尚未确认"
                        "（原因代码：" + why + "）。不要再次调用生图工具；"
                        "不要说已经拍了或已经发出去，也不要说一定没拍。")
            try:
                self.service.plugin.logger.warning(
                    "[LH-img] 定时拍照未发出 status=%s reason=%s", result.get("status"), why)
            except Exception:
                pass
            return ("这张照片这次没拍出来，也没有发出（原因代码：" + why + "）。"
                    "不要再次调用生图工具，不要说已经拍了或已经发出去；"
                    "如需告知对方，用 send_message_to_user 用一句符合当下状态的话说明今天这张没拍成。")
        return await self.service.generate(node, kwargs.get("prompt"), kwargs.get("use_reference", False))
