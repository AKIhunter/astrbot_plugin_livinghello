"""隔离回复闭环与提醒时间窗；禁止真实模型和平台调用。"""
import asyncio
from contextlib import nullcontext
import itertools
from pathlib import Path
import random
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

from astrbot.api.message_components import At, Plain
from reply.guard_reply_health import (KEY, ReminderStore, ReplyHealth, qq_ids,
                                     report_model_fault, tool_result_delivered)
from console.guard_webui import _coerce, _outage_status
from test_gate import plugin, gate_config
from test_reply_delivery import Event, Chain


class PipelineScheduler:
    async def execute(self, callback):
        await callback()


class ReplyHealthTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.guard = plugin(gate_config(classifier_outage_recovery_enabled=True))
        self.guard.data_dir = Path(directory.name)
        self.guard.last_bot_line_at = {}
        self.guard.context_revision = {}
        self.guard.context.get_config = lambda: {"admins_id": ["9001", "opaque-admin", "9001"]}
        self.sent = []

        async def send(route, chain):
            self.sent.append((route, chain))
            return True
        self.guard.context.send_message = send
        self.now = [1000.0]
        self.health = ReplyHealth(self.guard, clock=lambda: self.now[0])
        self.guard.reply_health = self.health
        self.addAsyncCleanup(self.health.close)
        self.event = self.event_for()

    @staticmethod
    def event_for():
        event = Event()
        event.unified_msg_origin = "qq-bot:GroupMessage:1001"
        event.get_platform_id = lambda: "qq-bot"
        event.get_platform_name = lambda: "aiocqhttp"
        return event

    async def complete(self, *, response=True, content=True, fail=False, direct=False):
        event = self.event
        self.health.watch(event, expected=True)
        self.guard._delivery().patch(event)
        if direct:
            await event.send(Chain([Plain("工具提示或者错误信息")], llm=False))
        if response:
            self.health.model_done(event, object())
        result = Chain([Plain("正式回答")] if content else [At(qq="123")])
        self.health.arm(event, result)
        if fail:
            # 包装前捕获原始发送返回；显式失败不得记作投递成功。
            self.health.sent(event, result, False)
        else:
            await event.send(result.derive(result.chain))
        await self.health.finish(event)

    async def test_final_success_and_fallback_suppress_reminder(self):
        self.health.classifier_failed(self.event, "timeout")
        await self.complete(direct=True)
        self.assertEqual(self.sent, [])
        self.assertEqual(self.health.summary["state"], "healthy")

    async def test_main_failure_error_prompt_is_not_final(self):
        await self.complete(response=False, direct=True)
        self.assertEqual(self.health.summary["layer"], "main_model")
        self.assertEqual(len(self.sent), 1)
        route, chain = self.sent[0]
        self.assertEqual(route, "qq-bot:FriendMessage:9001")
        self.assertEqual([str(c.qq) for c in chain.chain if isinstance(c, At)], [])
        self.assertNotIn("123", [str(c.qq) for c in chain.chain if isinstance(c, At)])
        self.assertEqual(self.event.get_extra(KEY)["sent"], 0)

    async def test_native_task_completion_detects_swallowed_error(self):
        async def flow():
            self.health.watch(self.event, expected=True)
            self.guard._delivery().patch(self.event)
            await self.event.send(Chain([Plain("error sk-secret")], llm=False))
        await asyncio.create_task(PipelineScheduler().execute(flow))
        await asyncio.sleep(0)  # 宿主 await 返回先于后注册的 done callback。
        await asyncio.gather(*list(self.health.tasks - {self.event.get_extra(KEY)["watchdog"]}))
        self.assertTrue(self.event.get_extra(KEY)["ended"])
        self.assertEqual(len(self.sent), 1)
        self.assertNotIn("sk-secret", str(self.sent[0][1].chain))

    async def test_real_host_pipeline_task_contract(self):
        try:
            import astrbot.core.pipeline.scheduler as native
        except ImportError:
            from host_fixtures import scheduler
            try:
                native = scheduler()
            except ImportError as exc:
                self.skipTest(str(exc))
        scheduler = object.__new__(native.PipelineScheduler)
        # 4.30.4 的 execute() 会从 ctx 取消息级配置快照；测试只跑任务生命周期，
        # 用最小替身满足契约，不引入真实插件管理器。
        scheduler.ctx = SimpleNamespace(
            plugin_manager=SimpleNamespace(
                context=SimpleNamespace(
                    astrbot_config_mgr=SimpleNamespace(
                        _create_message_config=lambda _umo: ({}, frozenset())))))
        async def flow(_):
            self.health.watch(self.event, expected=True)
        scheduler._process_stages = flow
        self.event.get_platform_name = lambda: "aiocqhttp"
        self.event.trace = SimpleNamespace()
        self.event.cleanup_temporary_local_files = lambda: None
        self.event.get_ui_interaction = lambda: None
        with patch.object(native, "log_context", lambda *_: nullcontext()), \
             patch.object(native, "event_context", lambda *_: nullcontext(), create=True), \
             patch.object(native, "trace_execution", lambda *_: nullcontext(), create=True), \
             patch.object(native, "active_event_registry",
                          SimpleNamespace(register=lambda _: None, unregister=lambda _: None),
                          create=True):
            await asyncio.create_task(scheduler.execute(self.event))
        await asyncio.sleep(0)
        await asyncio.gather(*list(self.health.tasks - {self.event.get_extra(KEY)["watchdog"]}))
        self.assertTrue(self.event.get_extra(KEY)["ended"])
        self.assertEqual(len(self.sent), 1)

    async def test_false_and_negative_receipts_and_partial_packets(self):
        for receipt in (False, {"status": "failed"}, {"retcode": 100}, {"success": False}):
            event = self.event_for()
            self.health.watch(event, expected=True)
            self.health.model_done(event, object())
            event.send = AsyncMock(side_effect=[None, receipt])
            self.guard._delivery().patch(event)
            result = Chain([Plain("第一段"), Plain("第二段")])
            self.health.arm(event, result)
            await event.send(result.derive([result.chain[0]]))
            await event.send(result.derive([result.chain[1]]))
            await self.guard.track_sent_message(event)  # 宿主仍会调用此回调。
            await self.health.finish(event)
            self.assertEqual(self.health.summary["state"], "failed")
            self.assertTrue(event.get_extra(KEY)["failed"])
        self.assertEqual(len(self.sent), 1)

    async def test_final_exception_even_after_partial_success(self):
        self.health.watch(self.event, expected=True)
        self.health.model_done(self.event, object())
        self.event.send = AsyncMock(side_effect=[None, TimeoutError()])
        self.guard._delivery().patch(self.event)
        result = Chain([Plain("一"), Plain("二")])
        self.health.arm(self.event, result)
        await self.event.send(result.derive([result.chain[0]]))
        with self.assertRaises(TimeoutError):
            await self.event.send(result.derive([result.chain[1]]))
        await self.health.finish(self.event)
        self.assertEqual(len(self.sent), 1)
        self.assertEqual(self.health.summary["category"], "send_unknown")

    async def test_empty_or_only_mention_is_not_reply(self):
        await self.complete(content=False)
        self.assertEqual(self.health.summary["layer"], "delivery")
        self.assertEqual(len(self.sent), 1)

    async def test_stream_full_completion_and_broken_stream(self):
        self.health.watch(self.event, expected=True)
        self.guard._delivery().patch(self.event)
        async def stream():
            yield Chain([Plain("完整回答")])
            self.health.model_done(self.event, object())
        await self.event.send_streaming(stream())
        await self.health.finish(self.event)
        self.assertEqual(self.sent, [])
        other = self.event_for()
        self.health.watch(other, expected=True)
        self.guard._delivery().patch(other)
        async def broken():
            yield Chain([Plain("半截")])
            raise TimeoutError()
        with self.assertRaises(TimeoutError):
            await other.send_streaming(broken())
        await self.health.finish(other)
        self.assertEqual(len(self.sent), 1)
        self.assertEqual(other.sent, [])

    async def test_model_fault_throttle_is_per_incident(self):
        self.guard.context.send_message = AsyncMock(side_effect=TimeoutError())
        row = self.health.watch(self.event, expected=True)
        row["provider_id"], row["model"] = "p1", "m1"
        await self.health.model_fault("main_model", "timeout", event=self.event)
        await self.health.model_fault("main_model", "timeout", event=self.event)
        self.assertEqual(self.guard.context.send_message.await_count, 1)
        self.now[0] += 599
        # 120 秒后是新 incident，但 600 秒限频仍按 session+上游生效。
        await self.health.model_fault("main_model", "auth", event=self.event)
        self.assertEqual(self.guard.context.send_message.await_count, 1)
        self.now[0] += 1
        await self.health.model_fault("main_model", "timeout", event=self.event)
        self.assertEqual(self.guard.context.send_message.await_count, 2)
        # 成功恢复后同一上游重新获得即时额度（含其他会话的 incident）。
        await self.health.model_recovered("p1", "m1")
        await self.health.model_fault("main_model", "timeout", event=self.event)
        self.assertEqual(self.guard.context.send_message.await_count, 3)

    async def test_model_fault_concurrent_same_key_sends_once(self):
        row = self.health.watch(self.event, expected=True)
        row["provider_id"], row["model"] = "p1", "m1"
        await asyncio.gather(*(self.health.model_fault(
            "main_model", "timeout", event=self.event) for _ in range(32)))
        self.assertEqual(len(self.sent), 1)
        row2 = self.health.watch(self.event_for(), expected=True)
        row2["provider_id"], row2["model"] = "p2", "m2"
        await self.health.model_fault("main_model", "timeout", event=row2["event"])
        self.assertEqual(len(self.sent), 2)

    async def test_intentional_silence_policy_and_recall_do_not_alert(self):
        for reason in ("no_reply", "message_recalled", "context_changed", "message_expired", "policy_changed"):
            event = self.event_for()
            self.health.watch(event, expected=True)
            event.set_extra("_livinghello_delivery_blocked", reason)
            await self.health.finish(event)
        self.assertEqual(self.sent, [])
        event = self.event_for()
        self.health.watch(event)
        event.set_extra("_livinghello_message_policy", {"reply_allowed": False, "reason": "gray_silent"})
        trace = SimpleNamespace(finish=Mock())
        event.set_extra("_livinghello_trace", trace)
        await self.health.finish(event)
        trace.finish.assert_called_once_with(event, "silent", "gray_silent")
        self.assertEqual(self.sent, [])

    async def test_private_targets_and_invalid_admins(self):
        self.event._group = ""
        await self.health.failure("main_model", "model_reply_missing", event=self.event)
        self.assertEqual(self.sent[0][0], "qq-bot:FriendMessage:9001")
        self.guard.config["outage_notify_admin_qq"] = ["opaque-admin"]
        self.now[0] += 600
        await self.health.failure("main_model", "model_reply_missing", event=self.event)
        self.assertEqual(len(self.sent), 1)
        self.assertEqual(self.health.notification, "missing_admin_qq")
        self.assertEqual(_coerce("outage_notify_admin_qq", ""), [])
        with self.assertRaises(ValueError):
            _coerce("outage_notify_admin_qq", "all")
        self.assertEqual(qq_ids([True, "0", "9001", "9001"]), ["9001"])

    async def test_watchdog_reports_unknown_without_cancelling_owner(self):
        self.health.watch(self.event, expected=True)
        await self.health.finish(self.event, timed_out=True)
        self.assertEqual(self.health.summary["category"], "completion_timeout")
        self.assertEqual(len(self.sent), 1)

    def cron_event(self):
        event = self.event_for()
        event.get_platform_name = lambda: "cron"
        event.unified_msg_origin = "cron:active_agent"
        return event

    async def test_cron_tool_delivery_completes_without_waiting_timeout(self):
        event = self.cron_event()
        trace = SimpleNamespace(finish=Mock(), end=Mock(), record=Mock(),
                                identity=lambda _event: {"request_id": "r1", "message_id": ""})
        event.set_extra("_livinghello_trace", trace)
        self.health.watch(event, expected=True)
        self.health.model_done(event, object())
        self.assertTrue(self.health.tool_delivered(
            event, target="qq-bot:FriendMessage:9001", elapsed=0.12))
        self.assertTrue(await self.health.finish_cron(event))
        row = event.get_extra(KEY)
        await asyncio.sleep(0)  # 让被取消的 watchdog 真正结束。
        self.assertTrue(row["ended"])
        # 工具送达即收尾：watchdog 必须被取消，不能再等 900 秒。
        self.assertTrue(row["watchdog"].cancelled())
        self.assertEqual(self.health.summary["state"], "healthy")
        trace.finish.assert_called_once_with(event, "completed", "tool_delivery_confirmed")

    async def test_cron_without_tool_reports_final_message_missing_immediately(self):
        event = self.cron_event()
        trace = SimpleNamespace(finish=Mock(), end=Mock(), record=Mock(),
                                identity=lambda _event: {"request_id": "r2", "message_id": ""})
        event.set_extra("_livinghello_trace", trace)
        self.health.watch(event, expected=True)
        self.health.model_done(event, object())
        self.assertTrue(await self.health.finish_cron(event))
        self.assertTrue(event.get_extra(KEY)["ended"])
        self.assertEqual(self.health.summary["state"], "failed")
        self.assertEqual(self.health.summary["category"], "tool_not_called")
        trace.finish.assert_called_once_with(event, "failed", "tool_not_called")

    async def test_subagent_done_does_not_close_inspection_cron_health(self):
        # 09:00 视觉节点只读巡检：子代理先 done，主轮结束才允许收尾。
        event = self.cron_event()
        event.message_str = "视觉节点只读巡检"
        self.health.watch(event, expected=True)
        trace = SimpleNamespace(finish=Mock(), end=Mock(), record=Mock(), rows={},
                                last_seen={},
                                identity=lambda _event: {"request_id": "r3", "message_id": ""})
        self.guard._trace = lambda _event=None: trace
        event.set_extra("_livinghello_trace", trace)
        notify = AsyncMock(return_value=0)
        self.health.notify = notify
        subagent = SimpleNamespace(context=SimpleNamespace(is_subagent=True))
        await self.guard.trace_agent_done(
            event, subagent, SimpleNamespace(completion_text="Task complete"))
        row = event.get_extra(KEY)
        self.assertFalse(row["ended"])
        notify.assert_not_awaited()
        # 主轮结束后补调 send_message_to_user，仍计入送达并完成收尾。
        self.assertTrue(self.health.tool_delivered(
            event, target="qq-bot:FriendMessage:9001", elapsed=0.12))
        await self.guard.trace_agent_done(
            event, None, SimpleNamespace(completion_text="巡检完成"))
        await asyncio.wait(list(self.health.tasks), timeout=2)
        self.assertTrue(row["ended"])
        self.assertEqual(row["tool_sent"], 1)
        self.assertEqual(self.health.summary["state"], "healthy")
        notify.assert_not_awaited()
        trace.finish.assert_called_once_with(event, "completed", "tool_delivery_confirmed")

    async def test_subagent_done_does_not_mask_missing_send_on_inspection_cron(self):
        event = self.cron_event()
        event.message_str = "视觉节点只读巡检"
        self.health.watch(event, expected=True)
        trace = SimpleNamespace(finish=Mock(), end=Mock(), record=Mock(), rows={},
                                last_seen={},
                                identity=lambda _event: {"request_id": "r4", "message_id": ""})
        self.guard._trace = lambda _event=None: trace
        event.set_extra("_livinghello_trace", trace)
        notify = AsyncMock(return_value=0)
        self.health.notify = notify
        subagent = SimpleNamespace(context=SimpleNamespace(is_subagent=True))
        await self.guard.trace_agent_done(
            event, subagent, SimpleNamespace(completion_text="Task complete"))
        self.assertFalse(event.get_extra(KEY)["ended"])
        await self.guard.trace_agent_done(
            event, None, SimpleNamespace(completion_text="巡检完成"))
        await asyncio.wait(list(self.health.tasks), timeout=2)
        self.assertEqual(self.health.summary["state"], "failed")
        self.assertEqual(self.health.summary["category"], "tool_not_called")
        notify.assert_awaited_once()
        trace.finish.assert_called_once_with(event, "failed", "tool_not_called")

    async def test_morning_selfie_cron_with_tool_delivery_completes(self):
        # 08:00 早安自拍是另一条 cron：已调用发送工具，不应被巡检修复影响。
        event = self.cron_event()
        event.message_str = "每日早安加睡醒自拍"
        self.health.watch(event, expected=True)
        notify = AsyncMock(return_value=0)
        self.health.notify = notify
        self.health.model_done(event, SimpleNamespace(completion_text="早安"))
        self.health.tool_delivered(
            event, target="qq-bot:FriendMessage:9001", elapsed=0.2)
        self.assertTrue(await self.health.finish_cron(event))
        self.assertTrue(event.get_extra(KEY)["ended"])
        self.assertEqual(self.health.summary["state"], "healthy")
        notify.assert_not_awaited()

    async def test_model_fault_alert_has_session_and_redacts(self):
        row = self.health.watch(self.event, expected=True)
        row["provider_id"], row["model"] = "provider-x", "model-y"
        self.event.set_extra("_livinghello_request_id", "req123")
        self.event.message_str = "用户原文不能出现在告警里"
        self.event.get_sender_id = lambda: "851911696"
        self.event.get_sender_name = lambda: "群昵称不能出现"
        await self.health.model_fault(
            "main_model", "auth", event=self.event,
            error_type="AuthenticationError", error_code="401",
            error_message="invalid key sk-secret https://hidden.example/a")
        text = self.sent[0][1].chain[0].text
        self.assertIn("【LivingHello】模型调用失败", text)
        self.assertRegex(text, r"时间：\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}")
        self.assertIn("模型：provider-x|model-y", text)
        self.assertIn("会话：群 1001", text)
        self.assertIn("错误：AuthenticationError / 401", text)
        self.assertIn("请求：req123", text)
        self.assertNotIn("用户原文", text)
        self.assertNotIn("群昵称不能出现", text)
        self.assertNotIn("851911696", text)
        self.assertNotIn("sk-secret", text)
        self.assertNotIn("hidden.example", text)
        self.assertNotIn("来源", text)
        self.assertNotIn("消息编号", text)
        self.assertEqual(self.sent[0][0], "qq-bot:FriendMessage:9001")

    async def test_model_fault_alert_uses_private_sender_only(self):
        self.event._group = ""
        self.event.get_sender_id = lambda: "851911696"
        self.event.get_sender_name = lambda: "私聊昵称不能出现"
        self.event.message_str = "私聊正文不能出现"
        self.event.set_extra("_livinghello_request_id", "req-private")
        await self.health.model_fault(
            "main_model", "timeout", event=self.event,
            provider_id="private-provider", model="private-model",
            error_type="TimeoutError", error_message="request timed out")
        text = self.sent[0][1].chain[0].text
        self.assertIn("会话：私聊 851911696", text)
        self.assertNotIn("会话：群", text)
        self.assertNotIn("私聊正文不能出现", text)
        self.assertNotIn("私聊昵称不能出现", text)
        self.assertIn("请求：req-private", text)

    async def test_model_fault_alert_uses_dash_when_session_missing(self):
        self.event._group = ""
        self.event.get_sender_id = lambda: ""
        self.event.get_sender_name = lambda: "未知昵称不能出现"
        self.event.message_str = "未知正文不能出现"
        await self.health.model_fault(
            "main_model", "timeout", event=self.event,
            provider_id="unknown-provider", model="unknown-model",
            error_type="TimeoutError", error_message="request timed out")
        text = self.sent[0][1].chain[0].text
        self.assertIn("会话：-", text)
        self.assertNotIn("未知正文不能出现", text)
        self.assertNotIn("未知昵称不能出现", text)

    async def test_model_fault_alert_uses_dash_without_event(self):
        await self.health.model_fault(
            "classifier", "timeout", platform_id="qq-bot",
            provider_id="eventless-provider", model="eventless-model",
            error_type="TimeoutError")
        text = self.sent[0][1].chain[0].text
        self.assertIn("会话：-", text)

    async def test_model_fault_session_stable_across_repeated_alerts(self):
        self.event.set_extra("_livinghello_request_id", "req-stable")
        row = self.health.watch(self.event, expected=True)
        row["provider_id"], row["model"] = "stable-provider", "stable-model"
        await self.health.model_fault(
            "main_model", "timeout", event=self.event,
            error_type="TimeoutError", error_message="request timed out")
        self.now[0] += 601
        await self.health.model_fault(
            "main_model", "auth", event=self.event,
            error_type="AuthenticationError", error_code="401")
        texts = [item[1].chain[0].text for item in self.sent]
        self.assertEqual(len(texts), 2)
        for text in texts:
            self.assertIn("会话：群 1001", text)
            self.assertIn("请求：req-stable", text)

    async def test_prompt_text_fault_alert_names_config_and_remedy(self):
        self.health.watch(self.event, expected=True)
        await self.health.model_fault(
            "prompt_text", "authentication_error", event=self.event,
            provider_id="multi_api_router:upstream_20", model="deepseek-v4.1-flash",
            error_type="AuthenticationError", error_code="401",
            error_message="upstream 401",
            detail="提示词调整模型连续失败，已临时降级为主对话模型继续完成提示词",
            layer="prompt_text", title="【LivingHello】提示词调整模型异常")
        self.assertEqual(len(self.sent), 1)
        text = self.sent[0][1].chain[0].text
        self.assertIn("【LivingHello】提示词调整模型异常", text)
        self.assertIn("模型：multi_api_router:upstream_20|deepseek-v4.1-flash", text)
        self.assertIn("配置项：生图设置 → 提示词调整模型（prompt_text_provider_id）", text)
        self.assertIn("处理建议：", text)
        self.assertIn("也可以让 Bot 协助", text)

    async def test_model_fault_identity_normalizes_router_formats(self):
        first = self.event_for()
        first.set_extra("_livinghello_request_id", "req-a")
        second = self.event_for()
        second.set_extra("_livinghello_request_id", "req-b")
        self.health.watch(first, expected=True)
        self.health.watch(second, expected=True)
        await self.health.model_fault(
            "main_model", "timeout", event=first,
            provider_id="multi_api_router:upstream_1", model="grok-4.7",
            error_type="TimeoutError")
        await self.health.model_fault(
            "main_model", "timeout", event=second,
            provider_id="multi_api_router",
            model="multi_api_router:upstream_1::grok-4.7",
            error_type="TimeoutError")
        # 两种写法归一成同一身份，120 秒内只发一条 incident 告警。
        self.assertEqual(len(self.sent), 1)
        text = self.sent[0][1].chain[0].text
        self.assertIn("模型：multi_api_router:upstream_1|grok-4.7", text)
        self.assertIn("层级：main_model", text)
        incident = self.health.incidents["multi_api_router:upstream_1|group:1001"]
        self.assertEqual(incident["count"], 2)
        self.assertEqual(incident["request_ids"], ["req-a", "req-b"])
        self.assertEqual(incident["layers"], {"main_model": 2})

    async def test_model_fault_burst_aggregates_layers_and_requests(self):
        for index, layer in enumerate(("main_model", "classifier", "main_fallback"), 1):
            event = self.event_for()
            event.set_extra("_livinghello_request_id", "req-%d" % index)
            self.health.watch(event, expected=True)
            await self.health.model_fault(
                layer, "timeout", event=event,
                provider_id="upstream-1", model="grok-4.7", layer=layer,
                error_type="TimeoutError")
            self.now[0] += 10
        self.assertEqual(len(self.sent), 1)
        text = self.sent[0][1].chain[0].text
        # 首次告警先带已确认的 request_id；同一 incident 的后续失败只累加不刷屏。
        self.assertIn("请求：req-1", text)
        self.assertIn("incident：", text)
        incident = self.health.incidents["upstream-1|group:1001"]
        self.assertEqual(incident["count"], 3)
        self.assertEqual(incident["request_ids"], ["req-1", "req-2", "req-3"])
        self.assertEqual(incident["layers"],
                         {"main_model": 1, "classifier": 1, "main_fallback": 1})

    async def test_model_fault_incident_throttle_is_600_seconds(self):
        self.health.watch(self.event, expected=True)
        await self.health.model_fault(
            "main_model", "timeout", event=self.event,
            provider_id="upstream-1", model="grok-4.7", error_type="TimeoutError")
        self.assertEqual(len(self.sent), 1)
        self.now[0] += 120.1
        # 超过 120 秒是新 incident，但同一 session+上游 600 秒内不再提醒。
        await self.health.model_fault(
            "main_model", "timeout", event=self.event,
            provider_id="upstream-1", model="grok-4.7", error_type="TimeoutError")
        self.assertEqual(len(self.sent), 1)
        self.assertEqual(
            self.health.incidents["upstream-1|group:1001"]["count"], 1)
        self.now[0] += 480
        await self.health.model_fault(
            "main_model", "timeout", event=self.event,
            provider_id="upstream-1", model="grok-4.7", error_type="TimeoutError")
        self.assertEqual(len(self.sent), 2)

    async def test_all_model_fault_kinds_include_session(self):
        keys = ("classifier", "vision", "understand_image",
                "understand_voice", "main_model", "image_gen")
        self.event.message_str = "模型类型正文不能出现"
        self.event.get_sender_name = lambda: "模型类型昵称不能出现"
        for index, key in enumerate(keys):
            await self.health.model_fault(
                key, "timeout", event=self.event,
                provider_id="provider-" + key, model="model-%d" % index,
                error_type="TimeoutError")
        texts = [item[1].chain[0].text for item in self.sent]
        self.assertEqual(len(texts), len(keys))
        for text in texts:
            self.assertIn("会话：群 1001", text)
            self.assertNotIn("模型类型正文不能出现", text)
            self.assertNotIn("模型类型昵称不能出现", text)

    async def test_main_model_failure_uses_model_alert_and_request_id(self):
        row = self.health.watch(self.event, expected=True)
        row["provider_id"], row["model"] = "provider-x", "model-y"
        self.event.set_extra("_livinghello_request_id", "req-main")
        self.event.message_str = "不要把用户原文带出去"
        await self.health.failure("main_model", "timeout", event=self.event)
        text = self.sent[0][1].chain[0].text
        self.assertIn("模型：provider-x|model-y", text)
        self.assertIn("会话：群 1001", text)
        self.assertIn("请求：req-main", text)
        self.assertIn("错误：timeout", text)
        self.assertNotIn("不要把用户原文带出去", text)

    async def test_report_model_fault_covers_image_and_understanding(self):
        self.event.set_extra("_livinghello_request_id", "req-img")
        report_model_fault(
            self.guard, "image_gen", "failed", event=self.event,
            provider_id="img-provider", model="img-model",
            error=RuntimeError("upstream 500"))
        await asyncio.wait(list(getattr(self.guard, "_model_fault_tasks", ())), timeout=2)
        text = self.sent[0][1].chain[0].text
        self.assertIn("模型：img-provider|img-model", text)
        self.assertIn("会话：群 1001", text)
        self.assertIn("错误：RuntimeError / upstream 500", text)
        self.assertIn("请求：req-img", text)

    async def test_same_incident_suppresses_categories_but_different_upstream_sends(self):
        a = self.health.watch(self.event_for(), expected=True)
        a["provider_id"], a["model"] = "p1", "m1"
        b = self.health.watch(self.event_for(), expected=True)
        b["provider_id"], b["model"] = "p2", "m2"
        await self.health.model_fault("main_model", "timeout", event=a["event"])
        # 同 session + 同上游的不同错误类别合并进同一 incident，不再单独提醒。
        await self.health.model_fault("main_model", "auth", event=a["event"])
        await self.health.model_fault("main_model", "timeout", event=b["event"])
        self.assertEqual(len(self.sent), 2)
        self.assertEqual(self.health.incidents["p1|group:1001"]["count"], 2)
        self.assertEqual(self.health.incidents["p2|group:1001"]["count"], 1)

    async def test_model_success_resets_frequency_window(self):
        row = self.health.watch(self.event, expected=True)
        row["provider_id"], row["model"] = "p1", "m1"
        await self.health.model_fault("main_model", "timeout", event=self.event)
        await self.health.model_fault("main_model", "timeout", event=self.event)
        self.assertEqual(len(self.sent), 1)
        await self.health.model_recovered("p1", "m1")
        await self.health.model_fault("main_model", "timeout", event=self.event)
        self.assertEqual(len(self.sent), 2)

    async def test_non_cron_tool_delivery_is_not_final_send(self):
        # 回归保护：普通消息的 send_message_to_user 不能代替带 token 的最终回复包。
        self.health.watch(self.event, expected=True)
        self.health.model_done(self.event, object())
        self.health.tool_delivered(self.event, target="qq-bot:GroupMessage:1001", elapsed=0.1)
        # finish_cron 只处理 cron 事件，普通消息仍走原有时序。
        self.assertFalse(await self.health.finish_cron(self.event))
        self.assertFalse(self.event.get_extra(KEY)["ended"])
        await self.health.finish(self.event)
        self.assertEqual(self.health.summary["state"], "failed")
        self.assertEqual(self.health.summary["category"], "final_message_missing")
        # 没有最终回复包时，watchdog 仍会把普通消息判成流程超时。
        other = self.event_for()
        self.health.watch(other, expected=True)
        self.health.model_done(other, object())
        self.health.tool_delivered(other, target="qq-bot:GroupMessage:1001", elapsed=0.1)
        await self.health.finish(other, timed_out=True)
        self.assertEqual(self.health.summary["category"], "completion_timeout")

    async def test_tool_result_delivery_classification(self):
        def result(text, is_error=False):
            return SimpleNamespace(isError=is_error,
                                   content=[SimpleNamespace(text=text)])

        self.assertTrue(tool_result_delivered(
            "send_message_to_user", result("Message sent to session qq-bot:FriendMessage:9001"))[0])
        self.assertFalse(tool_result_delivered(
            "send_message_to_user", result("error: failed to find platform for session x"))[0])
        self.assertFalse(tool_result_delivered(
            "send_message_to_user", result("boom", is_error=True))[0])
        self.assertFalse(tool_result_delivered("send_message_to_user", None)[0])
        # 只认这一个工具，泛化到其他工具等于放开普通消息判定。
        self.assertFalse(tool_result_delivered(
            "send_message", result("Message sent to session x"))[0])

    async def test_real_mcp_failure_cannot_count_as_delivery(self):
        from mcp.types import CallToolResult, TextContent
        result = CallToolResult(content=[TextContent(type="text", text="Message sent to session x")],
                                isError=True)
        self.assertFalse(tool_result_delivered("send_message_to_user", result)[0])

    async def test_close_does_not_alert_or_cancel_real_task(self):
        release = asyncio.Event()
        async def flow():
            self.health.watch(self.event, expected=True)
            await release.wait()
        task = asyncio.create_task(PipelineScheduler().execute(flow))
        await asyncio.sleep(0)
        await self.health.close()
        self.assertFalse(task.cancelled())
        release.set()
        await task
        self.assertEqual(self.sent, [])

    async def test_bounded_interleaving_matrix(self):
        # 32种闭环组合，覆盖直接包、末包缺失、成功后失败和流程异常。
        self.guard.context.get_config = lambda: {"admins_id": []}
        for model, final, failed, direct, pipeline_error in itertools.product((False, True), repeat=5):
            event = self.event_for()
            self.health.watch(event, expected=True)
            self.guard._delivery().patch(event)
            if direct:
                await event.send(Chain([Plain("工具返回")], llm=False))
            if model:
                self.health.model_done(event, object())
            result = Chain([Plain("模型回答")])
            self.health.arm(event, result)
            if final:
                await event.send(result)
            if failed:
                self.health.sent(event, result, False)
            await self.health.finish(event, pipeline_error=pipeline_error)
            expected = "healthy" if model and final and not failed and not pipeline_error else "failed"
            self.assertEqual(self.health.summary["state"], expected,
                             (model, final, failed, direct, pipeline_error))
            self.now[0] += 1
