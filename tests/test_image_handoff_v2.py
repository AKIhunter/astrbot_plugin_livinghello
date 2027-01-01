"""LH 2.11.26：451 策略拒绝、取消 pending 与启动 reconciliation。"""
import json
import unittest
from unittest.mock import AsyncMock, patch

import test_image_generation as fixtures
from images.guard_image_failure import http_failure


class ImageHandoffV2Tests(unittest.IsolatedAsyncioTestCase):
    setUp = fixtures.ImageGenerationTests.setUp

    def scope(self):
        return {
            "instance_id": "instance-one",
            "route": "test:group:one",
            "account_id": "user-one",
            "scene_kind": "group",
            "scene_id": "group-one",
        }

    def receipt(self, request_id):
        with self.service._connect() as db:
            row = db.execute(
                "SELECT payload FROM image_receipts WHERE request_id=?", (request_id,)).fetchone()
        return json.loads(row[0]) if row else None

    async def test_451_policy_rejected_does_not_retry_same_prompt(self):
        self.service.values["prompt_guard_retry_limit"] = 5
        self.service._request.side_effect = http_failure(
            451, '{"error":{"code":"content_safety"}}')
        event = fixtures.Event()
        await self.service.generate(event, "猫", _execute=True)
        self.assertEqual(self.service._request.await_count, 1)
        failure = event.get_extra("_livinghello_image_failure")
        self.assertEqual(failure["kind"], "content_rejected")
        self.assertEqual(failure["failure_class"], "policy_rejected")
        self.assertEqual(failure["provider_status"], 451)
        self.assertEqual(failure["provider_code"], "content_safety")
        self.assertEqual(failure["handoff_version"], 2)
        self.assertEqual(failure["prompt_retry_count"], 0)

    async def test_cancel_persists_pending_and_hands_off_once(self):
        event = fixtures.Event(mid="cancel-1")
        event.set_extra("livingemotion:context", self.scope())
        event.set_extra("_livinghello_image_binding", {"request_id": "cancel-req"})
        job = dict(prompt="猫", use_reference=False, status="running")
        self.service.image_progress(event, request_id="cancel-req", upstream_requested=True)
        self.service.save_receipt(event, {
            "request_id": "cancel-req", "prompt": "猫", "use_reference": False,
            "kind": "result_unknown", "reason": "执行中断，未确认结果"}, "unknown")
        receipt = {"status": "accepted", "task_status": "scheduled", "promise_id": "p-one"}
        with patch("images.guard_image_settings.image_followup",
                   AsyncMock(return_value=receipt)) as hook:
            await self.service._handoff_interrupted(
                event, job, reason="plugin_reload")
            await self.service._handoff_interrupted(
                event, job, reason="plugin_reload")
        hook.assert_awaited_once()
        payload = self.receipt("cancel-req")
        self.assertEqual(payload["handoff_state"], "accepted")
        self.assertEqual(payload["handoff_promise_id"], "p-one")
        self.assertEqual(payload["handoff_version"], 2)
        event.send.assert_not_awaited()

    async def test_reconcile_pending_handoff_uses_stored_context(self):
        event = fixtures.Event(mid="pending-1")
        event.set_extra("livingemotion:context", self.scope())
        job = dict(prompt="猫", use_reference=False)
        failure = self.service._image_failure(event, job, "result_unknown")
        self.service.save_receipt(event, failure, "unknown")
        self.service.update_receipt_handoff(
            failure["request_id"], "pending", **failure)
        receipt = {"status": "accepted", "task_status": "scheduled", "promise_id": "p-two"}
        with patch.object(self.service, "_handoff_event", return_value=event), \
                patch("images.guard_image_settings.image_followup",
                      AsyncMock(return_value=receipt)) as hook:
            await self.service.reconcile_handoffs()
        hook.assert_awaited_once()
        payload = self.receipt(failure["request_id"])
        self.assertEqual(payload["handoff_state"], "accepted")
        self.assertEqual(payload["handoff_promise_id"], "p-two")

    async def test_independent_mode_cancel_stays_silent(self):
        event = fixtures.Event(mid="independent-1")
        event.set_extra("_livinghello_image_binding", {"request_id": "independent-req"})
        job = dict(prompt="猫", use_reference=False, status="running")
        self.service.image_progress(event, request_id="independent-req", upstream_requested=True)
        self.service.save_receipt(event, {
            "request_id": "independent-req", "prompt": "猫", "use_reference": False,
            "kind": "result_unknown", "reason": "执行中断，未确认结果"}, "unknown")
        with patch("images.guard_image_settings.image_followup", AsyncMock()) as hook:
            await self.service._handoff_interrupted(
                event, job, reason="plugin_reload")
        hook.assert_not_awaited()
        payload = self.receipt("independent-req")
        self.assertEqual(payload["handoff_state"], "disabled")
        event.send.assert_not_awaited()

    async def test_bound_promise_auto_retry_flag_uses_repairable_failure(self):
        # 绑定已有承诺时 LH 自己决定 auto_prompt_retry：描述无效的 provider_error
        # 与内容类同口径；鉴权类不标记。
        cases = (("invalid_request_error", "invalid_request_error", True),
                 ("invalid_api_key", "invalid_request_error", False),
                 ("invalid_request_error", "", True))
        for code, error_type, expected in cases:
            with self.subTest(code=code, error_type=error_type):
                event = fixtures.Event(mid=f"bound-{code}-{error_type}")
                event.set_extra("_livinghello_requested_promise", "promise-bound")
                failure = self.service._image_failure(
                    event, dict(prompt="猫", use_reference=False), "provider_error",
                    provider_code=code, error_type=error_type)
                self.assertEqual(bool(failure.get("auto_prompt_retry")), expected)
