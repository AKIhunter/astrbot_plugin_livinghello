"""首次直接按模型原文生图；只有失败才复用现有校验/改写并重试一次。"""
import json
from pathlib import Path
import unittest
from unittest.mock import AsyncMock, patch

import test_image_generation as fixtures
from images.guard_image_failure import EmptyImageError, http_failure
from images.guard_image_prompt import PromptReviewError

CONTENT_REJECTION = '{"error":{"code":"content_policy_violation"}}'
REVISE = json.dumps({"changes_scene": False,
                     "substitutions": [{"from": "眼神撩", "to": "眼神柔媚"}]},
                    ensure_ascii=False)


class FirstAttemptTests(unittest.IsolatedAsyncioTestCase):
    setUp = fixtures.ImageGenerationTests.setUp
    deliver = fixtures.ImageGenerationTests.deliver

    def rules(self, rules):
        (Path(self.folder.name) / "image_prompt_rules.json").write_text(
            json.dumps({"version": 1, "blocklist": [], "rules": rules}, ensure_ascii=False),
            encoding="utf-8")

    def pose_review_rules(self):
        # 这条规则在旧链路里会在请求前要求确认；新链路只允许它作用于失败后的重试。
        self.rules([{"id": "pose_wait", "type": "advisory", "pattern": "仰躺",
                     "notice": "这个姿势需要你先确认一下。"}])

    def sent_prompts(self):
        return [call.args[2] for call in self.service._request.await_args_list]

    async def test_first_attempt_sends_model_prompt_without_local_review(self):
        self.pose_review_rules()
        self.service.prompt_text.complete = AsyncMock(return_value=REVISE)
        event = fixtures.Event()
        with patch("images.guard_image_settings.emit") as trace:
            result = await self.service.generate(event, "女孩仰躺在床上看书", _execute=True)
        self.assertIn("照片已经拍好了", result)
        self.assertEqual(self.sent_prompts(), ["女孩仰躺在床上看书"])
        self.service.prompt_text.complete.assert_not_awaited()
        guarded = event.get_extra("_livinghello_prompt_guard")
        self.assertEqual((guarded["prompt"], guarded["hits"]), ("女孩仰躺在床上看书", []))
        states = [call.args[2] for call in trace.call_args_list
                  if len(call.args) > 2 and call.args[1] == "prompt_guard"]
        self.assertEqual(states, ["raw"])
        # 同一句在本地校验里仍会要求确认，证明首次请求确实跳过了校验。
        with self.assertRaises(PromptReviewError):
            self.service.prompt_mapping.apply(
                self.service.values, self.service.connection(self.service.values),
                "女孩仰躺在床上看书")
        self.assertEqual(self.service.prompt_mapping.load_status, "loaded")

    async def test_first_failure_rewrites_once_then_reuses_delivery(self):
        self.service.prompt_text.complete = AsyncMock(return_value=REVISE)
        self.service._request.side_effect = [
            http_failure(400, CONTENT_REJECTION), (self.output, "cat")]
        event = fixtures.Event()
        with patch("images.guard_image_settings.asyncio.sleep", new=AsyncMock()):
            result = await self.service.generate(event, "窗边的猫，眼神撩。", _execute=True)
        self.assertIn("照片已经拍好了", result)
        self.service.prompt_text.complete.assert_awaited_once()
        self.assertEqual(self.sent_prompts(), ["窗边的猫，眼神撩。", "窗边的猫，眼神柔媚。"])
        pending = event.get_extra("_livinghello_pending_image")
        self.assertEqual(pending["effective_prompt"], "窗边的猫，眼神柔媚。")
        # 同一轮只预占一次额度；确认发送后才计一次，且同一张图只发一次。
        self.assertEqual(self.service.used(), 0)
        with self.service._connect() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM calls").fetchone()[0], 1)
        await self.deliver(event)
        await self.deliver(event)
        self.assertEqual(self.service.used(), 1)
        self.assertEqual(event.send.await_count, 1)

    async def test_review_confirm_needed_asks_user_without_second_request(self):
        self.pose_review_rules()
        self.service.prompt_text.complete = AsyncMock(return_value=REVISE)
        self.service._request.side_effect = http_failure(400, CONTENT_REJECTION)
        event = fixtures.Event()
        job = dict(prompt="女孩仰躺在床上看书", use_reference=False, status="running")
        with patch("images.guard_image_settings.image_followup", AsyncMock(return_value=None)):
            await self.service._run_image_job(event, job)
        # 首次请求已发生；校验要求确认后不再发第二次请求，也不改姿势。
        self.assertEqual(self.sent_prompts(), ["女孩仰躺在床上看书"])
        self.service.prompt_text.complete.assert_not_awaited()
        self.assertEqual(job["status"], "failed")
        failure = event.get_extra("_livinghello_image_failure")
        self.assertEqual(failure["kind"], "prompt_adjustment_required")
        self.assertTrue(failure["notified"])
        self.assertTrue(failure["adjustment_asked"])
        self.assertIn("还是这次就算了？", event.send.await_args.args[0].chain[0].text)
        self.assertIsNone(event.get_extra("_livinghello_pending_image"))
        self.assertEqual(self.service.used(), 0)
        self.assertIsNone(self.service.quota_reason())

    async def test_rule_mapping_applies_only_on_the_retry(self):
        self.rules([{"id": "collar", "type": "token", "from": "neckline", "to": "collar"}])
        self.service.prompt_text.complete = AsyncMock(return_value=REVISE)
        self.service._request.side_effect = [http_failure(502, "{}"), (self.output, "cat")]
        event = fixtures.Event()
        with patch("images.guard_image_settings.asyncio.sleep", new=AsyncMock()):
            result = await self.service.generate(event, "a cat with a neckline", _execute=True)
        self.assertIn("照片已经拍好了", result)
        # 首次原句；失败后复用现有等义替换，已有可用改写就不再调用改词模型。
        self.assertEqual(self.sent_prompts(),
                         ["a cat with a neckline", "a cat with a collar"])
        self.service.prompt_text.complete.assert_not_awaited()

    async def test_cron_first_failure_retries_through_same_deferred_flow(self):
        fixtures.ImageGenerationTests.deferred_plugin(self)
        self.service.prompt_text.complete = AsyncMock(return_value=REVISE)
        self.service._request.side_effect = [
            http_failure(400, CONTENT_REJECTION), (self.output, "cat")]
        event = fixtures.Event(mid="cron:first-attempt")
        event.set_extra("cron_job", {"id": "first-attempt"})
        with patch("images.guard_image_settings.asyncio.sleep", new=AsyncMock()):
            result = await self.plugin.execute_deferred_image(event, "窗边的猫，眼神撩。")
        self.assertEqual(result["status"], "sent")
        self.assertEqual(self.sent_prompts(), ["窗边的猫，眼神撩。", "窗边的猫，眼神柔媚。"])
        # 定时任务复用同一条延迟投递出口，只发一次、只计一次额度。
        self.context.send_message.assert_awaited_once()
        self.assertEqual(self.service.used(), 1)

    async def test_cron_content_rejection_without_rewrite_stops_after_one_request(self):
        fixtures.ImageGenerationTests.deferred_plugin(self)
        self.service._request.side_effect = http_failure(400, CONTENT_REJECTION)
        event = fixtures.Event(mid="cron:no-rewrite")
        event.set_extra("cron_job", {"id": "no-rewrite"})
        result = await self.plugin.execute_deferred_image(event, "窗边的猫，眼神撩。")
        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["failure"]["kind"], "content_rejected")
        self.assertEqual(self.sent_prompts(), ["窗边的猫，眼神撩。"])
        self.context.send_message.assert_not_awaited()
        self.assertEqual(self.service.used(), 0)

    async def test_cron_review_needs_confirmation_stops_without_rewriting_pose(self):
        fixtures.ImageGenerationTests.deferred_plugin(self)
        self.pose_review_rules()
        self.service.prompt_text.complete = AsyncMock(return_value=json.dumps(
            {"changes_scene": True, "substitutions": []}, ensure_ascii=False))
        self.service._request.side_effect = http_failure(400, CONTENT_REJECTION)
        event = fixtures.Event(mid="cron:pose")
        event.set_extra("cron_job", {"id": "pose"})
        result = await self.plugin.execute_deferred_image(event, "女孩仰躺在床上看书")
        # 无人可确认：按现有策略停手，不自动改姿势、不发第二次请求、不通知。
        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["failure"]["kind"], "prompt_adjustment_required")
        self.assertEqual(self.sent_prompts(), ["女孩仰躺在床上看书"])
        self.service.prompt_text.complete.assert_not_awaited()
        self.context.send_message.assert_not_awaited()
        self.assertEqual(self.service.used(), 0)

    async def test_empty_image_is_first_failure_and_retries_once(self):
        self.service._request.side_effect = [
            EmptyImageError("生图响应中没有图片"), (self.output, "cat")]
        event = fixtures.Event()
        with patch("images.guard_image_settings.asyncio.sleep", new=AsyncMock()):
            result = await self.service.generate(event, "画猫", _execute=True)
        self.assertIn("照片已经拍好了", result)
        self.assertEqual(len(self.sent_prompts()), 2)
        await self.deliver(event)
        self.assertEqual(event.send.await_count, 1)
        self.assertEqual(self.service.used(), 1)

    async def test_two_empty_images_stop_without_sending(self):
        self.service.values["prompt_guard_retry_limit"] = 1
        self.service._request.side_effect = EmptyImageError("生图响应中没有图片")
        event = fixtures.Event()
        with patch("images.guard_image_settings.asyncio.sleep", new=AsyncMock()):
            await self.service.generate(event, "画猫", _execute=True)
        self.assertEqual(len(self.sent_prompts()), 2)
        self.assertIsNone(event.get_extra("_livinghello_pending_image"))
        event.send.assert_not_awaited()
        self.assertEqual(self.service.used(), 0)
        self.assertEqual(event.get_extra("_livinghello_image_failure")["kind"], "result_unknown")

    async def test_le_owned_promise_failure_still_hands_back_to_le(self):
        self.service.prompt_text.complete = AsyncMock(return_value=REVISE)
        self.service._request.side_effect = http_failure(400, CONTENT_REJECTION)
        event = fixtures.Event(mid="promise:le-owned")
        event.set_extra("livingemotion:promise_id", "p-one")
        event.set_extra("_livinghello_promise_image_owned", True)
        await self.service.generate(event, "窗边的猫，眼神撩。", _execute=True)
        # LE 耦合链路本来就有失败后的兜底：LH 只交回失败，不在内部重复实现改词重试。
        self.assertEqual(self.sent_prompts(), ["窗边的猫，眼神撩。"])
        self.service.prompt_text.complete.assert_not_awaited()
        self.assertEqual(event.get_extra("_livinghello_image_failure")["kind"], "content_rejected")


if __name__ == "__main__":
    unittest.main()
