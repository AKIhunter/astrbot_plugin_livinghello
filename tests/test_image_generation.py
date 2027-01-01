"""独立生图的配置/共享额度/重复与取消，以及本地HTTP协议回归。"""
import asyncio
import gc
import base64
import importlib.util
import json
import logging
from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

from astrbot.api.message_components import Image, Plain
from main import Main
from images.guard_image_failure import ImageRequestError, http_failure
from images.guard_image_settings import (DEFAULTS, MAX_PROMPT_CHARS,
                                         ImageQuotaError, ImageSettings, MAX_IMAGE_BYTES)
from images.guard_promise_image import REPAIR_INSTRUCTION
from images.guard_image_prompt import prompt_fingerprint
from images.guard_image_text import PromptTextUnavailable
from reply.guard_native_reply import NativeReplyError

TEST_CARD = "人物外貌：黑色短发、绿色眼睛，常穿白衬衫。"


class Event:
    unified_msg_origin="test:group:one"
    def __init__(self,mid="message-one",images=None):
        self.message_obj=SimpleNamespace(message_id=mid)
        self.extra={}
        self.images=images or []
        self.send=AsyncMock(return_value=True)
    def get_extra(self,key,default=None):return self.extra.get(key,default)
    def set_extra(self,key,value):self.extra[key]=value
    def get_sender_id(self):return "user-one"
    def get_messages(self):return self.images
    def chain_result(self,chain):return SimpleNamespace(chain=chain)
    def get_result(self):return self.result


class ImageGenerationTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.folder=TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        self.addCleanup(gc.collect)  # Windows 释放 SQLite 文件句柄
        self.native=SimpleNamespace(provider_config=dict(id="native-image",type="openai",
            api_base="https://example.invalid/v1",key=["secret-marker"]),
            get_model=lambda:"image-one")
        self.router=SimpleNamespace(provider_config=dict(id="router",type="multi_api_router"),
            upstreams=[SimpleNamespace(client=self.native,slot=2,name="绘图上游")])
        self.context=SimpleNamespace(get_all_providers=lambda:[self.native,self.router],
                                     get_registered_star=lambda _:self.fail("不得依赖BiliBot"))
        self.plugin=SimpleNamespace(context=self.context,data_dir=Path(self.folder.name),
            _delivery=lambda:SimpleNamespace(recalled=lambda e:False),
            _judged_event=lambda e:False,_gate_mode=lambda:"enforce")
        self.service=ImageSettings(self.plugin)
        self.service.ensure_tool=lambda:object()
        self.service.values.update(enabled=True,provider_id="native-image",daily_limit=2)
        self.output=Path(self.folder.name)/"generated.png"
        self.output.write_bytes(b"\x89PNG\r\n\x1a\n"+b"test-image")
        self.service._request=AsyncMock(return_value=(self.output, "一只橙色猫"))
        self.plugin._image_generation=lambda:self.service
        self.plugin.logger=logging.getLogger("livinghello-image-offline")

    async def deliver(self, event):
        event.result=event.chain_result([Plain("文字已发")])
        await Main.deliver_pending_image(self.plugin, event)

    async def test_deferred_contract_generates_without_sending_or_pending_leak(self):
        self.plugin.get_deferred_image_contract = lambda: Main.get_deferred_image_contract(self.plugin)
        event = Event(mid="promise:fixed-id")
        result = await Main.generate_deferred_image(self.plugin, event, "橙色猫的自拍")
        self.assertEqual(result["status"], "generated")
        self.assertEqual(result["path"], str(self.output))
        self.assertEqual(result["revised"], "一只橙色猫")
        self.assertIsNone(event.get_extra("_livinghello_pending_image"))
        event.send.assert_not_awaited()
        Main.complete_deferred_image(self.plugin, result["request_id"], "sent")
        self.assertEqual(self.service.used(), 0)
        with self.service._connect() as db:
            self.assertEqual(db.execute("SELECT status FROM calls").fetchone()[0], "sent")

    async def test_deferred_disabled_does_not_request_image(self):
        self.plugin.get_deferred_image_contract = lambda: Main.get_deferred_image_contract(self.plugin)
        self.service.values["enabled"] = False
        result = await Main.generate_deferred_image(self.plugin, Event(), "猫")
        self.assertEqual(result, {"status": "unavailable"})
        self.service._request.assert_not_awaited()

    async def test_deferred_timeout_never_claims_delivery(self):
        self.plugin.get_deferred_image_contract = lambda: Main.get_deferred_image_contract(self.plugin)
        self.service._request.side_effect = TimeoutError()
        event = Event()
        event.set_extra("livingemotion:promise_id", "deferred-timeout")
        result = await Main.generate_deferred_image(self.plugin, event, "猫")
        self.assertEqual(result["status"], "unknown")
        self.assertEqual(result["failure"]["kind"], "result_unknown")
        self.assertEqual(result["failure"]["failure_class"], "result_unknown")
        self.assertEqual(result["failure"]["exception_type"], "TimeoutError")
        self.assertTrue(result["failure"]["requested"])
        self.service._request.assert_awaited_once()

    async def test_deferred_fixed_id_keeps_paid_call_idempotent(self):
        self.plugin.get_deferred_image_contract = lambda: Main.get_deferred_image_contract(self.plugin)
        first = await Main.generate_deferred_image(self.plugin, Event(mid="promise:fixed"), "猫")
        second = await Main.generate_deferred_image(self.plugin, Event(mid="promise:fixed"), "猫")
        self.assertEqual(first["status"], "generated")
        self.assertEqual(second["status"], "unknown")
        self.assertEqual(second["reason"], "duplicate_image_call")
        self.service._request.assert_awaited_once()

    async def test_deferred_permission_denial_has_unrequested_receipt(self):
        self.deferred_plugin()
        for reason in ("relationship_unavailable", "action_policy_unavailable"):
            with self.subTest(reason=reason), patch(
                    "images.guard_image_settings.image_permission",
                    new=AsyncMock(return_value={"allowed": False, "reason": reason})):
                result = await Main.generate_deferred_image(self.plugin, Event(mid=reason), "猫")
                self.assertEqual(result["status"], "failed")
                self.assertEqual(result["failure"]["reason_code"], reason)
                self.assertFalse(result["failure"]["requested"])
                self.assertEqual(result["failure"]["kind"], "provider_error")
        self.service._request.assert_not_awaited()

    async def test_deferred_invalid_and_blocked_requests_have_diagnostics(self):
        self.deferred_plugin()
        event = Event()
        invalid = await Main.generate_deferred_image(self.plugin, event, "")
        self.assertEqual(invalid["failure"]["reason_code"], "invalid_parameters")
        event.set_extra("_livinghello_delivery_blocked", "delivery_blocked")
        blocked = await Main.generate_deferred_image(self.plugin, event, "猫")
        self.assertEqual(blocked["failure"]["reason_code"], "delivery_blocked")
        self.assertFalse(blocked["failure"]["requested"])
        self.service._request.assert_not_awaited()

    def deferred_plugin(self):
        self.plugin.get_deferred_image_contract = lambda: Main.get_deferred_image_contract(self.plugin)
        self.plugin.generate_deferred_image = lambda event, prompt, **kwargs: Main.generate_deferred_image(
            self.plugin, event, prompt, **kwargs)
        self.plugin.complete_deferred_image = lambda rid, status: Main.complete_deferred_image(
            self.plugin, rid, status)
        self.plugin.execute_deferred_image = lambda event, prompt: Main.execute_deferred_image(
            self.plugin, event, prompt)
        self.plugin.deliver_deferred_image = lambda event, artifact, **kwargs: Main.deliver_deferred_image(
            self.plugin, event, artifact, **kwargs)
        self.context.send_message = AsyncMock(return_value=True)

    def promise_image_plugin(self):
        self.deferred_plugin()
        self.plugin.generate_promise_image = lambda *args, **kwargs: Main.generate_promise_image(
            self.plugin, *args, **kwargs)
        self.plugin.get_promise_image_receipt = lambda *args: Main.get_promise_image_receipt(
            self.plugin, *args)

    def promise_event(self):
        event = Event("promise:fixed:0")
        event.set_extra("livingemotion:promise_id", "fixed")
        event.set_extra("livingemotion:context", {"bot_id": "bot", "persona_id": "persona"})
        return event

    async def generate_promise(self, event, model, *, retry_budget=2, authorize=None,
                               resume=None, checkpoint=None, attempt=0):
        self.promise_image_plugin()
        async def complete(_event, _key, instruction, data, **_):
            return await model("repair" if instruction == REPAIR_INSTRUCTION else "draft", instruction, data)
        self.plugin._image_generation().prompt_text.complete = complete
        return await self.plugin.generate_promise_image(
            event, {"promise_id": "fixed", "attempt": attempt, "retry_budget": retry_budget,
                    "description": "蓝衣猫自拍", "detail": "", "context": "", "persona": ""},
            resume=resume or {}, authorize=authorize or AsyncMock(return_value=True),
            checkpoint=checkpoint or AsyncMock(return_value=True))

    async def test_restart_in_same_batch_preserves_request_and_rewrite_slots(self):
        self.service.values.update(prompt_guard_retry_limit=2)
        self.service._request.side_effect = ImageRequestError(400, "content_rejected")
        model = AsyncMock(side_effect=[
            '{"changes_scene":false,"substitutions":[{"from":"blouse","to":"shirt"}]}',
            '{"changes_scene":false,"substitutions":[{"from":"shirt","to":"top"}]}',
        ])
        saved = {}

        async def interrupt(phase, state):
            if phase == "retry_ready" and state.get("kind") == "content_rejected":
                saved.update(json.loads(json.dumps(state)))
                return False
            return True

        await self.generate_promise(self.promise_event(), model, attempt=1, checkpoint=interrupt,
                                    resume={"kind": "content_rejected", "prompt": "blue blouse"})
        self.assertEqual(saved["batch_progress"]["used"], 1)
        result = await self.generate_promise(self.promise_event(), model, attempt=1, resume=saved)
        self.assertEqual(result["status"], "exhausted")
        self.assertEqual(result["failure"]["prompt_retry_count"], 2)
        self.assertEqual(result["failure"]["batch_progress"]["used"], 2)
        self.assertEqual(self.service._request.await_count, 2)
        self.assertEqual(model.await_count, 2)
        again = await self.generate_promise(self.promise_event(), model, attempt=1, resume=result["failure"])
        self.assertEqual(again["status"], "exhausted")
        self.assertEqual(self.service._request.await_count, 2)
        self.assertEqual(model.await_count, 2)

    async def test_promise_only_retries_with_different_effective_prompt(self):
        self.service._request.side_effect = [ImageRequestError(400, "content_rejected"),
                                             (self.output, "")]
        model = AsyncMock(side_effect=[
            "cat in a blue blouse",
            '{"changes_scene":false,"substitutions":[{"from":"blouse","to":"shirt"}]}',
        ])
        event = self.promise_event()
        outcome = await self.generate_promise(event, model)
        self.assertEqual(outcome["status"], "generated")
        self.assertEqual(outcome["artifact"]["effective_prompt"], "cat in a blue shirt")
        self.assertEqual(outcome["artifact"]["prompt_retry_count"], 1)
        self.assertEqual(self.service._request.await_count, 2)
        self.assertEqual([call.args[0] for call in model.await_args_list], ["draft", "repair"])
        self.assertEqual(event.message_obj.message_id, "promise:fixed:0")
        self.context.send_message.assert_not_awaited()

    async def test_promise_can_simplify_unrequested_lighting_without_losing_card(self):
        from images.guard_image_settings import IMAGE_EVENT

        prompts = []

        async def request(*_):
            prompts.append(IMAGE_EVENT.get().get_extra("_livinghello_prompt_guard")["styled_prompt"])
            if len(prompts) == 1:
                raise ImageRequestError(400, "content_rejected")
            return self.output, ""

        self.service.values.update(character_card=TEST_CARD, style_prompt="")
        self.service._request.side_effect = request
        model = AsyncMock(side_effect=[
            "蓝衣自拍，窗边站立，全身入画，珍珠般的散射光",
            '{"changes_scene":false,"substitutions":[{"from":"珍珠般的散射光","to":"柔和自然光"}]}',
        ])
        outcome = await self.generate_promise(self.promise_event(), model)
        self.assertEqual(outcome["status"], "generated")
        self.assertEqual(prompts, [
            TEST_CARD + "\n蓝衣自拍，窗边站立，全身入画，珍珠般的散射光",
            TEST_CARD + "\n蓝衣自拍，窗边站立，全身入画，柔和自然光",
        ])
        self.assertEqual(model.await_args_list[1].args[2]["user_intent"]["description"], "蓝衣猫自拍")

    async def test_promise_candidate_that_maps_back_to_refused_prompt_never_requests(self):
        self.service.values["prompt_guard_retry_limit"] = 1
        self.service._request.side_effect = ImageRequestError(400, "content_rejected")
        model = AsyncMock(side_effect=[
            "cat in a coat with a collar",
            '{"changes_scene":false,"substitutions":[{"from":"collar","to":"neckline"}]}',
        ])
        outcome = await self.generate_promise(self.promise_event(), model, retry_budget=1)
        self.assertEqual(outcome["status"], "exhausted")
        self.assertTrue(outcome["failure"]["exhausted"])
        self.assertEqual(outcome["failure"]["prompt_retry_count"], 1)
        self.service._request.assert_awaited_once()

    async def test_promise_prompt_text_failure_on_redraft_pauses(self):
        # 改词模型结果未知时先停，不继续发起付费调用。
        model = AsyncMock(side_effect=[
            PromptTextUnavailable("prompt_text_result_unknown"),
            PromptTextUnavailable("prompt_text_result_unknown"),
        ])
        outcome = await self.generate_promise(
            self.promise_event(), model, retry_budget=2,
            resume={"kind": "content_rejected", "prompt": "cat",
                    "original_prompt": "cat", "use_reference": False})
        self.assertEqual(outcome["status"], "waiting")
        self.assertEqual(outcome["failure"]["reason_code"], "prompt_text_result_unknown")
        self.assertEqual(outcome["failure"]["kind"], "prompt_adjustment_required")
        self.assertEqual(model.await_count, 1)

    async def test_promise_waited_prompt_text_reason_is_retried_after_recovery(self):
        # 上一次因改词模型不可用停在等待（reason_code=prompt_text_*）的记录，
        # 重排后必须重新尝试；模型恢复返回有效替换即正常出图。
        self.service.values["prompt_guard_retry_limit"] = 2
        model = AsyncMock(side_effect=[
            '{"changes_scene":false,"substitutions":[{"from":"coat","to":"jacket"}]}',
        ])
        outcome = await self.generate_promise(
            self.promise_event(), model, retry_budget=2,
            resume={"kind": "content_rejected", "prompt": "cat in a coat",
                    "original_prompt": "cat in a coat", "use_reference": False,
                    "reason_code": "prompt_text_unavailable", "prompt_retry_count": 0})
        self.assertEqual(outcome["status"], "generated")
        self.assertEqual(outcome["artifact"]["effective_prompt"], "cat in a jacket")
        self.assertEqual(model.await_count, 1)

    async def test_promise_waited_prompt_text_draft_failure_is_retried(self):
        # 起稿阶段等待（kind=prompt_adjustment_required）同样不再被永久拦截。
        model = AsyncMock(side_effect=[
            '{"changes_scene":false,"substitutions":[{"from":"coat","to":"jacket"}]}',
        ])
        outcome = await self.generate_promise(
            self.promise_event(), model, retry_budget=2,
            resume={"kind": "prompt_adjustment_required", "prompt": "cat in a coat",
                    "original_prompt": "cat in a coat", "use_reference": False,
                    "reason_code": "prompt_text_result_unknown", "prompt_retry_count": 0})
        self.assertEqual(outcome["status"], "generated")
        self.assertEqual(outcome["artifact"]["effective_prompt"], "cat in a jacket")
        self.assertEqual(model.await_count, 1)

    async def test_promise_waited_prompt_text_still_unavailable_not_counted(self):
        # 模型仍不可用时继续等待，不消耗改词次数、不发起生图请求。
        model = AsyncMock(side_effect=[
            PromptTextUnavailable("prompt_text_unavailable"),
        ])
        outcome = await self.generate_promise(
            self.promise_event(), model, retry_budget=2,
            resume={"kind": "content_rejected", "prompt": "cat in a coat",
                    "original_prompt": "cat in a coat", "use_reference": False,
                    "reason_code": "prompt_text_unavailable", "prompt_retry_count": 0})
        self.assertEqual(outcome["status"], "waiting")
        self.assertEqual(outcome["failure"]["reason_code"], "prompt_text_unavailable")
        self.assertEqual(outcome["failure"]["prompt_retry_count"], 0)
        self.assertEqual(model.await_count, 1)
        self.service._request.assert_not_awaited()

    async def test_promise_refusal_draft_is_not_sent_to_image_model(self):
        refusal = ("抱歉，我不能按这个要求写画面描述，因为其中包含性暗示和情趣化的表达。"
                   "如果你需要，我可以改成中性、非性化的足部展示构图。")
        model = AsyncMock(return_value=refusal)
        outcome = await self.generate_promise(self.promise_event(), model, retry_budget=2)
        self.assertEqual(outcome["status"], "waiting")
        self.assertEqual(outcome["failure"]["kind"], "prompt_adjustment_required")
        self.assertEqual(outcome["failure"]["reason_code"], "prompt_text_invalid_draft")
        self.service._request.assert_not_awaited()

    async def test_promise_new_adjustment_round_resets_prompt_budget(self):
        self.service._request.side_effect = [ImageRequestError(400, "content_rejected"),
                                             (self.output, "")]
        model = AsyncMock(side_effect=[
            '{"changes_scene":false,"substitutions":[{"from":"blouse","to":"shirt"}]}',
        ])
        resume = {"kind": "adjusted_request", "prompt": "cat in a blue blouse",
                  "original_prompt": "cat in a blue blouse", "use_reference": False,
                  "prompt_retry_count": 2, "adjustment_round": 1}
        outcome = await self.generate_promise(
            self.promise_event(), model, retry_budget=2, resume=resume)
        self.assertEqual(outcome["status"], "generated")
        self.assertEqual(outcome["artifact"]["prompt_retry_count"], 1)

    async def test_tool_allows_reference_with_promise_binding_and_followup(self):
        from images.guard_image_tool import GenerateImageTool
        self.plugin.config = {"coupling_livingemotion_enabled": False}
        self.plugin._livinghello_detached_enabled = True
        tool = GenerateImageTool(service=self.service)
        ref = Path(self.folder.name) / "ref.png"
        ref.write_bytes(b"\x89PNG\r\n\x1a\n" + b"reference")
        event = Event(images=[Image(file=str(ref))])
        event.set_extra("_livinghello_requested_promise", "promise-1")
        reply = await tool.call(event, prompt="按这张拍", subject="livinghello",
                                use_reference=True, promise_id="promise-1")
        self.assertNotIn("原图片事项参数无效", reply)
        job = event.get_extra("_livinghello_image_job")
        self.assertEqual((job["use_reference"], job["promise_id"]), (True, "promise-1"))

        from unittest.mock import patch
        follow = AsyncMock(return_value={"status": "resumed"})
        follow_event = Event(mid="follow-event", images=[Image(file=str(ref))])
        with patch("integrations.guard_livingemotion.image_followup", follow):
            result = await tool.call(follow_event, prompt="按这张改成卧室", subject="livinghello",
                                     use_reference=True, followup_id="promise-2")
        self.assertIn("恢复原待办", result)
        args, kwargs = follow.await_args
        asset = kwargs.get("reference_asset")
        self.assertRegex(asset or "", r"^[0-9a-f]{64}$")
        stored = Path(self.folder.name) / "reference_images" / (asset + ".img")
        self.assertEqual(stored.read_bytes(), ref.read_bytes())
        self.assertEqual((kwargs["promise_id"], kwargs["prompt"]),
                         ("promise-2", "按这张改成卧室"))

    async def test_tool_allows_reference_with_promise_binding_and_followup(self):
        from images.guard_image_tool import GenerateImageTool
        self.plugin.config = {"coupling_livingemotion_enabled": False}
        self.plugin._livinghello_detached_enabled = True
        tool = GenerateImageTool(service=self.service)
        ref = Path(self.folder.name) / "ref.png"
        ref.write_bytes(b"\x89PNG\r\n\x1a\n" + b"reference")
        event = Event(images=[Image(file=str(ref))])
        event.set_extra("_livinghello_requested_promise", "promise-1")
        reply = await tool.call(event, prompt="按这张拍", subject="livinghello",
                                use_reference=True, promise_id="promise-1")
        self.assertNotIn("原图片事项参数无效", reply)
        job = event.get_extra("_livinghello_image_job")
        self.assertEqual((job["use_reference"], job["promise_id"]), (True, "promise-1"))

        from unittest.mock import patch
        follow = AsyncMock(return_value={"status": "resumed"})
        follow_event = Event(mid="follow-event", images=[Image(file=str(ref))])
        with patch("integrations.guard_livingemotion.image_followup", follow):
            result = await tool.call(follow_event, prompt="按这张改成卧室", subject="livinghello",
                                     use_reference=True, followup_id="promise-2")
        self.assertIn("恢复原待办", result)
        args, kwargs = follow.await_args
        asset = kwargs.get("reference_asset")
        self.assertRegex(asset or "", r"^[0-9a-f]{64}$")
        stored = Path(self.folder.name) / "reference_images" / (asset + ".img")
        self.assertEqual(stored.read_bytes(), ref.read_bytes())
        self.assertEqual((kwargs["promise_id"], kwargs["prompt"]),
                         ("promise-2", "按这张改成卧室"))

    async def test_tool_followup_without_prompt_still_resumes(self):
        """主模型追问进度没填 prompt 时，工具仍要把 none 交给 LE 按原画面恢复。"""
        from images.guard_image_tool import GenerateImageTool
        self.plugin.config = {"coupling_livingemotion_enabled": False}
        self.plugin._livinghello_detached_enabled = True
        tool = GenerateImageTool(service=self.service)
        params = tool.parameters["properties"]
        self.assertIn("prompt 必须留空", params["followup_id"]["description"])
        self.assertIn("不要要求用户重新描述", params["followup_id"]["description"])

        follow = AsyncMock(return_value={"status": "resumed"})
        event = Event(mid="follow-blank", images=[])
        with patch("integrations.guard_livingemotion.image_followup", follow):
            result = await tool.call(event, subject="livinghello",
                                     material_choice="existing", followup_id="promise-2")
        self.assertIn("恢复原待办", result)
        _, kwargs = follow.await_args
        self.assertEqual((kwargs["promise_id"], kwargs["prompt"]), ("promise-2", None))
        self.assertIsNone(kwargs.get("reference_asset"))

        # LE 拒绝时保留原来的告知，不谎称已恢复。
        follow_denied = AsyncMock(return_value=None)
        with patch("integrations.guard_livingemotion.image_followup", follow_denied):
            denied = await tool.call(Event(mid="follow-denied"),
                                     subject="livinghello", material_choice="existing",
                                     prompt="", followup_id="promise-2")
        self.assertIn("原待办没有恢复", denied)

    async def test_followup_distinguishes_ambiguity_and_unknown(self):
        from images.guard_image_tool import GenerateImageTool
        tool = GenerateImageTool(service=self.service)
        for receipt, hint in [
            ({"status": "rejected", "reason": "ambiguous_image_adjustment"}, "哪张图"),
            ({"status": "rejected", "detail": "result_unknown"}, "须先核对"),
            ({"status": "rejected", "detail": "reference_missing"}, "补发"),
        ]:
            with patch("integrations.guard_livingemotion.image_followup",
                       AsyncMock(return_value=receipt)):
                reply = await tool.call(Event(mid="ask", images=[]), subject="livinghello",
                                        material_choice="existing", followup_id="p")
            self.assertIn(hint, reply)
            self.assertNotIn("已恢复原待办", reply)

    async def test_promise_resume_accepts_failed_receipt_with_changed_scope(self):
        from images import continuation as cont
        event = self.promise_event()
        self.service.save_receipt(event, dict(request_id="rid-scope", prompt="猫",
                                               use_reference=False, promise_id="fixed"), "failed")
        other = self.promise_event()
        other.set_extra("livingemotion:context", {"bot_id": "bot", "persona_id": "other-persona"})
        self.assertTrue(cont.restore(self.service, other, "rid-scope"))
        wrong = self.promise_event()
        wrong.set_extra("livingemotion:promise_id", "other-promise")
        wrong.set_extra("livingemotion:context", {"bot_id": "bot", "persona_id": "other-persona"})
        self.assertFalse(cont.restore(self.service, wrong, "rid-scope"))

    async def test_accepted_handoff_survives_only_persona_revision_change(self):
        from images import continuation as cont
        event = self.promise_event()
        ctx = event.get_extra("livingemotion:context")
        ctx.update(persona_revision="before", account_id=event.get_sender_id(), scene_id="one")
        data = dict(request_id="first", handoff_promise_id="fixed", handoff_state="accepted",
                    session=event.unified_msg_origin, sender_id=event.get_sender_id(),
                    livingemotion_context=ctx, use_reference=True)
        self.service.save_receipt(event, data, "failed")
        other = self.promise_event()
        self.assertFalse(cont.restore(self.service, other, "absent", require_receipt=True))
        for patch_ctx in ({}, {"bot_id": "other"}, {"account_id": "other"},
                          {"persona_id": "other"}, {"scene_id": "other"}):
            other.set_extra("livingemotion:context", {**ctx, "persona_revision": "after", **patch_ctx})
            self.assertEqual(cont.restore(self.service, other, "first"), not patch_ctx)
        other.set_extra("livingemotion:context", {**ctx, "persona_revision": "after"})
        other.unified_msg_origin = "test:group:two"
        self.assertFalse(cont.restore(self.service, other, "first"))
        other.unified_msg_origin = event.unified_msg_origin
        other.set_extra("livingemotion:promise_id", "unrelated")
        self.assertFalse(cont.restore(self.service, other, "first"))
        other.set_extra("livingemotion:promise_id", "fixed")
        for status in ("sent", "unknown", "generating"):
            self.service.save_receipt(event, {**data, "request_id": status}, status)
            self.assertFalse(cont.restore(self.service, other, status))

    async def test_promise_resume_continues_with_prior_rewrite_context(self):
        # LE 重排/失败交接的恢复态不清空上下文：不重新起稿，继续从最后被拒描述改词，
        # 改词模型能看到上一轮已试过的替换记录。
        from images.guard_image_settings import IMAGE_EVENT
        sent = []

        async def request(*_):
            sent.append(IMAGE_EVENT.get().get_extra("_livinghello_prompt_guard")["prompt"])
            if len(sent) == 1:
                raise ImageRequestError(400, "content_rejected")
            return self.output, ""

        self.service._request.side_effect = request
        model = AsyncMock(side_effect=[
            '{"changes_scene":false,"substitutions":[{"from":"blouse","to":"shirt"}]}',
            '{"changes_scene":false,"substitutions":[{"from":"shirt","to":"top"}]}',
        ])
        prior = [{"attempt": 3, "outcome": "rejected", "reason": "画面要点不一致",
                  "substitutions": [{"from": "cat", "to": "kitty"}]}]
        resume = {"kind": "content_rejected", "prompt": "cat in a blue blouse",
                  "attempted_prompt": "cat in a blue blouse",
                  "original_prompt": "cat in a blue blouse", "use_reference": False,
                  "prompt_retry_count": 5, "adjustment_round": 1,
                  "rejected_prompts": [prompt_fingerprint("cat in a blue blouse")],
                  "repair_history": prior}
        outcome = await self.generate_promise(
            self.promise_event(), model, retry_budget=2, resume=resume)
        self.assertEqual(outcome["status"], "generated")
        self.assertEqual([call.args[0] for call in model.await_args_list], ["repair", "repair"])
        first = model.await_args_list[0].args[2]
        self.assertEqual(first["previous_proposals"], prior)
        second = model.await_args_list[1].args[2]
        self.assertEqual(len(second["previous_proposals"]), 2)
        self.assertEqual(second["previous_proposals"][0]["substitutions"][0]["to"], "kitty")
        self.assertEqual(second["previous_proposals"][1]["substitutions"][0]["to"], "shirt")
        self.assertEqual(sent, ["cat in a blue shirt", "cat in a blue top"])
        self.assertEqual(outcome["artifact"]["prompt_retry_count"], 2)

    async def test_promise_reference_resume_restores_asset_and_keeps_context(self):
        key = "a" * 32
        png = b"\x89PNG\r\n\x1a\n" + b"reference"
        self.assertEqual(self.service.save_reference_asset(key, (png, "image/png")), key)
        self.assertEqual(self.service.load_reference_asset(key), (png, "image/png"))
        sent = []

        async def request(*_):
            sent.append(1)
            if len(sent) == 1:
                raise ImageRequestError(400, "content_rejected")
            return self.output, ""

        self.service._request.side_effect = request
        model = AsyncMock(side_effect=[
            '{"changes_scene":false,"substitutions":[{"from":"blouse","to":"shirt"}]}',
            '{"changes_scene":false,"substitutions":[{"from":"shirt","to":"top"}]}',
        ])
        prior = [{"attempt": 1, "outcome": "applied",
                  "substitutions": [{"from": "coat", "to": "jacket"}]}]
        resume = {"kind": "content_rejected", "prompt": "cat in a blue blouse",
                  "attempted_prompt": "cat in a blue blouse",
                  "original_prompt": "cat in a blue blouse", "use_reference": True,
                  "reference_asset": key, "prompt_retry_count": 5, "adjustment_round": 1,
                  "rejected_prompts": [prompt_fingerprint("cat in a blue blouse")],
                  "repair_history": prior}
        outcome = await self.generate_promise(
            self.promise_event(), model, retry_budget=2, resume=resume)
        self.assertEqual(outcome["status"], "generated")
        self.assertEqual([call.args[0] for call in model.await_args_list], ["repair", "repair"])
        for call in self.service._request.await_args_list:
            self.assertEqual(call.args[3], (png, "image/png"))
        self.assertIsNone(self.service.load_reference_asset(key))

    async def test_promise_reference_exhausted_keeps_flag_asset_and_history(self):
        key = "b" * 32
        png = b"\x89PNG\r\n\x1a\n" + b"reference"
        self.assertEqual(self.service.save_reference_asset(key, (png, "image/png")), key)
        self.service.values["prompt_guard_retry_limit"] = 1
        self.service._request.side_effect = ImageRequestError(400, "content_rejected")
        model = AsyncMock(return_value=(
            '{"changes_scene":false,"substitutions":[{"from":"blouse","to":"shirt"}]}'))
        prior = [{"attempt": 1, "outcome": "applied",
                  "substitutions": [{"from": "coat", "to": "jacket"}]}]
        resume = {"kind": "content_rejected", "prompt": "cat in a blue blouse",
                  "attempted_prompt": "cat in a blue blouse",
                  "original_prompt": "cat in a blue blouse", "use_reference": True,
                  "reference_asset": key, "prompt_retry_count": 5, "adjustment_round": 1,
                  "rejected_prompts": [prompt_fingerprint("cat in a blue blouse")],
                  "repair_history": prior}
        outcome = await self.generate_promise(
            self.promise_event(), model, retry_budget=1, resume=resume)
        self.assertEqual(outcome["status"], "exhausted")
        failure = outcome["failure"]
        self.assertTrue(failure["use_reference"])
        self.assertEqual(failure["reference_asset"], key)
        self.assertEqual(len(failure["repair_history"]), 2)
        self.assertEqual(failure["repair_history"][0]["substitutions"][0]["to"], "jacket")
        self.assertEqual(failure["repair_history"][1]["outcome"], "applied")
        self.assertIn(prompt_fingerprint("cat in a blue shirt"), failure["rejected_prompts"])
        self.assertEqual(self.service.load_reference_asset(key), (png, "image/png"))

    async def test_promise_reference_resume_without_asset_waits(self):
        model = AsyncMock()
        outcome = await self.generate_promise(
            self.promise_event(), model, resume={
                "kind": "content_rejected", "prompt": "cat", "attempted_prompt": "cat",
                "use_reference": True, "reference_asset": "c" * 32, "prompt_retry_count": 1})
        self.assertEqual(outcome["status"], "waiting")
        self.assertTrue(outcome["failure"]["use_reference"])
        model.assert_not_awaited()
        self.service._request.assert_not_awaited()

    async def test_reference_asset_roundtrip_rejects_unsafe_keys(self):
        key = "d" * 32
        png = b"\x89PNG\r\n\x1a\n" + b"img"
        self.assertEqual(self.service.save_reference_asset(key, (png, "image/png")), key)
        self.assertEqual(self.service.load_reference_asset(key), (png, "image/png"))
        self.assertEqual(self.service.save_reference_asset("../evil", (png, "image/png")), "")
        self.assertIsNone(self.service.load_reference_asset("../evil"))
        self.service.drop_reference_asset(key)
        self.assertIsNone(self.service.load_reference_asset(key))

    async def test_promise_reuses_saved_draft_after_explicit_rate_limit(self):
        self.service._request.side_effect = [ImageRequestError(429, "rate_limited"), (self.output, "")]
        model = AsyncMock(return_value="橙色猫的自拍")
        checkpoint = AsyncMock(return_value=True)
        outcome = await self.generate_promise(self.promise_event(), model, checkpoint=checkpoint)
        self.assertEqual((outcome["status"], outcome["reason"]), ("rejected", "rate_limited"))
        self.service._request.assert_awaited_once()
        self.assertEqual(checkpoint.await_args.args[0], "retry_ready")
        outcome = await self.generate_promise(
            self.promise_event(), model, resume=checkpoint.await_args.args[1], attempt=1)
        self.assertEqual(outcome["status"], "generated")
        self.assertEqual([call.args[2] for call in self.service._request.await_args_list],
                         ["橙色猫的自拍", "橙色猫的自拍"])
        model.assert_awaited_once()

    async def test_promise_replay_does_not_redraft_or_request_after_timeout(self):
        self.service._request.side_effect = TimeoutError()
        model = AsyncMock(return_value="橙色猫的自拍")
        outcome = await self.generate_promise(self.promise_event(), model)
        self.assertEqual((outcome["status"], outcome["failure"]["kind"]), ("unknown", "result_unknown"))
        restored = ImageSettings(self.plugin)
        restored.values.update(self.service.values)
        self.plugin._image_generation = lambda: restored
        replay_model = AsyncMock(return_value="换一只猫")
        replay = await self.generate_promise(self.promise_event(), replay_model)
        self.assertEqual((replay["status"], replay["reason"]), ("unknown", "attempt_already_claimed"))
        model.assert_awaited_once()
        replay_model.assert_not_awaited()
        self.service._request.assert_awaited_once()
        self.context.send_message.assert_not_awaited()

    async def test_promise_delivery_and_receipt_reject_other_bindings(self):
        event = self.promise_event()
        outcome = await self.generate_promise(event, AsyncMock(return_value="橙色猫的自拍"))
        artifact = outcome["artifact"]
        allow = AsyncMock(return_value=True)
        self.assertIsNone(Main.get_promise_image_receipt(self.plugin, event, artifact))
        wrong_sender = self.promise_event()
        wrong_sender.get_sender_id = lambda: "other"
        refused = await self.plugin.deliver_deferred_image(wrong_sender, artifact, authorize=allow)
        self.assertEqual(refused["status"], "rejected")
        unrelated = {k: v for k, v in artifact.items() if k != "deferred_promise_id"}
        self.assertEqual((await self.plugin.deliver_deferred_image(event, unrelated))["status"], "rejected")
        self.context.send_message.assert_not_awaited()
        self.assertEqual((await self.plugin.deliver_deferred_image(event, artifact, authorize=allow))["status"], "sent")
        restored = ImageSettings(self.plugin)
        self.plugin._image_generation = lambda: restored
        receipt = Main.get_promise_image_receipt(self.plugin, event, artifact)
        self.assertEqual((receipt["status"], receipt["promise_id"]), ("sent", "fixed"))
        self.assertIsNone(Main.get_promise_image_receipt(self.plugin, wrong_sender, artifact))
        for key in ("request_id", "deferred_promise_id", "session", "path"):
            with self.subTest(key=key):
                self.assertIsNone(Main.get_promise_image_receipt(
                    self.plugin, event, {**artifact, key: "other"}))
        self.context.send_message.assert_awaited_once()

    async def test_promise_checks_authorization_after_image_permission(self):
        authorized = True

        async def allowed():
            return authorized

        async def revoke(*_):
            nonlocal authorized
            authorized = False
            return {"allowed": True}

        with patch("images.guard_image_settings.image_permission", side_effect=revoke):
            outcome = await self.generate_promise(
                self.promise_event(), AsyncMock(return_value="橙色猫的自拍"), authorize=allowed)
        self.assertEqual(outcome["failure"]["reason_code"], "source_authorization_denied")
        self.service._request.assert_not_awaited()

    async def generated_resource(self):
        self.deferred_plugin()
        event = Event(mid="promise:delivery-contract")
        artifact = await self.plugin.generate_deferred_image(event, "猫")
        return event, artifact

    async def test_delivery_restart_replays_receipt_without_second_send(self):
        event, artifact = await self.generated_resource()
        result = await self.plugin.deliver_deferred_image(event, artifact)
        self.assertEqual(result["status"], "sent")
        # 重建服务实例，仍使用同一个磁盘账本。
        restored = ImageSettings(self.plugin)
        restored.values.update(self.service.values)
        self.plugin._image_generation = lambda: restored
        replay = await self.plugin.deliver_deferred_image(Event("new-event"), artifact)
        self.assertEqual(replay["status"], "sent")
        self.assertEqual(replay["reason"], "already_sent")
        self.context.send_message.assert_awaited_once()

    async def test_late_legacy_callback_cannot_reopen_sent_delivery(self):
        event, artifact = await self.generated_resource()
        await self.plugin.deliver_deferred_image(event, artifact)
        self.plugin.complete_deferred_image(artifact["request_id"], "unknown")
        self.assertEqual((await self.plugin.deliver_deferred_image(event, artifact))["status"], "sent")
        self.context.send_message.assert_awaited_once()

    async def test_delivery_false_retries_only_original_image(self):
        event, artifact = await self.generated_resource()
        self.context.send_message.return_value = False
        result = await self.plugin.deliver_deferred_image(event, artifact)
        self.assertEqual((result["status"], result["retryable"]), ("rejected", True))
        self.context.send_message.return_value = True
        self.assertEqual((await self.plugin.deliver_deferred_image(event, artifact))["status"], "sent")
        self.assertEqual(self.context.send_message.await_count, 2)
        self.service._request.assert_awaited_once()

    async def test_delivery_exception_or_nonbool_never_retries(self):
        for index, response in enumerate((OSError("isolated"), None)):
            with self.subTest(response=type(response).__name__):
                self.deferred_plugin()
                event = Event(mid=f"promise:unknown-{index}")
                artifact = await self.plugin.generate_deferred_image(event, "猫")
                if isinstance(response, Exception):
                    self.context.send_message.side_effect = response
                else:
                    self.context.send_message.return_value = response
                self.assertEqual((await self.plugin.deliver_deferred_image(event, artifact))["status"],
                                 "unknown")
                self.assertEqual((await self.plugin.deliver_deferred_image(event, artifact))["status"],
                                 "unknown")
                self.context.send_message.assert_awaited_once()

    async def test_delivery_concurrent_attempts_have_one_transport_call(self):
        event, artifact = await self.generated_resource()
        entered, release = asyncio.Event(), asyncio.Event()
        async def send(*_):
            entered.set()
            await release.wait()
            return True
        self.context.send_message.side_effect = send
        first = asyncio.create_task(self.plugin.deliver_deferred_image(event, artifact))
        await entered.wait()
        try:
            second = await self.plugin.deliver_deferred_image(Event("second"), artifact)
            self.assertEqual(second["status"], "unknown")
        finally:
            release.set()
        self.assertEqual((await first)["status"], "sent")
        self.context.send_message.assert_awaited_once()

    async def test_delivery_source_authorization_is_checked_before_transport(self):
        event, artifact = await self.generated_resource()
        authorize = AsyncMock(return_value=False)
        result = await self.plugin.deliver_deferred_image(event, artifact, authorize=authorize)
        self.assertEqual(result["reason"], "source_authorization_denied")
        self.context.send_message.assert_not_awaited()
        authorize.return_value = True
        self.assertEqual((await self.plugin.deliver_deferred_image(
            event, artifact, authorize=authorize))["status"], "sent")

    async def test_delivery_rejects_changed_resource_identity(self):
        event, artifact = await self.generated_resource()
        for change in ({"session": "other"}, {"request_id": "invented"},
                       {"path": str(self.output.parent / "other.png")}):
            other = self.output.parent / "other.png"
            other.write_bytes(self.output.read_bytes())
            result = await self.plugin.deliver_deferred_image(event, {**artifact, **change})
            self.assertEqual((result["status"], result["retryable"]), ("rejected", False))
        self.context.send_message.assert_not_awaited()
        self.assertEqual((await self.plugin.deliver_deferred_image(event, artifact))["status"], "sent")

    async def test_delivery_disabled_after_generation_retains_original_image(self):
        event, artifact = await self.generated_resource()
        self.service.values["enabled"] = False
        result = await self.plugin.deliver_deferred_image(event, artifact)
        self.assertEqual(result["status"], "rejected")
        self.context.send_message.assert_not_awaited()
        self.service.values["enabled"] = True
        self.assertEqual((await self.plugin.deliver_deferred_image(event, artifact))["status"], "sent")
        self.service._request.assert_awaited_once()

    async def test_delivery_rechecks_local_switch_after_source_authorization(self):
        event, artifact = await self.generated_resource()
        async def authorize():
            self.service.values["enabled"] = False
            return True
        result = await self.plugin.deliver_deferred_image(event, artifact, authorize=authorize)
        self.assertEqual(result["status"], "rejected")
        self.context.send_message.assert_not_awaited()

    async def test_delivery_interrupted_submission_is_persisted_as_unknown(self):
        event, artifact = await self.generated_resource()
        self.context.send_message.side_effect = asyncio.CancelledError()
        with self.assertRaises(asyncio.CancelledError):
            await self.plugin.deliver_deferred_image(event, artifact)
        self.assertEqual((await self.plugin.deliver_deferred_image(event, artifact))["status"], "unknown")
        self.context.send_message.assert_awaited_once()

    async def test_cron_tool_delivers_without_after_sent_stage(self):
        self.deferred_plugin()
        from images.guard_image_tool import GenerateImageTool
        tool = GenerateImageTool(service=self.service)
        event = Event(mid="cron:one")
        event.set_extra("cron_job", {"id": "one"})
        result = await tool.call(SimpleNamespace(context=SimpleNamespace(event=event)), prompt="猫")
        self.assertIn("已经拍好并发到当前会话", result)
        self.context.send_message.assert_awaited_once()
        self.assertIsNone(event.get_extra("_livinghello_pending_image"))
        with self.service._connect() as db:
            self.assertEqual(db.execute("SELECT status FROM calls").fetchone()[0], "sent")

    async def test_cron_send_failure_cannot_retry_with_changed_prompt(self):
        self.deferred_plugin()
        self.context.send_message.side_effect = OSError("isolated")
        from images.guard_image_tool import GenerateImageTool
        tool = GenerateImageTool(service=self.service)
        event = Event(mid="cron:failure")
        event.set_extra("cron_job", {"id": "failure"})
        result = await tool.call(event, prompt="猫")
        self.assertIn("没有发出", result)
        again = await tool.call(event, prompt="狗")
        self.assertIn("尚未确认", again)
        self.service._request.assert_awaited_once()
        self.context.send_message.assert_awaited_once()

    async def test_one_time_cron_restart_and_rewording_do_not_charge_twice(self):
        self.deferred_plugin()
        first = Event(mid="before-restart")
        first.set_extra("cron_job", {"id": "durable-job", "run_once": True})
        self.assertEqual((await self.plugin.execute_deferred_image(first, "猫"))["status"], "sent")
        newer = Event(mid="after-restart")
        newer.set_extra("cron_job", {"id": "durable-job", "run_once": True})
        self.assertEqual((await self.plugin.execute_deferred_image(newer, "狗"))["status"], "unknown")
        self.service._request.assert_awaited_once()
        self.context.send_message.assert_awaited_once()
        self.assertEqual(self.service.read()["usage"]["used"], 1)

    def body(self,**values):
        return dict(expected_revision=self.service.read()["revision"],values=values)

    def test_public_targets_include_router_and_never_secrets(self):
        payload=self.service.read()
        self.assertEqual({p["id"] for p in payload["providers"]},{"native-image","router:upstream_2"})
        self.assertNotIn("secret-marker",json.dumps(payload))
        self.assertNotIn("api_base",json.dumps(payload))
        self.assertEqual(self.service.connection({**self.service.values,
            "provider_id":"router:upstream_2"})[2],"image-one")

    async def test_typed_image_router_outside_chat_registry_can_save_and_reload(self):
        config = dict(enabled=True, provider_id="typed-router",
                      upstream_7=dict(api_type="image_generation", name="专用生图API",
                                      api_base="https://images.invalid/v1", api_key="typed-secret",
                                      model="image-seven", route_enabled=False),
                      upstream_8=dict(api_type="embedding", name="向量API",
                                      api_base="https://embedding.invalid/v1", api_key="embedding-secret",
                                      model="embedding-eight"))
        self.context.get_registered_star = lambda name: SimpleNamespace(
            activated=True, star_cls=SimpleNamespace(config=config)) if name == "astrbot_plugin_multi_api_router" else None
        self.context.get_all_providers = lambda: [self.native]  # 生图上游没有聊天Provider。
        result = await self.service.save(self.body(provider_id="typed-router:upstream_7"))
        row = next(p for p in result["providers"] if p["id"] == "typed-router:upstream_7")
        self.assertEqual((row["display"], row["model"]), ("专用生图API", "image-seven"))
        self.assertNotIn("typed-router:upstream_8", {p["id"] for p in result["providers"]})
        self.assertNotIn("typed-secret", json.dumps(result))
        self.assertEqual(self.service.connection(self.service.values),
                         ("https://images.invalid/v1", "typed-secret", "image-seven"))
        replacement = ImageSettings(self.plugin)
        self.assertEqual(replacement.values["provider_id"], "typed-router:upstream_7")
        config["enabled"] = False
        with self.assertRaises(NativeReplyError):
            replacement.connection(replacement.values)

    async def test_existing_custom_size_and_extended_timeout_survive_reload(self):
        await self.service.save(self.body(size="2048x2048", timeout_seconds=240))
        replacement = ImageSettings(self.plugin)
        self.assertFalse(replacement.error)
        self.assertEqual(replacement.values["size"], "2048x2048")
        self.assertEqual(replacement.values["timeout_seconds"], 240)
        for patch in (dict(size="2049x2048"), dict(size="511x1024"), dict(timeout_seconds=501)):
            with self.assertRaises(NativeReplyError):
                await self.service.save(self.body(**patch))

    def test_legacy_config_without_style_prompt_is_migrated_on_load(self):
        legacy = {key: value for key, value in self.service.values.items() if key != "style_prompt"}
        legacy.update(enabled=True, provider_id="native-image")
        self.service.path.write_text(json.dumps(legacy, ensure_ascii=False), encoding="utf-8")
        loaded = ImageSettings(self.plugin)
        self.assertFalse(loaded.error)
        self.assertEqual(loaded.values["style_prompt"], DEFAULTS["style_prompt"])
        # 迁移只在内存补默认值，旧文件保持原样；下一次保存写回完整键集合。
        self.assertNotIn("style_prompt", json.loads(self.service.path.read_text(encoding="utf-8")))

    def test_legacy_config_without_follow_server_time_is_migrated_on_load(self):
        legacy = {key: value for key, value in self.service.values.items()
                  if key != "follow_server_time"}
        legacy.update(enabled=True, provider_id="native-image")
        self.service.path.write_text(json.dumps(legacy, ensure_ascii=False), encoding="utf-8")
        loaded = ImageSettings(self.plugin)
        self.assertFalse(loaded.error)
        self.assertFalse(loaded.values["follow_server_time"])

    def test_legacy_config_without_character_card_is_migrated_on_load(self):
        legacy = {key: value for key, value in self.service.values.items()
                  if key != "character_card"}
        legacy.update(enabled=True, provider_id="native-image")
        self.service.path.write_text(json.dumps(legacy, ensure_ascii=False), encoding="utf-8")
        loaded = ImageSettings(self.plugin)
        self.assertFalse(loaded.error)
        self.assertEqual(loaded.values["character_card"], DEFAULTS["character_card"])
        self.assertIn("白色龙翼", loaded.values["character_card"])

    def test_legacy_style_prompt_migrates_without_overwriting_custom(self):
        old_style = "lazy,Sweet East Asian girl,snap and share,Realistic style"
        legacy = dict(self.service.values)
        legacy.update(enabled=True, provider_id="native-image", style_prompt=old_style)
        self.service.path.write_text(json.dumps(legacy, ensure_ascii=False), encoding="utf-8")
        loaded = ImageSettings(self.plugin)
        self.assertFalse(loaded.error)
        self.assertEqual(loaded.values["style_prompt"], DEFAULTS["style_prompt"])
        legacy["style_prompt"] = "自定义水彩"
        self.service.path.write_text(json.dumps(legacy, ensure_ascii=False), encoding="utf-8")
        loaded = ImageSettings(self.plugin)
        self.assertEqual(loaded.values["style_prompt"], "自定义水彩")

    async def test_save_on_legacy_disk_config_is_not_rejected(self):
        legacy = {key: value for key, value in self.service.values.items() if key != "style_prompt"}
        self.service.path.write_text(json.dumps(legacy, ensure_ascii=False), encoding="utf-8")
        service = ImageSettings(self.plugin)
        service.ensure_tool = lambda: object()
        result = await service.save(dict(expected_revision=service.read()["revision"],
                                         values={"style_prompt": "统一水彩风格"}))
        self.assertEqual(result["values"]["style_prompt"], "统一水彩风格")
        self.assertIn("style_prompt", json.loads(self.service.path.read_text(encoding="utf-8")))

    async def test_external_disk_change_returns_conflict_not_unreadable(self):
        await self.service.save(self.body(style_prompt="水彩"))
        # 页面草稿先取得版本；外部修改后再read()会热重载，已不再是旧草稿。
        draft = self.body(style_prompt="油画")
        stored = json.loads(self.service.path.read_text(encoding="utf-8"))
        stored["daily_limit"] = 7
        self.service.path.write_text(json.dumps(stored, ensure_ascii=False), encoding="utf-8")
        with self.assertRaises(NativeReplyError) as raised:
            await self.service.save(draft)
        self.assertEqual(raised.exception.status, 409)
        self.assertIn("已变化", str(raised.exception))

    async def test_corrupt_disk_config_reports_unreadable(self):
        self.service.path.write_text("{not json", encoding="utf-8")
        with self.assertRaises(NativeReplyError) as raised:
            await self.service.save(self.body(style_prompt="水彩"))
        self.assertEqual(raised.exception.status, 503)
        self.assertIn("不可读", str(raised.exception))

    async def test_style_prompt_saves_reloads_and_accepts_long_text(self):
        await self.service.save(self.body(style_prompt="统一水彩风格"))
        replacement = ImageSettings(self.plugin)
        self.assertEqual(replacement.values["style_prompt"], "统一水彩风格")
        await self.service.save(self.body(style_prompt="风" * 5000))
        self.assertEqual(ImageSettings(self.plugin).values["style_prompt"], "风" * 5000)
        with self.assertRaises(NativeReplyError):
            await self.service.save(self.body(style_prompt=False))

    async def test_character_card_saves_reloads_and_rejects_oversized(self):
        await self.service.save(self.body(character_card="自定义角色卡"))
        self.assertEqual(ImageSettings(self.plugin).values["character_card"], "自定义角色卡")
        with self.assertRaises(NativeReplyError):
            await self.service.save(self.body(character_card="卡" * 4001))

    def test_style_prompt_is_appended_without_truncation(self):
        self.assertEqual(ImageSettings.styled_prompt("画猫", ""), "画猫")
        self.assertEqual(ImageSettings.styled_prompt("画猫", "   "), "画猫")
        self.assertEqual(ImageSettings.styled_prompt("画猫", " 水彩 "), "画猫\n水彩")
        oversized = "猫" * MAX_PROMPT_CHARS
        self.assertEqual(ImageSettings.styled_prompt(oversized, "水彩"),
                         oversized + "\n水彩")
        combined = ImageSettings.styled_prompt("猫" * 10, "风" * 5000)
        self.assertEqual(combined, "猫" * 10 + "\n" + "风" * 5000)

    def test_prompt_body_is_time_card_action_style(self):
        body = self.service.prompt_body(
            {"follow_server_time": False, "style_prompt": "水彩"},
            {"character_card": TEST_CARD, "prompt": "自拍，坐在窗边看书"})
        self.assertEqual(body, TEST_CARD + "\n自拍，坐在窗边看书\n水彩")
        self.assertIn("黑色短发", body)
        self.assertIn("白衬衫", body)
        timed = self.service.prompt_body(
            {"follow_server_time": True, "style_prompt": ""},
            {"character_card": TEST_CARD, "prompt": "自拍，坐在窗边看书"})
        self.assertTrue(timed.startswith("当前服务器时间："))
        self.assertTrue(timed.endswith(TEST_CARD + "\n自拍，坐在窗边看书"))

    def test_character_card_only_for_character_or_selfie_requests(self):
        from images.guard_image_contract import is_character_image_request

        def build(prompt, request_text=None):
            guarded = {"character_card": TEST_CARD, "prompt": prompt}
            if request_text is not None:
                guarded["request_text"] = request_text
            return self.service.prompt_body(
                {"follow_server_time": False, "style_prompt": ""}, guarded)

        plain = "写实生活照，一只橘猫坐在窗台"
        self.assertEqual(build(plain), plain)
        self.assertNotIn(TEST_CARD, build(plain))
        self.assertFalse(is_character_image_request("画一只猫"))
        self.assertFalse(is_character_image_request("画你的猫"))
        for text in ("自拍", "合照", "画我", "画一张自拍"):
            with self.subTest(text=text):
                self.assertTrue(is_character_image_request(text))
                self.assertTrue(build(text).startswith(TEST_CARD))
        self.assertNotIn(TEST_CARD, build("一只猫", request_text="画一只猫"))
        self.assertTrue(build("写实生活照", request_text="来张自拍").startswith(TEST_CARD))

    async def test_character_card_prefers_explicit_then_builtin_not_persona(self):
        self.service.values["character_card"] = "显式角色卡"
        self.assertEqual(
            await self.service.resolve_character_card(Event(), self.service.values),
            "显式角色卡")
        self.service.values["character_card"] = ""
        persona = {"name": "persona-a",
                   "prompt": "你说话简洁。外貌：黑色短发、绿色眼睛。助手：右上角设置 第二项。"}
        def fail_resolve(*args, **kwargs):
            raise AssertionError("角色卡不应再读取人格")
        self.context.persona_manager = SimpleNamespace(
            personas_v3=[persona],
            get_persona_v3_by_id=fail_resolve,
            resolve_selected_persona=fail_resolve)
        card = await self.service.resolve_character_card(Event(), self.service.values)
        self.assertEqual(card, DEFAULTS["character_card"])
        self.assertIn("22岁", card)
        self.assertIn("龙尾", card)
        self.assertNotIn("黑色短发", card)
        self.assertNotIn("右上角", card)

    def test_follow_server_time_is_always_prepended(self):
        now = datetime(2026, 11, 16, 20, 30)
        self.assertEqual(ImageSettings.timed_prompt("画猫", False, now), "画猫")
        self.assertEqual(
            ImageSettings.timed_prompt("画猫", True, now),
            "当前服务器时间：2026年11月16日 20:30（星期一）。"
            "请按这个时间理解现实中的昼夜、季节和节日。\n画猫")
        oversized = "猫" * (MAX_PROMPT_CHARS + 10)
        self.assertEqual(
            ImageSettings.timed_prompt(oversized, True, now),
            "当前服务器时间：2026年11月16日 20:30（星期一）。"
            "请按这个时间理解现实中的昼夜、季节和节日。\n" + oversized)

    async def test_follow_server_time_saves_and_rejects_non_bool(self):
        await self.service.save(self.body(follow_server_time=True))
        replacement = ImageSettings(self.plugin)
        self.assertTrue(replacement.values["follow_server_time"])
        with self.assertRaises(NativeReplyError):
            await self.service.save(self.body(follow_server_time="yes"))

    def test_dashscope_image_response_is_preserved(self):
        self.assertEqual(ImageSettings.extract({"output": {"choices": [{"message": {
            "content": [{"type": "image", "image": "https://example.invalid/image.png"}]}}]}}),
            "https://example.invalid/image.png")

    async def test_atomic_save_reload_and_stale_revision(self):
        before=self.service.read()["revision"]
        await self.service.save(self.body(daily_limit=10))
        new=ImageSettings(self.plugin)
        self.assertEqual(new.values["daily_limit"],10)
        with self.assertRaises(NativeReplyError):
            await self.service.save(dict(expected_revision=before,values={"daily_limit":20}))

    async def test_legacy_override_never_changes_selected_model(self):
        self.service.path.write_text(json.dumps(dict(self.service.values, model="obsolete")), encoding="utf8")
        new = ImageSettings(self.plugin)
        self.assertFalse(new.error)
        self.assertNotIn("model", new.read()["values"])
        self.assertEqual(new.connection(dict(new.values, model="obsolete"))[2], "image-one")
        self.native.get_model = lambda: "updated-image"
        self.assertEqual(new.connection(new.values)[2], "updated-image")
        with self.assertRaises(NativeReplyError):
            await new.save(self.body(model="obsolete"))
        await new.save(self.body(daily_limit=9))
        self.assertNotIn("model", json.loads(new.path.read_text(encoding="utf8")))

    async def test_bad_model_unknown_field_and_bounds_rejected(self):
        for values in (dict(provider_id="missing"),dict(api_key="cannot-edit"),
                       dict(daily_limit=-1),dict(daily_limit=True),dict(protocol={}),
                       dict(timeout_seconds=9),dict(size="huge")):
            with self.assertRaises(NativeReplyError):
                await self.service.save(self.body(**values))
        self.assertFalse(self.service.path.exists())

    async def test_disk_failure_preserves_running_configuration(self):
        before=dict(self.service.values)
        with patch.object(self.service,"_write",side_effect=OSError("fixture")):
            with self.assertRaises(NativeReplyError):
                await self.service.save(self.body(daily_limit=9))
        self.assertEqual(self.service.values,before)

    async def test_duplicate_event_does_not_call_or_send_twice(self):
        event=Event()
        self.assertIn("照片已经拍好了",await self.service.generate(event,"画一只猫"))
        event.send.assert_not_awaited()
        await self.deliver(event)
        self.assertIn("已请求过",await self.service.generate(event,"画一只猫"))
        self.assertEqual(self.service._request.await_count,1)
        self.assertEqual(event.send.await_count,1)
        self.assertEqual(self.service.used(),1)

    async def test_concurrent_calls_respect_global_daily_limit(self):
        self.service.values["daily_limit"]=1
        events = [Event(str(i)) for i in range(8)]
        results=await asyncio.gather(*(self.service.generate(event,"画猫") for event in events))
        self.assertEqual(sum("照片已经拍好了" in r for r in results),1)
        self.assertEqual(self.service._request.await_count,1)
        self.assertEqual(self.service.used(),0)
        self.assertEqual(self.service.quota_reason(),"quota_busy")
        winner = next(event for event in events if event.get_extra("_livinghello_pending_image"))
        await self.deliver(winner)
        self.assertEqual(self.service.used(),1)
        self.assertEqual(self.service.quota_reason(),"quota_exhausted")

    async def test_pending_image_waits_for_last_text_and_is_sent_once(self):
        event=Event()
        await self.service.generate(event,"拍个自拍")
        text=Plain("第二段")
        event.result=event.chain_result([text])
        event.set_extra("_livinghello_delivery_plan", {"failed":False,"attempted":{}})
        await Main.deliver_pending_image(self.plugin,event)
        event.send.assert_not_awaited()
        self.assertIsNotNone(event.get_extra("_livinghello_pending_image"))
        event.get_extra("_livinghello_delivery_plan")["attempted"][id(text)]=True
        await Main.deliver_pending_image(self.plugin,event)
        await Main.deliver_pending_image(self.plugin,event)
        self.assertEqual(event.send.await_count,1)
        self.assertIsNone(event.get_extra("_livinghello_pending_image"))

    async def test_pending_image_is_cancelled_when_reply_is_recalled(self):
        event=Event()
        await self.service.generate(event,"画猫")
        event.set_extra("_livinghello_delivery_blocked","message_recalled")
        await self.deliver(event)
        event.send.assert_not_awaited()
        self.assertIsNone(event.get_extra("_livinghello_pending_image"))
        self.assertEqual(self.service.used(),0)

    async def test_pending_image_send_error_does_not_retry(self):
        event=Event()
        await self.service.generate(event,"画猫")
        event.send.side_effect=OSError("offline-send-failure")
        await self.deliver(event)
        await self.deliver(event)
        # 异常后只尝试一次原图，另发一条待核对说明；再次钩子不重复说明。
        self.assertEqual(event.send.await_count,2)
        self.assertIsInstance(event.send.await_args_list[0].args[0].chain[0], Image)
        self.assertIsInstance(event.send.await_args_list[1].args[0].chain[0], Plain)
        self.assertIsNone(event.get_extra("_livinghello_pending_image"))
        self.assertEqual(self.service.used(),0)

    async def test_image_job_send_exception_stops_resend_and_notifies_unknown(self):
        event=Event()
        request_id=self.service.reserve(event,"画猫",False)
        job=dict(status="running",prompt="画猫",use_reference=False,
                 values=dict(self.service.values),reply="",emotion=None)
        event.set_extra("_livinghello_pending_image",
                        {"path":str(self.output),"request_id":request_id})
        event.send.side_effect=[OSError("offline-once"),None]
        self.service.generate=AsyncMock(return_value="照片已经拍好了。")
        with patch("images.guard_image_settings.asyncio.sleep",new=AsyncMock()), \
                patch("images.guard_image_settings.random.choice", side_effect=lambda items: items[0]):
            await self.service._run_image_job(event,job)
        self.assertEqual(event.send.await_count,2)
        self.assertIsInstance(event.send.await_args_list[0].args[0].chain[0], Image)
        self.assertIsInstance(event.send.await_args_list[1].args[0].chain[0], Plain)
        self.assertEqual(job["status"],"unknown")
        with self.service._connect() as db:
            self.assertEqual(db.execute("SELECT status FROM calls").fetchone()[0],"unknown")

    async def test_image_job_apology_after_delivery_retries_exhausted(self):
        event=Event()
        request_id=self.service.reserve(event,"画猫",False)
        job=dict(status="running",prompt="画猫",use_reference=False,
                 values=dict(self.service.values),reply="",emotion=None)
        event.set_extra("_livinghello_pending_image",
                        {"path":str(self.output),"request_id":request_id})
        # 明确 False 才允许再送同一张图；两次都拒收后发送待核对说明。
        event.send.side_effect=[False,False,None]
        self.service.generate=AsyncMock(return_value="照片已经拍好了。")
        with patch("images.guard_image_settings.asyncio.sleep",new=AsyncMock()):
            await self.service._run_image_job(event,job)
        self.assertEqual(event.send.await_count,3)
        self.assertEqual(job["status"],"unknown")
        apology=event.send.await_args_list[-1].args[0]
        self.assertIsInstance(apology.chain[0], Plain)
        self.assertTrue(apology.chain[0].text.strip())
        self.assertFalse(any(word in apology.chain[0].text for word in ("任务", "接口", "待办", "服务")))
        with self.service._connect() as db:
            self.assertEqual(db.execute("SELECT status FROM calls").fetchone()[0],"unknown")

    def test_revised_prompt_accepts_both_protocols_and_caps_length(self):
        self.assertEqual(ImageSettings.revised(
            {"data":[{"revised_prompt":" 橙色猫 "}]}),"橙色猫")
        self.assertEqual(ImageSettings.revised(
            {"output":{"choices":[{"message":{"prompt":"蓝色猫"}}]}}),"蓝色猫")
        self.assertEqual(ImageSettings.revised({"choices":[None]}),"")
        self.assertEqual(ImageSettings.revised(None),"")
        self.assertEqual(len(ImageSettings.revised(
            {"data":[{"revised_prompt":"猫"*1000}]})),600)

    async def test_ledger_shared_across_instances_and_rolls_over_on_send_day(self):
        self.service.values["daily_limit"]=1
        first = Event("first")
        await self.service.generate(first, "画猫")
        new=ImageSettings(self.plugin)
        new.values.update(daily_limit=1)
        self.assertEqual(new.used(),0)
        with self.assertRaises(ImageQuotaError) as busy:
            new.reserve(Event("second"),"画狗",False)
        self.assertEqual(busy.exception.kind, "quota_busy")
        with patch.object(ImageSettings, "today", return_value="2099-01-01"):
            self.assertEqual(new.quota_reason(), "quota_busy")
            await self.deliver(first)
            self.assertEqual(new.used(), 1)
            self.assertEqual(new.quota_reason(), "quota_exhausted")
        self.assertEqual(new.used(), 0)
        self.assertTrue(new.reserve(Event("another"), "画猫", False))

    def test_old_rows_do_not_count_and_expired_holds_cannot_send_past_cap(self):
        self.service.values["daily_limit"] = 1
        with self.service._connect() as db:
            db.execute("INSERT INTO calls VALUES ('legacy', ?, 'sent', 0)", (self.service.today(),))
        first = self.service.reserve(Event("stale"), "画猫", False)
        with self.service._connect() as db:
            db.execute("UPDATE image_quota_slots SET lease_until=0 WHERE request_id=?", (first,))
        current = self.service.reserve(Event("current"), "画猫", False)
        with self.assertRaises(ImageQuotaError) as busy:
            self.service.renew_reservation(first, sending=True)
        self.assertEqual(busy.exception.kind, "quota_busy")
        self.service.mark(current, "cancelled")
        self.assertTrue(self.service.renew_reservation(first, sending=True))
        self.assertEqual(self.service.used(), 0)

    async def test_unknown_releases_quota_and_stops(self):
        self.service.values["daily_limit"]=1
        self.service._request.side_effect=TimeoutError("secret-marker")
        result=await self.service.generate(Event(),"画猫")
        self.assertNotIn("secret-marker",result)
        self.assertEqual(self.service.used(),0)
        self.assertIsNone(self.service.quota_reason())
        self.service._request.assert_awaited_once()

    async def test_missing_reference_never_requests_or_consumes(self):
        self.assertIn("重新发我一下原图",await self.service.generate(Event(),"换背景",True))
        self.service._request.assert_not_awaited()
        self.assertEqual(self.service.used(),0)

    async def test_reference_is_taken_from_current_event(self):
        event=Event(images=[Image(file=str(self.output))])
        result=await self.service.generate(event,"换成蓝色",True)
        self.assertIn("照片已经拍好了",result)
        reference=self.service._request.await_args.args[-1]
        self.assertEqual(reference[0],self.output.read_bytes())

    async def test_cancelled_after_generation_never_sends(self):
        event=Event()
        async def generate(*_):
            event.set_extra("_livinghello_delivery_blocked","context_changed")
            return self.output, ""
        self.service._request.side_effect=generate
        self.assertIn("未发送",await self.service.generate(event,"画猫"))
        event.send.assert_not_awaited()
        self.assertEqual(self.service.used(),0)

    async def test_disabled_and_zero_limit_make_no_request(self):
        self.service.values["enabled"]=False
        await self.service.generate(Event(),"画猫")
        self.service.values.update(enabled=True,daily_limit=0)
        await self.service.generate(Event("another"),"画猫")
        self.service._request.assert_not_awaited()

    async def test_disabling_while_generating_suppresses_delivery(self):
        event=Event()
        async def generate(*_):
            self.service.values["enabled"]=False
            return self.output, ""
        self.service._request.side_effect=generate
        self.assertIn("未发送",await self.service.generate(event,"画猫"))
        event.send.assert_not_awaited()
        self.assertEqual(self.service.used(),0)

    async def test_shutdown_cancels_inflight_without_charging_or_sending(self):
        event=Event()
        started=asyncio.Event()
        async def generate(*_):
            started.set()
            await asyncio.Event().wait()
        self.service._request.side_effect=generate
        task=asyncio.create_task(self.service.generate(event,"画猫"))
        await started.wait()
        await self.service.close()
        self.assertTrue(task.cancelled())
        self.assertEqual(self.service.used(),0)
        event.send.assert_not_awaited()

    async def test_pre_cancel_and_corrupt_quota_fail_closed(self):
        event=Event()
        event.set_extra("_livinghello_delivery_blocked","message_recalled")
        await self.service.generate(event,"画猫")
        self.service.ledger.write_bytes(b"not sqlite")
        self.assertFalse(self.service.read()["available"])
        await self.service.generate(Event("new"),"画猫")
        self.service._request.assert_not_awaited()

    async def test_prompt_repairable_provider_error_retries_with_rule_mapping(self):
        # 14:06 场景：HTTP 200 + invalid_request_error「请修改提示词后重试」，
        # 原先归为不可重试；现在先套规则表改词，再请求一次。
        self.service.values["prompt_guard_retry_limit"] = 5
        self.service.prompt_text = None
        rules = {"version": 1, "rules": [
            {"id": "knee", "type": "token", "from": "双膝分开跪坐", "to": "一条腿自然屈起跪坐",
             "requires_confirmation": True,
             "notice": "该写法实测易被拒，规则已给出验证过的替代写法，自动采用。"}]}
        (self.plugin.data_dir / "image_prompt_rules.json").write_text(
            json.dumps(rules, ensure_ascii=False), encoding="utf-8")
        failure = http_failure(200, json.dumps({"error": {
            "type": "invalid_request_error", "message": "无法生成该图片。请修改提示词后重试。"}}))
        self.assertEqual((failure.kind, failure.failure_class), ("provider_error", "provider_error"))
        self.service._request.side_effect = [failure, (self.output, "")]
        event = Event()
        await self.service.generate(event, "她双膝分开跪坐，白布幕前。")
        self.assertEqual(self.service._request.await_count, 2)
        first, second = [call.args[2] for call in self.service._request.await_args_list]
        self.assertIn("双膝分开跪坐", first)
        self.assertIn("一条腿自然屈起跪坐", second)
        self.assertNotIn("双膝分开跪坐", second)
        self.assertIsNotNone(event.get_extra("_livinghello_pending_image"))
        self.assertEqual(event.get_extra("_livinghello_prompt_retry_count"), 1)

    async def test_prompt_repairable_provider_error_uses_revise_model(self):
        self.service.values["prompt_guard_retry_limit"] = 5
        (self.plugin.data_dir / "image_prompt_rules.json").write_text(
            json.dumps({"version": 1, "rules": []}), encoding="utf-8")
        self.service.prompt_text.complete = AsyncMock(return_value=json.dumps({
            "changes_scene": False,
            "substitutions": [{"from": "眼神撩", "to": "眼神柔媚"}],
        }, ensure_ascii=False))
        failure = http_failure(200, json.dumps({"error": {
            "type": "invalid_request_error", "message": "请修改提示词后重试"}}))
        self.service._request.side_effect = [failure, (self.output, "")]
        event = Event()
        await self.service.generate(event, "窗边的猫，微微抬头看镜头，眼神撩。")
        self.assertEqual(self.service._request.await_count, 2)
        first, second = [call.args[2] for call in self.service._request.await_args_list]
        self.assertNotEqual(first, second)
        self.assertIn("眼神柔媚", second)
        instruction = self.service.prompt_text.complete.await_args.args[2]
        self.assertIn("上游认为当前描述无效", instruction)

    async def test_provider_error_without_repair_identifier_not_retried(self):
        self.service._request.side_effect = http_failure(401, json.dumps({"error": {
            "code": "invalid_api_key", "type": "authentication_error"}}))
        event = Event()
        await self.service.generate(event, "白色毛衣站在窗边")
        self.assertEqual(self.service._request.await_count, 1)
        failure = event.get_extra("_livinghello_image_failure")
        self.assertEqual((failure["kind"], failure["provider_code"]),
                         ("provider_error", "invalid_api_key"))

    async def test_prompt_repairable_provider_error_without_revision_stops_after_one_call(self):
        self.service.prompt_text = None
        self.service._request.side_effect = http_failure(200, json.dumps({"error": {
            "type": "invalid_request_error", "message": "请修改提示词后重试"}}))
        event = Event()
        await self.service.generate(event, "白色毛衣站在窗边")
        self.assertEqual(self.service._request.await_count, 1)
        self.assertEqual(event.get_extra("_livinghello_image_failure")["kind"], "provider_error")

    async def test_promise_provider_error_prompt_repair_exhausts_batch_then_le_round(self):
        # 承诺图路径：描述被上游判无效时同批内继续按规则改写；批次数用尽返回 exhausted，
        # 由 LE 按轮次重排（provider_error + invalid_request_error 与内容拒绝同通道）。
        self.service.values["prompt_guard_retry_limit"] = 2
        (self.plugin.data_dir / "image_prompt_rules.json").write_text(json.dumps({
            "version": 1, "rules": [
                {"id": "knee", "type": "token", "from": "双膝分开跪坐", "to": "一条腿自然屈起跪坐",
                 "requires_confirmation": True,
                 "notice": "该写法实测易被拒，规则已给出验证过的替代写法，自动采用。"}]},
            ensure_ascii=False), encoding="utf-8")
        failure = http_failure(200, json.dumps({"error": {
            "type": "invalid_request_error", "message": "请修改提示词后重试"}}))
        prompts = []

        async def request(values, connection, prompt, reference):
            prompts.append(prompt)
            raise failure

        self.service._request = request
        model = AsyncMock(return_value="她双膝分开跪坐，白布幕前。")
        outcome = await self.generate_promise(
            self.promise_event(), model, retry_budget=1, attempt=1,
            resume={"kind": "provider_error", "failure_class": "provider_error",
                    "provider_code": "", "error_type": "invalid_request_error",
                    "attempted_prompt": "她双膝分开跪坐，白布幕前。"})
        self.assertEqual(outcome["status"], "exhausted")
        self.assertEqual(outcome["failure"]["kind"], "provider_error")
        self.assertEqual(outcome["failure"]["error_type"], "invalid_request_error")
        self.assertIn("一条腿自然屈起跪坐", prompts[-1])

    async def test_promise_content_policy_violation_uses_rule_rewrite_then_generates(self):
        # 承诺图路径：400 content_policy_violation 归内容拒绝后，改词 + 规则表替换再重试。
        self.service.values["prompt_guard_retry_limit"] = 2
        (self.plugin.data_dir / "image_prompt_rules.json").write_text(json.dumps({
            "version": 1, "rules": [
                {"id": "knee", "type": "token", "from": "双膝分开跪坐", "to": "一条腿自然屈起跪坐",
                 "requires_confirmation": True,
                 "notice": "该写法实测易被拒，规则已给出验证过的替代写法，自动采用。"}]},
            ensure_ascii=False), encoding="utf-8")
        failure = http_failure(400, json.dumps({"error": {
            "code": "content_policy_violation", "type": "invalid_request_error"}}))
        prompts = []

        async def request(values, connection, prompt, reference):
            prompts.append(prompt)
            if "双膝分开" in prompt:
                raise failure
            return (self.output, "")

        self.service._request = request
        # 生产实测：改词模型返回空替换（substitutions=[]），必须由规则表先接管。
        model = AsyncMock(return_value=json.dumps({
            "changes_scene": False, "substitutions": []}, ensure_ascii=False))
        outcome = await self.generate_promise(
            self.promise_event(), model, retry_budget=2, attempt=0,
            resume={"kind": "content_rejected", "failure_class": "content_rejected",
                    "prompt": "她双膝分开跪坐，白布幕前。",
                    "attempted_prompt": "她双膝分开跪坐，白布幕前。",
                    "provider_code": "content_policy_violation",
                    "error_type": "invalid_request_error"})
        self.assertEqual(outcome["status"], "generated")
        self.assertEqual(outcome["artifact"].get("prompt_retry_count"), 1)
        self.assertEqual(len(prompts), 1)
        self.assertIn("一条腿自然屈起跪坐", prompts[0])
        self.assertNotIn("双膝分开", prompts[0])
        self.assertEqual(model.await_count, 0)

    def test_decode_rejects_nonimage_and_handles_standard_chat_shapes(self):
        image=base64.b64encode(self.output.read_bytes()).decode()
        for payload in ({"data":[{"b64_json":image}]},
                        {"choices":[{"message":{"images":[{"image_url":{"url":"data:image/png;base64,"+image}}]}}]}):
            value=ImageSettings.extract(payload)
            self.assertEqual(ImageSettings._image_bytes(value)[0],self.output.read_bytes())
        for value in ("not base64",base64.b64encode(b"<html>not image</html>").decode()):
            with self.assertRaises(NativeReplyError):ImageSettings._image_bytes(value)


