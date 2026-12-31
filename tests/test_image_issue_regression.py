"""Issue #1 的有限重试、混合预算和灰名单静默；仅假上游，无付费请求。"""
import asyncio
import json
import unittest
from unittest.mock import AsyncMock, patch

from gate.guard_message_policy import MessagePolicy
from images.guard_image_failure import ImageRequestError, http_failure, payload_failure
from images.guard_image_settings import IMAGE_EVENT
import test_image_generation as fixtures


class ImageIssueTests(unittest.IsolatedAsyncioTestCase):
    setUp = fixtures.ImageGenerationTests.setUp

    async def test_failure_matrix_keeps_request_and_quota_bounds(self):
        self.service.values["prompt_guard_retry_limit"] = 5
        # 总尝试次数 = 1 + prompt_guard_retry_limit；内容拒绝无改写、
        # 鉴权/参数错误和无证据未知结果不重试。
        cases = (
            (http_failure(400, '{"error":{"code":"content_policy_violation"}}'), 1),
            (http_failure(429, "{}"), 6),
            (http_failure(401, "{}"), 1),
            (payload_failure(200, {"error": {"type": "upstream_error"}}), 6),
            (payload_failure(200, {"error": {"message": "unknown"}}), 1),
            (asyncio.TimeoutError(), 6),
        )
        for index, (failure, attempts) in enumerate(cases):
            with self.subTest(failure=type(failure).__name__, attempts=attempts):
                self.service.values["daily_limit"] = 10
                self.service._request.reset_mock()
                self.service._request.side_effect = failure
                event = fixtures.Event(mid=f"failure-{index}")
                with patch("images.guard_image_settings.asyncio.sleep", new=AsyncMock()):
                    await self.service.generate(event, "cat", _execute=True)
                self.assertEqual(self.service._request.await_count, attempts)
                self.assertEqual(self.service.used(), 0)
                self.assertIsNone(self.service.quota_reason())
                event.send.assert_not_awaited()
                self.assertIsNone(event.get_extra("_livinghello_pending_image"))

    async def test_first_failure_retries_once_and_succeeds_without_new_task(self):
        # 首次按原文请求超时；校验不改词，只按原描述再请求一次并走同一投递流程。
        self.service._request.side_effect = [asyncio.TimeoutError(), (self.output, "cat")]
        event = fixtures.Event()
        with patch("images.guard_image_settings.asyncio.sleep", new=AsyncMock()):
            result = await self.service.generate(event, "cat", _execute=True)
        self.assertIn("照片已经拍好了", result)
        self.assertEqual(self.service._request.await_count, 2)
        self.assertEqual(self.service.used(), 0)
        self.assertIsNotNone(event.get_extra("_livinghello_pending_image"))
        self.assertIsNone(event.get_extra("_livinghello_image_failure"))
        await fixtures.ImageGenerationTests.deliver(self, event)
        self.assertEqual(self.service.used(), 1)

    async def test_cancel_propagates_without_retry(self):
        self.service._request.side_effect = asyncio.CancelledError()
        event = fixtures.Event()
        token = IMAGE_EVENT.set(event)
        try:
            with patch("images.guard_image_settings.asyncio.sleep", new=AsyncMock()) as delay:
                with self.assertRaises(asyncio.CancelledError):
                    await self.service._request_with_retry(
                        self.service.values, self.service.connection(self.service.values), "cat", None)
            self.service._request.assert_awaited_once()
            delay.assert_not_awaited()
            event.send.assert_not_awaited()
        finally:
            IMAGE_EVENT.reset(token)

    async def test_revision_is_written_back_to_wire_prompt(self):
        self.service.values["prompt_guard_retry_limit"] = 5
        prompt = "窗边的猫，微微抬头看镜头，眼神撩。"
        event = fixtures.Event()
        guarded = self.service._prepare_guarded_prompt(
            event, self.service.values, self.service.connection(self.service.values), prompt)
        event.set_extra("_livinghello_prompt_guard", guarded)
        self.service.prompt_text.complete = AsyncMock(return_value=json.dumps({
            "changes_scene": False,
            "substitutions": [{"from": "眼神撩", "to": "眼神柔媚"}],
        }, ensure_ascii=False))
        rejection = http_failure(400, '{"error":{"code":"content_policy_violation"}}')
        self.service._request.side_effect = [rejection, (self.output, "cat")]
        token = IMAGE_EVENT.set(event)
        try:
            with patch("images.guard_image_settings.asyncio.sleep", new=AsyncMock()):
                await self.service._request_with_retry(
                    self.service.values, self.service.connection(self.service.values), prompt, None)
        finally:
            IMAGE_EVENT.reset(token)
        self.assertEqual(self.service._request.await_count, 2)
        second = self.service._request.await_args_list[1].args[2]
        self.assertIn("眼神柔媚", second)
        self.assertNotIn("眼神撩", second)
        self.assertIn("眼神柔媚", event.get_extra("_livinghello_prompt_guard")["styled_prompt"])

    async def test_scene_changing_revision_is_not_applied(self):
        self.service.values["prompt_guard_retry_limit"] = 5
        prompt = "仰躺在床上，双腿分开。"
        event = fixtures.Event()
        guarded = self.service._prepare_guarded_prompt(
            event, self.service.values, self.service.connection(self.service.values), prompt)
        event.set_extra("_livinghello_prompt_guard", guarded)
        self.service.prompt_text.complete = AsyncMock(return_value=json.dumps({
            "changes_scene": False,
            "substitutions": [{"from": "仰躺", "to": "侧躺"}],
        }, ensure_ascii=False))
        rejection = http_failure(400, '{"error":{"code":"content_policy_violation"}}')
        self.service._request.side_effect = [rejection, (self.output, "cat")]
        token = IMAGE_EVENT.set(event)
        try:
            with patch("images.guard_image_settings.asyncio.sleep", new=AsyncMock()):
                with self.assertRaises(ImageRequestError):
                    await self.service._request_with_retry(
                        self.service.values, self.service.connection(self.service.values), prompt, None)
        finally:
            IMAGE_EVENT.reset(token)
        # 会改变姿势的改写不采用，也不为同句重复发收费请求。
        self.service._request.assert_awaited_once()
        first = self.service._request.await_args_list[0].args[2]
        self.assertIn("仰躺", first)
        self.assertNotIn("侧躺", event.get_extra("_livinghello_prompt_guard")["styled_prompt"])

    async def test_gray_group_failure_guard_keeps_silent(self):
        policy = MessagePolicy({"message_graylist_groups": ["123"]})
        result = policy.check(platform="aiocqhttp", session_kind="group",
                              sender_id="456", group_id="123", explicit_call=False)
        self.assertEqual(result["reason"], "gray_silent")
        self.assertFalse(result["reply_allowed"])
        event = fixtures.Event()
        event.set_extra("_livinghello_delivery_blocked", not result["reply_allowed"])
        job = {"prompt": "cat", "use_reference": False}
        failure = self.service._image_failure(event, job, "provider_error")
        with patch("images.guard_image_settings.image_followup", new=AsyncMock()) as followup:
            await self.service._notify_image_failure(event, job, failure)
        event.send.assert_not_awaited()
        followup.assert_not_awaited()
        self.assertFalse(failure["notified"])
        self.service._request.assert_not_awaited()
