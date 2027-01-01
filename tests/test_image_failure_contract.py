"""失败分类、普通/到期交接与本地 HTTP；不请求真实图片服务。"""
import asyncio
import importlib.util
import json
import unittest
from unittest.mock import AsyncMock, patch

import test_image_generation as fixtures
from images.guard_image_failure import (describe_failure, http_failure, payload_failure,
                                        prompt_repairable, REASONS)
from images.guard_image_settings import ImageQuotaError, model_fault_worth_alert
from main import Main


class FailureClassificationTests(unittest.TestCase):
    def test_content_policy_is_explicit(self):
        self.assertEqual(http_failure(400, '{"error":{"code":"content_policy_violation"}}').kind,
                         "content_rejected")

    def test_rate_limit_is_not_content_rejection(self):
        self.assertEqual(http_failure(429, '{"error":{"message":"content policy"}}').kind,
                         "rate_limited")

    def test_other_client_errors_require_settings_check(self):
        for status in (400, 401, 403, 404):
            with self.subTest(status=status):
                self.assertEqual(http_failure(status, "untrusted body").kind, "provider_error")

    def test_server_errors_remain_unknown(self):
        for body in ("not-json", "[]", '{"error":null}'):
            with self.subTest(body=body):
                self.assertEqual(http_failure(503, body).kind, "result_unknown")

    def test_prompt_repairable_provider_error_requires_repair_identifier(self):
        # 上游明确说描述/参数无效（含 200+invalid_request_error「请修改提示词后重试」）才可改写重试；
        # 鉴权、模型不存在、无标识的 4xx 改词也解决不了。
        for body, expected in (
                ('{"error":{"type":"invalid_request_error","message":"请修改提示词后重试"}}', True),
                ('{"error":{"code":"invalid_request_error"}}', True),
                ('{"error":{"code":"invalid_parameter"}}', True),
                ('{"error":{"code":"model_not_found","type":"invalid_request_error"}}', False),
                ('{"error":{"code":"invalid_api_key","type":"invalid_request_error"}}', False),
                ('{"error":{"type":"authentication_error"}}', False)):
            for status in (200, 400):
                with self.subTest(status=status, body=body):
                    exc = http_failure(status, body)
                    self.assertEqual(exc.kind, "provider_error")
                    self.assertEqual(prompt_repairable(exc), expected)
        # 没有可识别标识的 4xx 是 provider_error，但无改词依据；200 同类错误体归未知结果。
        for status, body, kind in (
                (400, '{"error":{"message":"no identifier"}}', "provider_error"),
                (400, "untrusted body", "provider_error"),
                (200, '{"error":{"message":"no identifier"}}', "result_unknown")):
            with self.subTest(status=status, body=body):
                exc = http_failure(status, body)
                self.assertEqual(exc.kind, kind)
                self.assertFalse(prompt_repairable(exc))
        self.assertFalse(prompt_repairable(
            http_failure(451, '{"error":{"code":"content_safety"}}')))
        self.assertFalse(prompt_repairable(
            http_failure(429, '{"error":{"code":"rate_limit_exceeded"}}')))

    def test_timeout_and_pre_request_error_have_distinct_outcomes(self):
        self.assertEqual(describe_failure(asyncio.TimeoutError(), requested=True)[0], "result_unknown")
        self.assertEqual(describe_failure(ValueError(), requested=False)[0], "provider_error")
        self.assertTrue(all(not any(word in reason for word in ("任务", "接口", "待办", "服务"))
                            for reason in REASONS.values()))

    def test_success_status_error_body_keeps_failure_kind(self):
        cases = (
            ({"code": "content_policy_violation"}, "content_rejected"),
            ({"code": "rate_limit_exceeded"}, "rate_limited"),
            ({"code": "model_not_found", "type": "invalid_request_error"}, "provider_error"),
            ({"code": "upstream_timeout"}, "result_unknown"),
        )
        for status in (200, 201):
            for error, expected in cases:
                with self.subTest(status=status, error=error):
                    with self.assertRaises(fixtures.NativeReplyError) as raised:
                        fixtures.ImageSettings.extract({"error": error}, status=status)
                    self.assertEqual(describe_failure(raised.exception, requested=True)[0], expected)
                    self.assertEqual(raised.exception.code, error["code"])
                    self.assertEqual(raised.exception.status, status)

    def test_alert_gate_keeps_business_failures_quiet_and_reports_real_errors(self):
        # 上游 5xx、带错误码的未知结果和超时都是真实模型失败，需要私聊告警。
        for exc in (payload_failure(503, None),
                    payload_failure(503, {"error": {"code": "server_error"}}),
                    payload_failure(200, {"error": {"code": "upstream_timeout"}}),
                    asyncio.TimeoutError()):
            with self.subTest(exc=exc):
                self.assertTrue(model_fault_worth_alert(exc))
        # 内容审核、额度不足、无错误证据的未知结果按业务预期处理，不重复告警。
        for exc in (payload_failure(451, {"error": {"code": "content_policy_violation"}}),
                    payload_failure(200, {"error": None}),
                    ImageQuotaError("quota_exhausted")):
            with self.subTest(exc=exc):
                self.assertFalse(model_fault_worth_alert(exc))

    def test_error_diagnostics_never_include_body_or_credentials(self):
        for value in ("sk-fixture-sensitive", "https://example.invalid/secret", "raw\nbody", "x" * 81):
            with self.subTest(value=value):
                failure = payload_failure(200, {"error": {
                    "code": value, "type": value, "message": value}})
                self.assertEqual(failure.code, "")
                self.assertEqual(failure.error_type, "")
                self.assertNotIn(value, str(failure))


