"""闸门权威性回归：静默不启动主模型，放行后禁止 NO_REPLY 无声收尾。"""
import asyncio
import json
import re
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import AsyncMock

from input.guard_fragments import FragmentWait
from main import FORCED_REPLY_TEXT
from reply.guard_reasoning_retry import KEY as RETRY_KEY, REQUEST_KEY
from reply.guard_reply_health import NO_REPLY_TOKEN, ReplyHealth
from test_fragment_wait import FragmentEvent, request
from test_gate import FakeProvider, gate_config, plugin
from test_reply_delivery import Event


def reply_output(score=65, reason="continuation"):
    return json.dumps(dict(act="reply", conf=score, understood=True,
                           reason=reason, ground="none"))


def silent_output(reason="others_talking"):
    return json.dumps(dict(act="silent", conf=20, understood=True,
                           reason=reason, ground="none"))


REQUEST_ID = "a" * 32


def response(text="", reasoning="", role="assistant"):
    return SimpleNamespace(
        completion_text=text, reasoning_content=reasoning, role=role,
        tools_call_name=[], tools_call_ids=[], result_chain=None,
    )


class GateAuthorityBase(unittest.IsolatedAsyncioTestCase):
    provider_text = reply_output()

    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.provider = FakeProvider(self.provider_text)
        self.guard = plugin(
            gate_config(participation_confidence_threshold=40),
            self.provider,
        )
        self.guard.data_dir = Path(directory.name)
        self.guard.context.get_config = lambda: {"admins_id": ["9001"]}
        self.sent = []

        async def send(route, chain):
            self.sent.append((route, chain))
            return True

        self.guard.context.send_message = send
        self.health = self.guard.reply_health = ReplyHealth(self.guard)
        self.addAsyncCleanup(self.health.close)

        async def close_runtime():
            fragments = getattr(self.guard, "fragment_wait", None)
            if fragments is not None:
                await fragments.close()
            trace = getattr(self.guard, "request_trace", None)
            if trace is not None:
                await trace.close()

        self.addAsyncCleanup(close_runtime)

    def make_event(self, sender="123"):
        event = Event()
        event.unified_msg_origin = "qq-bot:GroupMessage:1001"
        event.get_platform_id = lambda: "qq-bot"
        event.get_platform_name = lambda: "aiocqhttp"
        event.get_sender_id = lambda: sender
        # Event 默认模拟 @ 直通；普通群聊闸门用例必须走参与判定。
        event.is_at_or_wake_command = False
        event.set_extra("_livinghello_request_id", REQUEST_ID)
        return event

    async def drain_alerts(self):
        for _ in range(6):
            tasks = set(getattr(self.guard, "_model_fault_tasks", set()))
            # 只等告警任务；ReplyHealth 还有长生命周期的 watchdog。
            for task in list(getattr(self.health, "tasks", set())):
                coro = getattr(task, "get_coro", lambda: None)()
                if getattr(coro, "__name__", "") == "model_fault":
                    tasks.add(task)
            tasks = {task for task in tasks if not task.done()}
            if not tasks:
                return
            await asyncio.gather(*tasks, return_exceptions=True)


class GateAuthorityFlowTests(GateAuthorityBase):
    async def test_coalesce_skips_when_host_request_already_started(self):
        event = self.make_event()
        event.set_extra("_livinghello_llm_requested", True)
        results = [item async for item in self.guard.coalesce_message_fragments(event)]
        self.assertEqual(results, [])

    async def test_gate_pass_marks_authority_and_forbids_no_reply(self):
        event = self.make_event()
        req = request()
        await self.guard.guard_llm_request(event, req)

        self.assertFalse(event.stopped)
        self.assertTrue(event.get_extra("_livinghello_gate_authority"))
        self.assertTrue(event.get_extra("_livinghello_llm_requested"))
        self.assertIs(event.get_extra("_livinghello_provider_request"), req)
        parts = [part.text for part in req.extra_user_content_parts]
        self.assertTrue(any("禁止返回[[ASTRBOT_NO_REPLY]]" in text for text in parts))
        self.assertFalse(any("只返回[[ASTRBOT_NO_REPLY]]" in text for text in parts))

    async def test_gate_silent_stops_without_model_or_alert(self):
        self.provider.text = silent_output()
        event = self.make_event()
        req = request()
        await self.guard.guard_llm_request(event, req)

        self.assertTrue(event.stopped)
        self.assertFalse(event.get_extra("_livinghello_gate_authority"))
        self.assertFalse(event.get_extra("_livinghello_reply_approved"))
        await self.drain_alerts()
        self.assertEqual(self.sent, [])
        self.assertEqual(req.extra_user_content_parts, [])

    async def test_gate_error_stops_model_and_alerts_admin(self):
        self.provider.text = TimeoutError("upstream timed out")
        event = self.make_event()
        req = request()
        await self.guard.guard_llm_request(event, req)

        self.assertTrue(event.stopped)
        self.assertFalse(event.get_extra("_livinghello_gate_authority"))
        self.assertFalse(event.get_extra("_livinghello_reply_approved"))
        self.assertEqual(req.extra_user_content_parts, [])
        await self.drain_alerts()

        self.assertEqual(len(self.sent), 1)
        route, chain = self.sent[0]
        text = chain.chain[0].text
        self.assertEqual(route, "qq-bot:FriendMessage:9001")
        self.assertIn("【LivingHello】闸门异常", text)
        self.assertRegex(text, r"时间：\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}")
        self.assertIn("会话：群 1001", text)
        self.assertIn("发送者：123", text)
        self.assertIn("请求：" + REQUEST_ID, text)
        self.assertIn("主模型未启动", text)
        self.assertTrue(any(row.get("src") == "gate_error"
                            for row in self.guard.engine.log.ring))

    async def test_gate_error_alert_is_deduplicated(self):
        event = self.make_event()
        self.guard._alert_gate_failure(event, "timeout", stage="gate")
        await self.drain_alerts()
        self.guard._alert_gate_failure(event, "timeout", stage="gate")
        await self.drain_alerts()
        self.assertEqual(len(self.sent), 1)