@unittest.skipUnless(importlib.util.find_spec("aiohttp"),"HTTP协议测试需宿主已有aiohttp")
class ImageHttpTests(unittest.IsolatedAsyncioTestCase):
    setUp = ImageGenerationTests.setUp
    deliver = ImageGenerationTests.deliver
    async def asyncSetUp(self):
        from aiohttp import web
        self.received=[]
        self.http_status = 200
        self.response_payload = None
        async def handler(request):
            if request.content_type=="multipart/form-data":
                form=await request.post()
                self.received.append((request.path,dict(model=form["model"],n=form["n"],prompt=form["prompt"],
                                                      image=form["image"].file.read())))
            else:self.received.append((request.path,await request.json()))
            return web.json_response(self.response_payload or
                {"data":[{"b64_json":base64.b64encode(self.output.read_bytes()).decode()}]},
                status=self.http_status)
        app=web.Application()
        app.router.add_post("/v1/images/generations",handler)
        app.router.add_post("/v1/images/edits",handler)
        app.router.add_post("/v1/chat/completions",handler)
        async def download(request):
            return web.Response(status=503)
        app.router.add_get("/image.png", download)
        self.runner=web.AppRunner(app)
        await self.runner.setup()
        site=web.TCPSite(self.runner,"127.0.0.1",0)
        await site.start()
        self.base="http://127.0.0.1:"+str(site._server.sockets[0].getsockname()[1])+"/v1"

    async def asyncTearDown(self):await self.runner.cleanup()

    async def test_generation_edit_and_chat_requests_use_real_http_protocol(self):
        values=self.service.values
        connection=(self.base,"local-fixture-key","image-model")
        for reference in (None,(self.output.read_bytes(),"image/png")):
            generated,revised=await ImageSettings._request(self.service,values,connection,"画猫",reference)
            self.assertEqual(generated.read_bytes(),self.output.read_bytes())
            self.assertEqual(revised, "")
        values={**values,"protocol":"chat_images"}
        await ImageSettings._request(self.service,values,connection,"换背景",
                                     (self.output.read_bytes(),"image/png"))
        self.assertEqual([r[0] for r in self.received],
                         ["/v1/images/generations","/v1/images/edits","/v1/chat/completions"])
        self.assertEqual(self.received[0][1]["n"],1)
        self.assertEqual(self.received[1][1]["image"],self.output.read_bytes())
        self.assertEqual(self.received[2][1]["modalities"],["image"])

    async def test_long_multiline_scene_uses_selected_model_in_both_images_requests(self):
        values = dict(self.service.values, style_prompt="自然光", character_card=TEST_CARD, model="obsolete")
        self.native.provider_config["api_base"] = self.base
        scene = "远处的山和湖面。\n" + "白云在水面上留下倒影。\n" * 65 + "画面右侧保留小船。"
        for ref in (None, (self.output.read_bytes(), "image/png")):
            await ImageSettings._request(self.service, values, self.service.connection(values), scene, ref)
            sent = self.received[-1][1]
            self.assertIn(scene, sent["prompt"])
            self.assertEqual(sent["model"], "image-one")
        self.assertEqual(self.received[1][1]["image"], self.output.read_bytes())

    async def test_style_prompt_reaches_both_generation_protocols(self):
        values={**self.service.values,"style_prompt":"统一水彩风格",
                "character_card":TEST_CARD}
        connection=(self.base,"local-fixture-key","image-model")
        await ImageSettings._request(self.service,values,connection,"自拍画猫",None)
        values={**values,"protocol":"chat_images"}
        await ImageSettings._request(self.service,values,connection,"自拍画猫",
                                     (self.output.read_bytes(),"image/png"))
        expected = TEST_CARD + "\n自拍画猫\n统一水彩风格"
        self.assertEqual(self.received[0][1]["prompt"], expected)
        self.assertEqual(self.received[1][1]["messages"][0]["content"][0]["text"],
                         expected)

    async def test_follow_server_time_reaches_both_generation_protocols(self):
        values={**self.service.values,"follow_server_time":True,"style_prompt":"",
                "character_card":TEST_CARD}
        connection=(self.base,"local-fixture-key","image-model")
        await ImageSettings._request(self.service,values,connection,"自拍画猫",None)
        values={**values,"protocol":"chat_images"}
        await ImageSettings._request(self.service,values,connection,"自拍画猫",
                                     (self.output.read_bytes(),"image/png"))
        for prompt in (self.received[0][1]["prompt"],
                       self.received[1][1]["messages"][0]["content"][0]["text"]):
            self.assertTrue(prompt.startswith("当前服务器时间："))
            self.assertTrue(prompt.endswith(TEST_CARD + "\n自拍画猫"))

    async def test_trace_counts_real_http_api_and_successful_image_delivery(self):
        from observability.guard_request_trace import RequestTrace, ID_KEY
        trace = RequestTrace(self.plugin, self.plugin.data_dir)
        event = Event()
        trace.begin(event)
        self.service.connection = lambda values: (self.base, "fixture-key", "image-model")
        self.service._request = lambda *args: ImageSettings._request(self.service, *args)
        try:
            result = await self.service.generate(event, "仅本地HTTP生图")
            self.assertIn("照片已经拍好了", result)
            event.send.assert_not_awaited()
            await self.deliver(event)
            row = await trace.get(event.get_extra(ID_KEY))
            self.assertEqual(row["summary"]["image_api_calls"], 1)
            self.assertEqual(row["summary"]["tool_calls"], 1)
            self.assertEqual(row["features"]["image_api"]["status"], "success")
            self.assertEqual(row["features"]["image_delivery"]["status"], "success")
            self.assertEqual(len(self.received), 1)
        finally:
            await trace.close()

    async def test_trace_distinguishes_http_failure_from_download_failure(self):
        from observability.guard_request_trace import RequestTrace, ID_KEY
        trace = RequestTrace(self.plugin, self.plugin.data_dir)
        self.service.connection = lambda values: (self.base, "fixture-key", "image-model")
        self.service._request = lambda *args: ImageSettings._request(self.service, *args)
        try:
            self.http_status = 503
            first = Event(mid="http-failure")
            trace.begin(first)
            await self.service.generate(first, "API失败")
            row = await trace.get(first.get_extra(ID_KEY))
            self.assertEqual(row["features"]["image_api"]["status"], "failed")
            self.assertEqual(row["summary"]["image_api_calls"], 1)
            self.http_status = 200
            self.response_payload = {"data": [{"url": self.base.removesuffix("/v1") + "/image.png"}]}
            second = Event(mid="download-failure")
            trace.begin(second)
            await self.service.generate(second, "下载失败")
            row = await trace.get(second.get_extra(ID_KEY))
            self.assertEqual(row["features"]["image_api"]["status"], "success")
            self.assertEqual(row["features"]["image_download"]["status"], "failed")
            self.assertEqual(row["summary"]["image_api_calls"], 1)
            self.assertNotIn("image_delivery", row["features"])
            self.assertEqual(self.service.used(), 0)
        finally:
            await trace.close()