class ImageFailureFlowTests(unittest.IsolatedAsyncioTestCase):
    setUp = fixtures.ImageGenerationTests.setUp

    async def test_policy_error_never_invokes_repair_or_second_image_request(self):
        for index, (status, error) in enumerate(((200, {"type": "content_filter"}),
                                                 (400, {"code": "content_safety"}),
                                                 (400, {"code": "policy_rejected"}),
                                                 (451, {}))):
            event = fixtures.Event(mid=f"policy-{index}")
            self.service._request.reset_mock()
            self.service._request.side_effect = payload_failure(status, {"error": error})
            self.service.prompt_text.complete = AsyncMock()
            with patch.object(self.service.direction, "select", return_value=("test", [], [])):
                await self.service.generate(event, "蓝色窗帘", _execute=True)
            self.assertEqual(event.get_extra("_livinghello_image_failure")["failure_class"], "policy_rejected")
            self.service._request.assert_awaited_once()
            self.service.prompt_text.complete.assert_not_awaited()

    async def test_content_policy_violation_is_repairable_but_hard_safety_is_policy(self):
        # 400/200 的 content_policy_violation 按内容拒绝处理，可走规则/改词重试；
        # 451 与明确 content_safety/content_filter 仍是不可自动改写的策略拒绝。
        for status, body in (
                (400, '{"error":{"code":"content_policy_violation"}}'),
                (200, '{"error":{"code":"content_policy_violation"}}'),
                (400, '{"error":{"type":"content_policy_violation"}}')):
            with self.subTest(status=status, body=body):
                exc = payload_failure(status, json.loads(body))
                self.assertEqual((exc.kind, exc.failure_class),
                                 ("content_rejected", "content_rejected"))
        for status, body in (
                (451, '{"error":{"code":"content_policy_violation"}}'),
                (451, '{"error":{}}'),
                (400, '{"error":{"code":"content_safety"}}'),
                (400, '{"error":{"code":"content_filter"}}'),
                (400, '{"error":{"code":"policy_rejected"}}'),
                (200, '{"error":{"type":"content_filter"}}')):
            with self.subTest(status=status, body=body):
                exc = payload_failure(status, json.loads(body))
                self.assertEqual((exc.kind, exc.failure_class),
                                 ("content_rejected", "policy_rejected"))

    async def test_deferred_content_policy_violation_retries_with_replacement_rule(self):
        # 复现 b650：400 content_policy_violation 先按规则表替换再请求，第二次成功。
        self.plugin._livinghello_detached_enabled = True
        self.plugin.get_deferred_image_contract = lambda: Main.get_deferred_image_contract(self.plugin)
        self.service.values["prompt_guard_retry_limit"] = 5
        self.service.prompt_text = None
        (self.plugin.data_dir / "image_prompt_rules.json").write_text(json.dumps({
            "version": 1, "rules": [
                {"id": "knee", "type": "token", "from": "双膝分开跪坐", "to": "一条腿自然屈起跪坐",
                 "requires_confirmation": True,
                 "notice": "该写法实测易被拒，规则已给出验证过的替代写法，自动采用。"}]},
            ensure_ascii=False), encoding="utf-8")
        calls = []

        async def request(values, connection, prompt, reference):
            calls.append(prompt)
            if "双膝分开跪坐" in prompt:
                raise http_failure(400, json.dumps({"error": {
                    "code": "content_policy_violation", "type": "invalid_request_error"}}))
            return (self.output, "")

        self.service._request = request
        event = fixtures.Event()
        result = await Main.generate_deferred_image(
            self.plugin, event, "她双膝分开跪坐，白布幕前。", reference=(self.output.read_bytes(), "image/png"))
        self.assertEqual(result["status"], "generated")
        self.assertEqual(len(calls), 2)
        self.assertIn("双膝分开跪坐", calls[0])
        self.assertIn("一条腿自然屈起跪坐", calls[1])
        self.assertEqual(event.get_extra("_livinghello_prompt_retry_count"), 1)

    async def test_deferred_content_rejection_returns_structure_without_sending(self):
        self.plugin._livinghello_detached_enabled = True
        self.plugin.get_deferred_image_contract = lambda: Main.get_deferred_image_contract(self.plugin)
        self.service.values["prompt_guard_retry_limit"] = 5
        self.service._request.side_effect = http_failure(
            400, '{"error":{"code":"content_policy_violation"}}')
        event = fixtures.Event()
        reference = (self.output.read_bytes(), "image/png")
        result = await Main.generate_deferred_image(self.plugin, event, "猫", reference=reference)
        self.assertEqual(self.service._request.await_args.args[-1], reference)
        self.assertTrue(result["failure"]["use_reference"])
        self.assertEqual(result["failure"]["failure_class"], "content_rejected")
        self.assertEqual(result["status"], "failed")
        self.assertEqual(result["failure"]["kind"], "content_rejected")
        # 明确拒绝且没有可用改写时不重复请求，只交接一次失败。
        self.assertEqual(self.service._request.await_count, 1)
        event.send.assert_not_awaited()

    async def test_deferred_timeout_is_unknown(self):
        self.plugin.get_deferred_image_contract = lambda: Main.get_deferred_image_contract(self.plugin)
        self.service._request.side_effect = asyncio.TimeoutError()
        result = await Main.generate_deferred_image(self.plugin, fixtures.Event(), "猫")
        self.assertEqual(result["status"], "unknown")
        self.assertEqual(result["failure"]["kind"], "result_unknown")
        self.assertEqual(result["failure"]["failure_class"], "result_unknown")
        self.assertEqual(result["failure"]["exception_type"], "TimeoutError")
        self.assertTrue(result["failure"]["requested"])
        self.service._request.assert_awaited_once()

    async def test_synchronous_failure_notice_only_hands_off_once(self):
        event = fixtures.Event()
        event.result = event.chain_result([])
        self.service._request.side_effect = http_failure(
            400, '{"error":{"code":"content_policy_violation"}}')
        await self.service.generate(event, "猫")
        with patch("images.guard_image_settings.image_followup", AsyncMock(return_value=None)) as handoff:
            await Main.deliver_pending_image(self.plugin, event)
            await Main.deliver_pending_image(self.plugin, event)
        handoff.assert_awaited_once()
        event.send.assert_awaited_once()

    async def test_background_502_with_accepted_handoff_stays_silent(self):
        event = fixtures.Event()
        self.service._request.side_effect = http_failure(502, "offline-upstream-error")
        job = dict(prompt="猫", use_reference=False, emotion=None, status="running")
        receipt = {"status": "accepted", "task_status": "waiting"}
        with patch("images.guard_image_settings.image_followup",
                   AsyncMock(return_value=receipt)) as handoff:
            await self.service._run_image_job(event, job)
            await self.service._notify_image_failure(
                event, job, event.get_extra("_livinghello_image_failure"))
        self.service._request.assert_awaited_once()
        event.send.assert_not_awaited()
        handoff.assert_awaited_once()
        self.assertEqual(job["status"], "unknown")
        self.assertEqual(job["followup"], receipt)

    async def test_all_failure_kinds_keep_one_notice_after_handoff(self):
        for kind in REASONS:
            for receipt in (None, {"status": "accepted", "task_status": "waiting"},
                            {"status": "accepted", "task_status": "scheduled"}):
                with self.subTest(kind=kind, receipt=receipt):
                    event = fixtures.Event()
                    job = dict(prompt="猫", use_reference=False, emotion=None)
                    failure = self.service._image_failure(event, job, kind)
                    with patch("images.guard_image_settings.image_followup",
                               AsyncMock(return_value=receipt)) as handoff:
                        await self.service._notify_image_failure(event, job, failure)
                        await self.service._notify_image_failure(event, job, failure)
                    handoff.assert_awaited_once()
                    if receipt:
                        # 交接成功：LH 完全静默，由 LE 说明；notified 不再参与版本判断。
                        event.send.assert_not_awaited()
                        self.assertFalse(failure["notified"])
                        self.assertEqual(failure["handoff_state"], "accepted")
                        self.assertFalse(failure["adjustment_asked"])
                    else:
                        event.send.assert_awaited_once()
                        self.assertTrue(failure["notified"])
                        self.assertEqual(failure["handoff_state"], "failed")
                        self.assertEqual(failure["adjustment_asked"], kind in {
                            "content_rejected", "prompt_too_long", "prompt_adjustment_required"})
                        notice = event.send.await_args.args[0].chain[0].text
                        self.assertEqual("还是这次就算了？" in notice, failure["adjustment_asked"])
                        self.assertNotIn("重新给你", notice)
        self.service._request.assert_not_awaited()

    async def test_failed_handoff_and_send_never_claims_notified(self):
        for result in (False, OSError("offline-send")):
            with self.subTest(result=type(result).__name__):
                event = fixtures.Event()
                if isinstance(result, Exception):
                    event.send.side_effect = result
                else:
                    event.send.return_value = result
                job = dict(prompt="猫", use_reference=False, emotion=None)
                failure = self.service._image_failure(event, job, "result_unknown")
                with patch("images.guard_image_settings.image_followup", AsyncMock()) as handoff:
                    await self.service._notify_image_failure(event, job, failure)
                    await self.service._notify_image_failure(event, job, failure)
                event.send.assert_awaited_once()
                handoff.assert_awaited_once()
                self.assertFalse(failure["notified"])

    async def test_cron_failure_does_not_create_second_handoff(self):
        event = fixtures.Event()
        event.result = event.chain_result([])
        event.set_extra("cron_job", True)
        self.service._image_failure(event, dict(prompt="猫", use_reference=False), "content_rejected")
        with patch("images.guard_image_settings.image_followup", AsyncMock()) as handoff:
            await Main.deliver_pending_image(self.plugin, event)
        handoff.assert_not_awaited()
        event.send.assert_not_awaited()

    async def test_quota_prepare_is_classified_without_paid_request(self):
        self.plugin._livinghello_detached_enabled = True
        self.service.values["daily_limit"] = 0
        event = fixtures.Event()
        await self.service.generate(event, "猫")
        self.assertEqual(event.get_extra("_livinghello_image_job")["status"], "quota")
        self.assertEqual(event.get_extra("_livinghello_image_failure")["kind"], "quota_exhausted")
        self.service._request.assert_not_awaited()
        self.assertEqual(self.service.used(), 0)