class PreGateAuthorityTests(GateAuthorityBase):
    def setUp(self):
        super().setUp()
        self.guard.config.update(
            fragment_pre_gate_enabled=True,
            fragment_wait_seconds=3,
        )
        self.guard.fragment_wait = FragmentWait()

    def fragment_event(self):
        event = FragmentEvent("普通聊天")
        event.get_platform_id = lambda: "qq-bot"
        event.get_platform_name = lambda: "aiocqhttp"
        event.set_extra("_livinghello_request_id", "req-pre-gate")
        return event

    async def coalesce(self, event):
        return [item async for item in self.guard.coalesce_message_fragments(event)]

    async def test_pre_gate_silent_stops_before_main_model(self):
        self.provider.text = silent_output()
        event = self.fragment_event()
        await self.guard.observe_message_fragments(event)

        self.assertIsNone(event.get_extra("_livinghello_fragment_ticket"))
        self.assertEqual(event.get_extra("_livinghello_pre_gate"), "silence")
        self.assertEqual(await self.coalesce(event), [])
        self.assertTrue(event.stopped)
        await self.drain_alerts()
        self.assertEqual(self.sent, [])

    async def test_pre_gate_error_is_fail_closed_and_alerts_admin(self):
        self.provider.text = TimeoutError("pre gate timed out")
        event = self.fragment_event()
        await self.guard.observe_message_fragments(event)

        self.assertIsNone(event.get_extra("_livinghello_fragment_ticket"))
        self.assertEqual(event.get_extra("_livinghello_pre_gate"), "error")
        self.assertTrue(event.get_extra("_livinghello_pre_gate_error"))
        self.assertEqual(await self.coalesce(event), [])
        self.assertTrue(event.stopped)
        self.assertFalse(event.get_extra("_livinghello_gate_authority"))
        await self.drain_alerts()
        self.assertEqual(len(self.sent), 1)
        self.assertIn("【LivingHello】闸门异常", self.sent[0][1].chain[0].text)
        self.assertIn("发送者：alice", self.sent[0][1].chain[0].text)
        self.assertTrue(any(row.get("src") == "gate_error"
                            for row in self.guard.engine.log.ring))


