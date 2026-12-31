"""实际钩子和发送包装的名单副作用验证；合成 QQ 事件，无真实发送。"""
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock

from astrbot.api.message_components import At, Plain, Reply, Image
from test_gate import plugin, gate_config
from test_reply_delivery import Event, Chain


class QQEvent(Event):
    def __init__(self, *, sender="123", group="456", text="普通聊天", components=None):
        super().__init__(group=group)
        self.sender, self.message_str = sender, text
        self.unified_msg_origin = f"fixture:{'GroupMessage' if group else 'FriendMessage'}:{group or sender}"
        self.message_obj.message = components if components is not None else [Plain(text)]
        self.is_at_or_wake_command = False
    def get_platform_name(self):
        return "aiocqhttp"
    def get_sender_id(self):
        return self.sender
    def get_self_id(self):
        return "999"
    def get_messages(self):
        return self.message_obj.message


class ReadSpyEvent(QQEvent):
    """Count actual reads so the diagnostic exception handler cannot hide them."""
    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.body_reads = 0
        self.get_messages = Mock(return_value=self.message_obj.message)

    @property
    def message_str(self):
        self.body_reads = getattr(self, "body_reads", 0) + 1
        return self._body

    @message_str.setter
    def message_str(self, value):
        self._body = value


class RuntimePolicyTest(unittest.IsolatedAsyncioTestCase):
    async def test_quote_metadata_and_images_use_actual_origin_before_body(self):
        guard = plugin(gate_config(message_blacklist_qq=["789"], message_blacklist_groups=["888"]))
        nested = Reply(id="q2", sender_id="789", message_str="BLACK_BODY", chain=[Plain("BLACK_BODY")])
        outer = Reply(id="q3", sender_id="555", message_str="允许原文 BLACK_BODY",
                      chain=[Plain("允许原文"), nested, Image.fromURL("https://invalid.test/picture")])
        event = QQEvent(components=[Plain("当前消息"), outer])
        meta = guard._message_meta(event)
        self.assertNotIn("BLACK_BODY", str(meta))
        self.assertTrue(guard._event_images(event))
        # 宿主 4.29 的 Reply 是 pydantic 模型且没有 group_id 字段，
        # 用 object.__setattr__ 写进 __dict__，模拟跨群引用消息的来源。
        object.__setattr__(outer, "group_id", "888")
        # 当前群 456 不应把群 888 的引用写入自己的上下文。
        self.assertFalse(guard._event_images(event))
        self.assertFalse(guard._message_meta(event)["reply_to"])
        observation = await guard._understanding().parse(event)
        self.assertNotIn("允许原文", observation.text)
        self.assertFalse(observation.images)
        # 同群只监听仍允许读取已核验作者，闸门不收集只读事件的图片。
        event = QQEvent(group="888", components=[Plain("当前消息"), outer])
        self.assertTrue(guard._event_policy(event)["read_allowed"])
        self.assertFalse(guard._event_policy(event)["reply_allowed"])
        self.assertFalse(guard._event_images(event))
        self.assertIn("允许原文", str(guard._message_meta(event)))
        observation = await guard._understanding().parse(event)
        self.assertEqual(observation.text, "当前消息")
        self.assertFalse(observation.images)
        # 普通同群事件仍正常展开图片和正文，嵌套的黑名单作者除外。
        object.__setattr__(outer, "group_id", "456")
        event = QQEvent(components=[Plain("当前消息"), outer])
        observation = await guard._understanding().parse(event)
        self.assertIn("允许原文", observation.text)
        self.assertNotIn("BLACK_BODY", observation.text)
        self.assertTrue(observation.images)
        await guard.terminate()

    async def test_gray_bypass_preserves_explicit_evidence_without_fake_score(self):
        guard = plugin(gate_config(message_graylist_qq=["123"]))
        event = QQEvent(components=[At(qq="999"), Plain("帮我")], text="帮我")
        await guard.check_incoming_message_policy(event)
        guard._record_bypass(event, "gray_explicit")
        record = guard.engine.log.recent(1)[0]
        self.assertIsNone(record["score"])
        self.assertTrue(record["chat_data"]["current_message"]["explicit_call"])
        await guard.terminate()

    async def test_blacklist_stops_before_reading_body_or_components(self):
        for field, group, blocked in (
                ("message_blacklist_qq", "456", "123"),
                ("message_blacklist_qq", "", "123")):
            with self.subTest(field=field, group=group):
                guard = plugin(gate_config(**{field: [blocked]}))
                event = ReadSpyEvent(group=group, text="BLACK_BODY")
                guard._understanding = Mock()
                await guard.check_incoming_message_policy(event)
                self.assertTrue(event.stopped)
                self.assertEqual(event.body_reads, 0)
                event.get_messages.assert_not_called()
                guard._understanding.assert_not_called()
                self.assertFalse(guard.recent_messages)
                self.assertFalse(getattr(guard, "recent_images", {}))
                self.assertFalse(getattr(guard, "fragment_wait", None))
                self.assertFalse(hasattr(guard, "request_trace"))
                self.assertEqual(guard.engine.snapshot()["judged"], 0)
                await guard.terminate()

    async def test_blacklist_rechecks_close_existing_trace_without_reading(self):
        for hook in ("check_incoming_message_policy", "check_request_message_policy",
                     "guard_llm_request", "recheck_before_send"):
            for field, group, blocked in (
                    ("message_blacklist_qq", "456", "123"),
                    ("message_blacklist_qq", "", "123")):
                with self.subTest(hook=hook, field=field, group=group):
                    guard = plugin(gate_config())
                    event = ReadSpyEvent(group=group, text="BLACK_BODY")
                    trace = guard._trace()
                    request_id = trace.begin(event)
                    guard.config[field] = [blocked]
                    args = (event, SimpleNamespace()) if hook in (
                        "check_request_message_policy", "guard_llm_request") else (event,)
                    await getattr(guard, hook)(*args)
                    self.assertTrue(event.stopped)
                    self.assertEqual(event.body_reads, 0)
                    event.get_messages.assert_not_called()
                    self.assertEqual(event.result.chain, [])
                    row = await trace.get(request_id)
                    self.assertEqual(row["state"], "silent")
                    self.assertEqual(row["events"][-1]["reason"],
                                     event.get_extra("_livinghello_delivery_blocked"))
                    self.assertNotIn("BLACK_BODY", str(row))
                    self.assertNotIn("judged_input", row)
                    await guard.terminate()

    async def test_readonly_records_basic_background_and_stops_after_archive(self):
        for field in ("message_graylist_qq", "message_whitelist_qq"):
            guard = plugin(gate_config(**{field: ["123" if "gray" in field else "789"]}))
            event = QQEvent(components=[Plain("普通聊天"), Image.fromURL("https://invalid.test/picture")])
            guard._understanding = Mock(side_effect=AssertionError("只读不能调用理解"))
            await guard.check_incoming_message_policy(event)
            await guard.observe_message_fragments(event)
            await guard.parse_reply_input(event)
            results = [r async for r in guard.apply_hard_group_rules(event)]
            self.assertFalse(results)
            self.assertFalse(event.stopped)
            self.assertEqual(sum(map(len, guard.recent_messages.values())), 1)
            self.assertFalse(getattr(guard, "fragment_wait", None))
            await guard.stop_readonly_message_policy(event)
            self.assertTrue(event.stopped)
            trace_id = event.get_extra("_livinghello_request_id")
            row = await guard._trace().get(trace_id)
            self.assertEqual(row["judged_input"]["text"], "普通聊天")
            self.assertEqual(guard.engine.snapshot()["judged"], 0)
            await guard.terminate()

    async def test_gray_actual_at_and_name_bypass_model_only_in_group(self):
        cases = (
            ("456", [At(qq="999"), Plain("帮我")], "帮我", False),
            ("456", [Plain("助手 帮我")], "助手 帮我", False),
            # 私聊不做称呼 explicit；灰名单私聊仍按策略阻断。
            ("", [Plain("助手 帮我")], "助手 帮我", True),
        )
        for group, components, text, stopped in cases:
            provider = SimpleNamespace(text_chat=AsyncMock(side_effect=AssertionError("灰名单唤醒不能参与打分")))
            guard = plugin(gate_config(message_graylist_qq=["123"], bot_names=["助手"],
                                       apply_to_private=True), provider)
            event = QQEvent(group=group, text=text, components=components)
            await guard.check_incoming_message_policy(event)
            req = SimpleNamespace(extra_user_content_parts=[], image_urls=[])
            await guard.guard_llm_request(event, req)
            self.assertEqual(event.stopped, stopped)
            provider.text_chat.assert_not_called()
            await guard.terminate()

    async def test_only_other_all_and_quoted_at_do_not_wake(self):
        for components in ([At(qq="555")], [At(qq="all")], [Reply(id="q1", sender_id="789", chain=[At(qq="999")])]):
            guard = plugin(gate_config(message_graylist_qq=["123"]))
            event = QQEvent(components=components)
            await guard.check_incoming_message_policy(event)
            self.assertTrue(event.get_extra("_livinghello_policy_readonly"))

    async def test_direct_and_streaming_send_cancel_after_policy_change(self):
        for mode in ("enforce", "shadow"):
            guard = plugin(gate_config(gate_mode=mode))
            event = QQEvent()
            await guard.check_incoming_message_policy(event)
            guard.config["message_blacklist_qq"] = ["123"]
            await event.send(Chain([Plain("不得发送")], llm=False))
            self.assertFalse(event.sent)
            self.assertTrue(event.stopped)
            await guard.terminate()

    async def test_old_generation_invalidated_even_if_sender_still_allowed(self):
        guard = plugin(gate_config())
        event = QQEvent()
        await guard.check_request_message_policy(event, SimpleNamespace())
        guard.config["message_blacklist_qq"] = ["789"]
        await event.send(Chain([Plain("可能引用了789的旧资料")]))
        self.assertFalse(event.sent)
        self.assertEqual(event.get_extra("_livinghello_delivery_blocked"), "policy_changed")
        await guard.terminate()
