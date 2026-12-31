"""生图工具级超时：45 秒单次、重试次数取配置、最终 timeout 不是 unknown。"""
import asyncio
import json
import unittest
from unittest.mock import AsyncMock, patch

import test_image_generation as fixtures
from images.guard_image_failure import REASONS, http_failure
from images.guard_image_settings import (IMAGE_REQUEST_TIMEOUT_SECONDS,
                                         IMAGE_RETRY_BASE_SECONDS,
                                         IMAGE_TOOL_TIMEOUT_MARGIN_SECONDS,
                                         REFERENCE_PREFLIGHT_TIMEOUT)
from images.guard_image_text import TIMEOUT as PROMPT_TEXT_TIMEOUT_SECONDS
from images.guard_image_tool import GenerateImageTool

CONTENT_REJECTION = '{"error":{"code":"content_policy_violation"}}'
REVISE = json.dumps({"changes_scene": False,
                     "substitutions": [{"from": "眼神撩", "to": "眼神柔媚"}]},
                    ensure_ascii=False)


class ImageToolTimeoutTests(unittest.IsolatedAsyncioTestCase):
    setUp = fixtures.ImageGenerationTests.setUp

    def expected_tool_timeout(self, retries):
        return (IMAGE_REQUEST_TIMEOUT_SECONDS * (retries + 1)
                + (retries + 1) * PROMPT_TEXT_TIMEOUT_SECONDS
                + retries * IMAGE_RETRY_BASE_SECONDS
                + REFERENCE_PREFLIGHT_TIMEOUT
                + IMAGE_TOOL_TIMEOUT_MARGIN_SECONDS)

    def receipt(self, request_id):
        with self.service._connect() as db:
            row = db.execute(
                "SELECT status,payload FROM image_receipts WHERE request_id=?",
                (request_id,)).fetchone()
        self.assertIsNotNone(row)
        return row[0], json.loads(row[1])

    def assert_timeout_failure(self, failure):
        self.assertEqual((failure["kind"], failure["failure_class"]), ("timeout", "timeout"))
        self.assertEqual(failure["reason"], REASONS["provider_error"])
        self.assertNotEqual(failure["kind"], "result_unknown")
        self.assertNotEqual(failure["failure_class"], "result_unknown")

    async def run_timeouts(self, retries, *, event=None):
        self.service.values["daily_limit"] = 50
        self.service.values["prompt_guard_retry_limit"] = retries
        self.service._request = AsyncMock(side_effect=asyncio.TimeoutError())
        event = event or fixtures.Event()
        with patch("images.guard_image_settings.asyncio.sleep", new=AsyncMock()):
            result = await self.service.generate(event, "猫", _execute=True)
        return event, result

    async def test_tool_timeout_follows_prompt_retry_config(self):
        for retries in (0, 1, 2, 5):
            with self.subTest(retries=retries):
                self.service.values["prompt_guard_retry_limit"] = retries
                tool = GenerateImageTool(service=self.service)
                self.assertEqual(self.service.image_attempts(), retries + 1)
                self.assertAlmostEqual(tool.execution_timeout, self.expected_tool_timeout(retries))
                if retries:
                    self.assertGreater(tool.execution_timeout, 120)

    async def test_cached_tool_timeout_updates_with_config(self):
        from images.guard_image_settings import ImageSettings
        self.service.values["prompt_guard_retry_limit"] = 1
        tool = ImageSettings.ensure_tool(self.service)
        first = tool.execution_timeout
        self.service.values["prompt_guard_retry_limit"] = 4
        same = ImageSettings.ensure_tool(self.service)
        self.assertIs(same, tool)
        self.assertGreater(same.execution_timeout, first)
        self.assertAlmostEqual(same.execution_timeout, self.expected_tool_timeout(4))

    async def test_single_request_timeout_is_fixed_45_seconds(self):
        self.service.values["timeout_seconds"] = 240
        self.service.values["prompt_guard_retry_limit"] = 2
        self.service._request = AsyncMock(return_value=(self.output, "cat"))
        seen = []

        async def fake_wait_for(awaitable, timeout):
            seen.append(timeout)
            return await awaitable

        event = fixtures.Event()
        with patch("images.guard_image_settings.asyncio.wait_for", new=fake_wait_for):
            result = await self.service.generate(event, "猫", _execute=True)
        self.assertIn("照片已经拍好了", result)
        self.assertEqual(seen, [IMAGE_REQUEST_TIMEOUT_SECONDS])
        # 配置里的 timeout_seconds 不再是本次上游请求的等待值。
        self.assertNotEqual(seen[0], 240)

    async def test_all_attempts_fail_returns_explicit_timeout(self):
        event, result = await self.run_timeouts(2)
        # 配置 2 次重试 => 首次 + 2 次重试，共 3 次。
        self.assertEqual(self.service._request.await_count, 3)
        failure = event.get_extra("_livinghello_image_failure")
        self.assert_timeout_failure(failure)
        self.assertIsNone(event.get_extra("_livinghello_pending_image"))
        status, payload = self.receipt(failure["request_id"])
        self.assertEqual((status, payload["kind"], payload["failure_class"]),
                         ("failed", "timeout", "timeout"))
        self.assertIn("没有确认发送", result)
        self.assertEqual(self.service.used(), 0)
        event.send.assert_not_awaited()

    async def test_retry_config_1_and_n_drive_attempt_count(self):
        for retries in (1, 5):
            with self.subTest(retries=retries):
                event, _ = await self.run_timeouts(
                    retries, event=fixtures.Event(mid=f"timeout-{retries}"))
                self.assertEqual(self.service._request.await_count, retries + 1)
                self.assert_timeout_failure(event.get_extra("_livinghello_image_failure"))

    async def test_third_attempt_can_succeed(self):
        self.service.values["prompt_guard_retry_limit"] = 2
        self.service._request.side_effect = [
            asyncio.TimeoutError(), asyncio.TimeoutError(), (self.output, "cat")]
        event = fixtures.Event()
        with patch("images.guard_image_settings.asyncio.sleep", new=AsyncMock()):
            result = await self.service.generate(event, "猫", _execute=True)
        self.assertIn("照片已经拍好了", result)
        self.assertEqual(self.service._request.await_count, 3)
        self.assertIsNotNone(event.get_extra("_livinghello_pending_image"))
        self.assertIsNone(event.get_extra("_livinghello_image_failure"))

    async def test_failure_rewrite_retry_still_works(self):
        self.service.values["prompt_guard_retry_limit"] = 2
        self.service.prompt_text.complete = AsyncMock(return_value=REVISE)
        self.service._request.side_effect = [
            http_failure(400, CONTENT_REJECTION), (self.output, "cat")]
        event = fixtures.Event()
        with patch("images.guard_image_settings.asyncio.sleep", new=AsyncMock()):
            result = await self.service.generate(event, "窗边的猫，眼神撩。", _execute=True)
        self.assertIn("照片已经拍好了", result)
        self.service.prompt_text.complete.assert_awaited_once()
        self.assertEqual([call.args[2] for call in self.service._request.await_args_list],
                         ["窗边的猫，眼神撩。", "窗边的猫，眼神柔媚。"])
        pending = event.get_extra("_livinghello_pending_image")
        self.assertEqual(pending["effective_prompt"], "窗边的猫，眼神柔媚。")

    async def test_cron_path_returns_timeout_after_configured_attempts(self):
        fixtures.ImageGenerationTests.deferred_plugin(self)
        self.service.values["daily_limit"] = 50
        self.service.values["prompt_guard_retry_limit"] = 2
        self.service._request = AsyncMock(side_effect=asyncio.TimeoutError())
        event = fixtures.Event(mid="cron:timeout")
        event.set_extra("cron_job", {"id": "timeout"})
        with patch("images.guard_image_settings.asyncio.sleep", new=AsyncMock()):
            result = await self.plugin.execute_deferred_image(event, "猫")
        self.assertEqual(self.service._request.await_count, 3)
        self.assertEqual(result["status"], "failed")
        self.assert_timeout_failure(result["failure"])
        self.context.send_message.assert_not_awaited()
        self.assertEqual(self.service.used(), 0)

    async def test_le_promise_path_returns_timeout_after_configured_attempts(self):
        self.service.values["daily_limit"] = 50
        self.service.values["prompt_guard_retry_limit"] = 2
        self.service._request = AsyncMock(side_effect=asyncio.TimeoutError())
        event = fixtures.Event(mid="promise:timeout")
        event.set_extra("livingemotion:promise_id", "p-timeout")
        event.set_extra("_livinghello_promise_image_owned", True)
        event.set_extra("_livinghello_requested_promise", "p-timeout")
        with patch("images.guard_image_settings.image_result",
                   AsyncMock(return_value={"status": "bound"})), patch(
                "images.guard_image_settings.asyncio.sleep", new=AsyncMock()):
            result = await self.service.generate(event, "猫", _execute=True)
        self.assertEqual(self.service._request.await_count, 3)
        failure = event.get_extra("_livinghello_image_failure")
        self.assert_timeout_failure(failure)
        self.assertEqual(failure["promise_id"], "p-timeout")
        status, payload = self.receipt(failure["request_id"])
        self.assertEqual((status, payload["kind"], payload["failure_class"]),
                         ("failed", "timeout", "timeout"))
        self.assertEqual(payload["promise_id"], "p-timeout")
        self.assertIn("没有确认发送", result)
        self.assertIsNone(event.get_extra("_livinghello_pending_image"))
        self.assertEqual(self.service.used(), 0)
        event.send.assert_not_awaited()


if __name__ == "__main__":
    unittest.main()