class ForcedReplyTests(GateAuthorityBase):
    def setUp(self):
        super().setUp()
        self.event = self.make_event()
        self.event.set_extra("_livinghello_gate_authority", True)
        self.response = response(NO_REPLY_TOKEN, reasoning="图片没文字")

    async def test_gate_pass_no_reply_is_not_treated_as_silence(self):
        await self.guard.suppress_no_reply_and_track(self.event, self.response)

        self.assertEqual(self.response.completion_text, "")
        self.assertIsNone(self.event.get_extra("_livinghello_intentional_silence"))
        self.assertIsNone(self.event.get_extra("_livinghello_delivery_blocked"))
        self.assertEqual(self.event.get_extra("_livinghello_forced_reply"), "no_reply")

    async def test_gate_pass_no_reply_chain_is_cleared(self):
        self.response.result_chain = SimpleNamespace(
            chain=[SimpleNamespace(text=NO_REPLY_TOKEN)])
        await self.guard.suppress_no_reply_and_track(self.event, self.response)
        self.assertEqual(self.response.completion_text, "")
        self.assertEqual(self.response.result_chain.chain, [])
        self.assertEqual(self.event.get_extra("_livinghello_forced_reply"), "no_reply")

    async def test_gate_pass_no_reply_with_media_keeps_media(self):
        media = SimpleNamespace(url="https://example.invalid/test.png")
        self.response.result_chain = SimpleNamespace(
            chain=[SimpleNamespace(text=NO_REPLY_TOKEN), media])
        await self.guard.suppress_no_reply_and_track(self.event, self.response)
        self.assertEqual(self.response.completion_text, "")
        self.assertEqual(self.response.result_chain.chain[0].text, "")
        self.assertIs(self.response.result_chain.chain[1], media)
        self.assertEqual(self.event.get_extra("_livinghello_forced_reply"),
                         "no_reply_stripped")

    async def test_gate_pass_no_reply_is_rescued_by_existing_retry(self):
        await self.guard.suppress_no_reply_and_track(self.event, self.response)
        rescue = SimpleNamespace(text_chat=AsyncMock(
            return_value=SimpleNamespace(completion_text="补上的正文")))
        self.guard.context.get_provider_by_id = lambda _pid: rescue
        self.event.set_extra(REQUEST_KEY, SimpleNamespace(
            prompt="现在回我", contexts=[{"role": "user", "content": "现在回我"}],
            system_prompt="人设"))
        run_context = SimpleNamespace(
            messages=[SimpleNamespace(role="assistant", content=[])])

        self.assertTrue(await self.guard._reasoning_retry().recover(
            self.event, run_context, self.response))
        self.assertEqual(self.response.completion_text, "补上的正文")
        self.assertTrue(self.guard._visible_reply(self.response))
        self.assertEqual(self.event.get_extra(RETRY_KEY), "recovered")

        # 二次 recover 不得再发一次请求，避免重复回复。
        self.assertFalse(await self.guard._reasoning_retry().recover(
            self.event, run_context, self.response))
        rescue.text_chat.assert_awaited_once()

    async def test_empty_retry_does_not_touch_sleep_catchup_state(self):
        self.event.set_extra("livingemotion:catchup_status", "reading_pending")
        self.event.set_extra("livingemotion:wake_prepare_seconds", 45)
        await self.guard.suppress_no_reply_and_track(self.event, self.response)
        rescue = SimpleNamespace(text_chat=AsyncMock(
            return_value=SimpleNamespace(completion_text="空回重试正文")))
        self.guard.context.get_provider_by_id = lambda _pid: rescue
        self.event.set_extra(REQUEST_KEY, SimpleNamespace(
            prompt="现在回我", contexts=[{"role": "user", "content": "现在回我"}],
            system_prompt="人设"))
        run_context = SimpleNamespace(
            messages=[SimpleNamespace(role="assistant", content=[])])
        self.assertTrue(await self.guard._reasoning_retry().recover(
            self.event, run_context, self.response))
        self.assertEqual(self.event.get_extra("livingemotion:catchup_status"),
                         "reading_pending")
        self.assertEqual(self.event.get_extra("livingemotion:wake_prepare_seconds"), 45)
        self.assertIsNone(self.event.get_extra("_livinghello_intentional_silence"))

    async def test_forced_reply_uses_controlled_text_when_retry_fails(self):
        await self.guard.suppress_no_reply_and_track(self.event, self.response)
        self.guard._reasoning_retry = lambda: SimpleNamespace(
            recover=AsyncMock(return_value=False))
        self.guard._reply_health = lambda: SimpleNamespace(
            model_done=lambda *_a, **_k: None,
            model_recovered=AsyncMock(return_value=None))
        self.guard._trace = lambda event=None: SimpleNamespace(
            rows={}, end=lambda *_a, **_k: None,
            finish=lambda *_a, **_k: None,
            identity=lambda _event: {"request_id": REQUEST_ID})
        run_context = SimpleNamespace(
            messages=[SimpleNamespace(role="assistant", content=[])])

        await self.guard.trace_agent_done(self.event, run_context, self.response)

        self.assertEqual(self.response.completion_text, FORCED_REPLY_TEXT)
        self.assertEqual(self.event.get_extra("_livinghello_forced_reply"),
                         "controlled_failure")

    async def test_fail_open_path_keeps_no_reply_self_silence(self):
        event = self.make_event()
        event.set_extra("_livinghello_gate_authority", False)
        event.set_extra("_livinghello_pre_gate", "error")
        item = response(NO_REPLY_TOKEN)
        await self.guard.suppress_no_reply_and_track(event, item)

        self.assertEqual(item.completion_text, "")
        self.assertEqual(event.get_extra("_livinghello_intentional_silence"), "no_reply")
        self.assertIsNone(event.get_extra("_livinghello_forced_reply"))


if __name__ == "__main__":
    unittest.main()
