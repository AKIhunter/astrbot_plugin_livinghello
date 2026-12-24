"""实际发送、重启与隔离矩阵：真实 SQLite，替身上游和平台。"""
import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
import unittest

import test_image_generation as fixtures
from images.guard_image_failure import EmptyImageError
from images.guard_image_settings import IMAGE_EVENT, ImageSettings
from images.guard_image_tool import GenerateImageTool
from observability.guard_request_trace import RequestTrace, ID_KEY


class ImageReceiptTests(unittest.IsolatedAsyncioTestCase):
    setUp = fixtures.ImageGenerationTests.setUp

    def event(self, mid="receipt-one"):
        event = fixtures.Event(mid)
        event.set_extra("_livinghello_image_persona", "persona-one")
        return event

    async def sent(self, event):
        await self.service.generate(event, "窗边的橙色猫")
        pending = dict(event.get_extra("_livinghello_pending_image"))
        await fixtures.ImageGenerationTests.deliver(self, event)
        return pending

    def attach_dialogue(self, event, cid="dialogue-one"):
        req = SimpleNamespace(conversation=SimpleNamespace(cid=cid), extra_user_content_parts=[])
        self.service.attach_receipts(event, req)
        return req

    async def test_subject_survives_clothing_and_camera_changes_then_resets_for_other_subject(self):
        self.service.values.update(character_card=fixtures.TEST_CARD, style_prompt="", daily_limit=4)
        # 上游不给改写描述，仍可凭自己实际拼装的结果识别上一张主体。
        self.service._request.return_value = (self.output, "")
        tool = GenerateImageTool(service=self.service)
        self.assertIn("subject", tool.parameters["required"])

        first = self.event("selfie")
        self.attach_dialogue(first)
        await tool.call(first, prompt="窗边站立，全身入画", subject="livinghello")
        self.assertTrue(first.get_extra("_livinghello_prompt_guard")["styled_prompt"].startswith(
            fixtures.TEST_CARD + "\n"))
        await fixtures.ImageGenerationTests.deliver(self, first)

        restarted = ImageSettings(self.plugin)
        restarted.values.update(self.service.values)
        restarted._request = self.service._request
        self.service = restarted
        tool = GenerateImageTool(service=restarted)
        self.plugin._livinghello_detached_enabled = True
        followup = self.event("clothing")
        followup.message_str = "要看黑黑丝的"
        req = self.attach_dialogue(followup)
        self.assertIn('"previous_subject": "livinghello"', req.extra_user_content_parts[0].text)
        description = "自然站在窗边，穿黑色连脚丝袜，从头顶到脚完整入画"
        attempts = []

        async def request(*_):
            attempts.append(IMAGE_EVENT.get().get_extra("_livinghello_prompt_guard")["styled_prompt"])
            if len(attempts) == 1:
                raise EmptyImageError("上游没有返回图片")
            return self.output, ""

        await tool.call(followup, prompt=description, subject="previous")
        with patch.object(restarted._request, "side_effect", request), patch(
                "images.guard_image_settings.asyncio.sleep", new=AsyncMock()):
            await restarted._run_image_job(followup, followup.get_extra("_livinghello_image_job"))
        self.assertEqual(attempts, [fixtures.TEST_CARD + "\n" + description] * 2)
        self.assertTrue(restarted.receipts(followup)[0]["uses_character_card"])

        self.plugin._livinghello_detached_enabled = False
        other = self.event("other-subject")
        other.message_str = "换我朋友拍自拍"
        self.attach_dialogue(other)
        await tool.call(other, prompt="朋友在阳台自拍", subject="other")
        self.assertEqual(other.get_extra("_livinghello_prompt_guard")["styled_prompt"],
                         "朋友在阳台自拍")
        await fixtures.ImageGenerationTests.deliver(self, other)

        camera = self.event("camera")
        req = self.attach_dialogue(camera)
        self.assertIn('"previous_subject": "other"', req.extra_user_content_parts[0].text)
        await tool.call(camera, prompt="从低角度拍朋友", subject="previous")
        self.assertEqual(camera.get_extra("_livinghello_prompt_guard")["styled_prompt"],
                         "从低角度拍朋友")

    async def test_previous_subject_requires_a_recent_confirmed_image_in_same_dialogue(self):
        tool = GenerateImageTool(service=self.service)

        async def assert_not_inherited(current, cid="dialogue-one"):
            self.attach_dialogue(current, cid)
            result = await tool.call(current, prompt="换个镜头", subject="previous")
            self.assertIn("本次未生图", result)

        source = self.event("source")
        self.attach_dialogue(source)
        await tool.call(source, prompt="窗边站立", subject="livinghello")
        await assert_not_inherited(self.event("undelivered"))
        await fixtures.ImageGenerationTests.deliver(self, source)

        await assert_not_inherited(self.event("new-conversation"), cid="other-dialogue")
        another_sender = self.event("another-sender")
        another_sender.get_sender_id = lambda: "other-user"
        await assert_not_inherited(another_sender)

        expired = self.event("expired")
        self.attach_dialogue(expired)
        sent_at = self.service.receipts(source)[0]["delivered_at"]
        with patch("images.guard_image_settings.time.time", return_value=sent_at + 901):
            result = await tool.call(expired, prompt="换个镜头", subject="previous")
        self.assertIn("本次未生图", result)

        unknown = self.event("unknown")
        self.attach_dialogue(unknown)
        self.service.save_receipt(unknown, {"request_id": "unknown"}, "unknown")
        await assert_not_inherited(self.event("newer-unknown"))
        self.service._request.assert_awaited_once()

    async def test_sent_survives_restart_disabled_tool_and_quota(self):
        event = self.event()
        pending = await self.sent(event)
        for changes in ({"enabled": False}, {"daily_limit": 0}, {}):
            restarted = ImageSettings(self.plugin)
            restarted.values.update(changes)
            req = SimpleNamespace(extra_user_content_parts=[], system_prompt="")
            restarted.attach(self.event("next"), req)
            text = req.extra_user_content_parts[0].text
            self.assertIn('"status": "sent"', text)
            self.assertIn(pending["request_id"], text)
            self.assertIn("一只橙色猫", text)
            self.assertIn("未经视觉检查", text)
            self.assertTrue(req.extra_user_content_parts[0].model_dump_for_context()["_no_save"])
        self.service._request.assert_awaited_once()

    async def test_background_success_updates_actual_trace(self):
        event = self.event()
        trace = RequestTrace(self.plugin, self.plugin.data_dir)
        self.addAsyncCleanup(trace.close)
        trace.begin(event)
        self.plugin._livinghello_detached_enabled = True
        await self.service.prepare_image_job(event, "窗边的猫", False)
        job = event.get_extra("_livinghello_image_job")
        await self.service._run_image_job(event, job)
        self.assertEqual(job["status"], "sent")
        row = await trace.get(event.get_extra(ID_KEY))
        self.assertEqual(row["features"]["image_delivery"]["status"], "success")
        self.assertEqual(self.service.receipts(event)[0]["status"], "sent")

    async def test_send_false_and_exception_never_claim_sent(self):
        for index, value in enumerate((False, OSError("isolated uncertain"))):
            with self.subTest(value=type(value).__name__):
                event = self.event(str(index))
                event.send = AsyncMock(
                    side_effect=value if isinstance(value, Exception) else None, return_value=False)
                await self.service.generate(event, "猫")
                await fixtures.ImageGenerationTests.deliver(self, event)
                self.assertEqual(self.service.receipts(event)[0]["status"], "unknown")

    async def test_reload_writes_interruption_receipt_before_cancel(self):
        event = self.event("reload-source")
        started = asyncio.Event()

        async def blocked(*_):
            started.set()
            await asyncio.Event().wait()

        self.service._request.side_effect = blocked
        task = asyncio.create_task(self.service.generate(event, "画猫"))
        await started.wait()
        await self.service.close()
        receipt = self.service.receipts(event)[0]
        self.assertEqual(receipt["status"], "unknown")
        self.assertTrue(receipt["upstream_requested"])
        self.assertFalse(receipt["generated"])
        self.assertEqual(receipt["path"], "")
        self.assertFalse(receipt["sending_started"])
        self.assertTrue(receipt["needs_notice"])
        self.assertEqual(receipt["interrupted_reason"], "plugin_reload")
        self.assertEqual(receipt["source_message_id"], "reload-source")
        self.assertTrue(task.cancelled())
        event.send.assert_not_awaited()

    async def test_generated_but_unsent_receipt_keeps_path_and_notice(self):
        event = self.event("generated-source")
        event.set_extra("livingemotion:promise_id", "todo-42")
        await self.service.generate(event, "画猫")
        pending = dict(event.get_extra("_livinghello_pending_image"))
        self.service.record_interrupted(event, pending, reason="plugin_reload")
        receipt = self.service.receipts(event)[0]
        self.assertEqual(receipt["status"], "cancelled")
        self.assertTrue(receipt["upstream_requested"])
        self.assertTrue(receipt["generated"])
        self.assertEqual(receipt["path"], str(self.output))
        self.assertFalse(receipt["sending_started"])
        self.assertTrue(receipt["needs_notice"])
        self.assertEqual(receipt["promise_id"], "todo-42")
        self.assertEqual(receipt["source_message_id"], "generated-source")
        event.send.assert_not_awaited()

    async def test_user_cancel_after_generation_is_silent(self):
        event = self.event("cancel-source")
        await self.service.generate(event, "画猫")
        pending = dict(event.get_extra("_livinghello_pending_image"))
        self.service.record_interrupted(event, pending, reason="reply_cancelled")
        receipt = self.service.receipts(event)[0]
        self.assertTrue(receipt["generated"])
        self.assertFalse(receipt["needs_notice"])
        self.assertEqual(receipt["interrupted_reason"], "reply_cancelled")
        event.send.assert_not_awaited()

    async def test_original_source_message_survives_promise_id_mutation(self):
        event = self.event("mutated-id")
        event.set_extra("_livinghello_image_source_message_id", "original-source")
        await self.service.generate(event, "画猫")
        pending = dict(event.get_extra("_livinghello_pending_image"))
        self.service.record_interrupted(event, pending, reason="plugin_reload")
        receipt = self.service.receipts(event)[0]
        self.assertEqual(receipt["source_message_id"], "original-source")
        event.send.assert_not_awaited()

    async def test_failure_receipt_marks_notice_from_progress(self):
        event = self.event("failed-source")
        self.service.image_progress(event, upstream_requested=True)
        self.service.save_receipt(event, {"request_id": "failed-id", "prompt": "画猫"}, "failed")
        receipt = self.service.receipts(event)[0]
        self.assertEqual(receipt["status"], "failed")
        self.assertTrue(receipt["needs_notice"])
        event.send.assert_not_awaited()

    async def test_sending_interruption_is_unknown_and_needs_notice(self):
        event = self.event("sending-source")
        await self.service.generate(event, "画猫")
        pending = dict(event.get_extra("_livinghello_pending_image"))
        self.service.mark_sending(event, pending["request_id"], pending["path"])
        self.service.record_interrupted(event, pending, reason="send_interrupted",
                                        during_send=True)
        receipt = self.service.receipts(event)[0]
        self.assertEqual(receipt["status"], "unknown")
        self.assertTrue(receipt["sending_started"])
        self.assertTrue(receipt["needs_notice"])
        self.assertEqual(receipt["path"], str(self.output))
        event.send.assert_not_awaited()

    async def test_interruption_receipt_survives_restart_without_recovery(self):
        event = self.event("restart-source")
        await self.service.generate(event, "画猫")
        pending = dict(event.get_extra("_livinghello_pending_image"))
        self.service.record_interrupted(event, pending, reason="plugin_reload")
        restarted = ImageSettings(self.plugin)
        req = SimpleNamespace(extra_user_content_parts=[], system_prompt="")
        restarted.attach_receipts(event, req)
        text = req.extra_user_content_parts[0].text
        self.assertIn('"upstream_requested": true', text)
        self.assertIn('"generated": true', text)
        self.assertIn('"needs_notice": true', text)
        self.assertIn('"source_message_id": "restart-source"', text)
        await restarted.reconcile_receipts(self.event("next"))
        self.service._request.assert_awaited_once()
        event.send.assert_not_awaited()

    async def test_start_cancel_before_upstream_has_unrequested_receipt(self):
        event = self.event("pre-upstream")
        self.plugin._livinghello_detached_enabled = True
        await self.service.prepare_image_job(event, "窗边的猫", False)
        job = event.get_extra("_livinghello_image_job")
        self.service.blocked = lambda _: True
        self.service.start_image_job(event)
        receipt = self.service.receipts(event)[0]
        self.assertEqual(receipt["status"], "cancelled")
        self.assertFalse(receipt["upstream_requested"])
        self.assertFalse(receipt["generated"])
        self.assertFalse(receipt["needs_notice"])
        self.assertEqual(receipt["interrupted_reason"], "reply_or_config_changed")
        self.assertEqual(receipt["source_message_id"], "pre-upstream")
        self.assertEqual(job["status"], "cancelled")
        self.service._request.assert_not_awaited()
        event.send.assert_not_awaited()

    async def test_restart_marks_interruption_without_regeneration(self):
        event = self.event()
        await self.service.generate(event, "猫")
        await self.service.reconcile_receipts(self.event("live"))
        self.assertEqual(self.service.receipts(event)[0]["status"], "generated")
        restarted = ImageSettings(self.plugin)
        await restarted.reconcile_receipts(self.event("next"))
        self.assertEqual(restarted.receipts(event)[0]["status"], "unknown")
        event.send.assert_not_awaited()
        self.service._request.assert_awaited_once()

    async def test_late_failure_does_not_downgrade_success(self):
        event = self.event()
        pending = await self.sent(event)
        self.service.save_receipt(event, pending, "failed")
        self.service.mark(pending["request_id"], "unknown")
        self.assertEqual(self.service.used(), 1)
        self.assertEqual(event.get_extra("_livinghello_image_result")["status"], "sent")
        self.assertEqual(self.service.receipts(event)[0]["status"], "sent")
        with self.service._connect() as db:
            self.assertEqual(db.execute("SELECT status FROM calls").fetchone()[0], "sent")

    async def test_user_conversation_persona_and_unresolved_are_isolated(self):
        await self.sent(self.event())
        for field in ("sender", "conversation", "persona", "unresolved"):
            with self.subTest(field=field):
                other = self.event("next")
                if field == "sender":
                    other.get_sender_id = lambda: "other-user"
                elif field == "conversation":
                    other.unified_msg_origin = "test:group:two"
                else:
                    other.set_extra("_livinghello_image_persona",
                                    None if field == "unresolved" else "other")
                self.assertEqual(self.service.receipts(other), [])

    async def test_attachment_is_temporary_deduplicated_and_removes_stale(self):
        event = self.event()
        await self.sent(event)
        req = SimpleNamespace(extra_user_content_parts=[])
        for _ in range(3):
            self.service.attach_receipts(event, req)
        self.assertEqual(len(req.extra_user_content_parts), 1)
        other = self.event("other")
        other.get_sender_id = lambda: "other-user"
        self.service.attach_receipts(other, req)
        self.assertEqual(req.extra_user_content_parts, [])

    async def test_different_picture_or_promise_in_same_turn_is_not_executed(self):
        self.plugin._livinghello_detached_enabled = True
        event = self.event()
        tool = GenerateImageTool(service=self.service)
        await tool.call(event, prompt="厨房的猫")
        self.assertIn("未执行", await tool.call(event, prompt="露台的猫"))
        self.assertIn("未执行", await tool.call(
            event, prompt="厨房的猫", promise_id="other-task"))
        self.assertEqual(event.get_extra("_livinghello_image_job")["prompt"], "厨房的猫")
        self.service._request.assert_not_awaited()

    async def test_settlement_timeout_replays_receipt_only(self):
        event = self.event()
        await self.service.generate(event, "猫")
        pending = dict(event.get_extra("_livinghello_pending_image"), promise_id="original")
        with patch("images.guard_image_settings.image_result", AsyncMock(return_value=None)):
            self.assertTrue(await self.service._deliver_image(event, pending))
            await self.service.finish_image(event, pending, "sent")
        restarted = ImageSettings(self.plugin)
        callback = AsyncMock(return_value={"status": "sent"})
        with patch("images.guard_image_settings.image_result", callback):
            await restarted.reconcile_receipts(self.event("next"))
            await restarted.reconcile_receipts(self.event("next2"))
        callback.assert_awaited_once()
        self.service._request.assert_awaited_once()
        event.send.assert_awaited_once()

    async def test_unbound_success_does_not_settle_other_tasks(self):
        with patch("images.guard_image_settings.image_result", AsyncMock()) as hook:
            await self.sent(self.event())
        hook.assert_not_awaited()

    async def test_deferred_delivery_persists_platform_acceptance(self):
        event = self.event()
        self.plugin.get_deferred_image_contract = lambda: fixtures.Main.get_deferred_image_contract(self.plugin)
        artifact = await fixtures.Main.generate_deferred_image(self.plugin, event, "猫")
        self.context.send_message = AsyncMock(return_value=True)
        result = await fixtures.Main.deliver_deferred_image(self.plugin, event, artifact)
        self.assertEqual(result["status"], "sent")
        self.assertEqual(self.service.receipts(event)[0]["status"], "sent")

    async def test_missing_deferred_file_releases_hold_without_a_send(self):
        event = self.event()
        self.service.values["daily_limit"] = 1
        self.plugin.get_deferred_image_contract = lambda: fixtures.Main.get_deferred_image_contract(self.plugin)
        artifact = await fixtures.Main.generate_deferred_image(self.plugin, event, "猫")
        self.assertEqual(self.service.quota_reason(), "quota_busy")
        self.context.send_message = AsyncMock(return_value=True)
        self.service.directory.joinpath("generated.png").unlink()
        result = await fixtures.Main.deliver_deferred_image(self.plugin, event, artifact)
        self.assertEqual(result["reason"], "file_missing")
        self.assertIsNone(self.service.quota_reason())
        self.assertEqual(self.service.used(), 0)
        self.context.send_message.assert_not_awaited()

    async def test_sync_second_picture_is_not_generated(self):
        event = self.event()
        await self.service.generate(event, "厨房的猫")
        self.assertIn("未执行", await self.service.generate(event, "露台的猫"))
        self.service._request.assert_awaited_once()