@unittest.skipUnless(importlib.util.find_spec("aiohttp"), "HTTP协议测试需宿主已有aiohttp")
class ImageFailureHttpTests(unittest.IsolatedAsyncioTestCase):
    # 只复用本地 HTTP 服务，不重复继承原回归用例。
    setUp = fixtures.ImageGenerationTests.setUp
    asyncSetUp = fixtures.ImageHttpTests.asyncSetUp
    asyncTearDown = fixtures.ImageHttpTests.asyncTearDown

    async def test_controlled_rejection_through_both_protocols(self):
        self.response_payload = {"error": {"code": "content_policy_violation",
                                         "message": "untrusted-upstream-body"}}
        self.service.values["daily_limit"] = 10
        self.service.values["prompt_guard_retry_limit"] = 5
        self.service._request = lambda *args: fixtures.ImageSettings._request(self.service, *args)
        self.service.connection = lambda _: (self.base, "fixture-key", "image-model")
        for status in (200, 201, 400):
            self.http_status = status
            for protocol in ("images", "chat_images"):
                with self.subTest(status=status, protocol=protocol):
                    event = fixtures.Event(mid=f"{status}-{protocol}")
                    self.service.values["protocol"] = protocol
                    with patch("images.guard_image_settings.emit") as trace:
                        response = await self.service.generate(event, "猫")
                    self.assertEqual(event.get_extra("_livinghello_image_failure")["kind"],
                                     "content_rejected")
                    api_states = [call.args[2] for call in trace.call_args_list
                                  if len(call.args) > 2 and call.args[1] == "image_api"]
                    self.assertIn("failed", api_states)
                    self.assertNotIn("success", api_states)
                    self.assertNotIn("untrusted-upstream-body", response)
        # 两个协议×三个回合，明确内容拒绝每回合只请求一次（没有可用改写）。
        self.assertEqual(len(self.received), 6)
        # 每个任务只预占一次本地额度。
        self.assertEqual(self.service.used(), 0)
