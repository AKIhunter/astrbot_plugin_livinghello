"""普通群消息补判定与群黑白灰名单开关的离线回归。"""
import asyncio
import time
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

from astrbot.api.message_components import At, Plain
from input.guard_fragments import FragmentWait

from test_context_policy import SequenceProvider, output
from test_fragment_wait import Clock, FragmentEvent, request
from test_gate import gate_config, plugin


class JudgeEvent(FragmentEvent):
    """补齐名单判定需要的平台元信息。"""

    def get_platform_name(self):
        return "aiocqhttp"

    def get_platform_id(self):
        return "local-adapter"

    def request_llm(self, *, prompt, conversation=None):
        if conversation is None:
            return super().request_llm(prompt=prompt)
        return SimpleNamespace(prompt=prompt, conversation=conversation)


def group_config(**overrides):
    config = gate_config(fragment_wait_seconds=0, bot_names=["助手"])
    config.update(overrides)
    return config


class ProactiveGroupJudgeTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.provider = SequenceProvider(output())
        self.guard = plugin(group_config(), self.provider)

    async def trigger(self, event):
        await self.guard.observe_message_fragments(event)
        return [item async for item in self.guard.coalesce_message_fragments(event)]

    async def judge(self, event):
        req = request()
        await self.guard.guard_llm_request(event, req)
        return req

    async def test_plain_group_message_triggers_by_default_even_with_whitelist(self):
        self.guard = plugin(group_config(message_whitelist_groups=["1001"]), self.provider)
        event = JudgeEvent("这个任务怎么做")
        self.assertEqual(await self.trigger(event), [("llm", "这个任务怎么做")])
        self.assertTrue(event.get_extra("_livinghello_proactive_judge_requested"))

    async def test_plugin_generated_requests_bind_current_conversation(self):
        event = JudgeEvent("群聊问题")
        conversation = SimpleNamespace(cid="current", user_id=event.unified_msg_origin)
        manager = self.guard.context.conversation_manager = SimpleNamespace(
            get_curr_conversation_id=AsyncMock(return_value=conversation.cid),
            get_conversation=AsyncMock(return_value=conversation),
            new_conversation=AsyncMock(),
        )
        request, = await self.trigger(event)
        self.assertIs(request.conversation, conversation)
        self.assertEqual(request.prompt, event.message_str)
        manager.get_conversation.assert_awaited_once_with(event.unified_msg_origin, conversation.cid)
        manager.new_conversation.assert_not_called()

        self.guard.config["empty_mention_mode"] = "persona"
        mention = JudgeEvent("", components=[At(qq="bot")], explicit=True)
        request, = [item async for item in self.guard.apply_hard_group_rules(mention)]
        self.assertIs(request.conversation, conversation)
        self.assertEqual(request.prompt, self.guard._empty_mention_persona_prompt())

        manager.get_conversation.return_value = SimpleNamespace(cid="current", user_id="other-group")
        foreign = JudgeEvent("别的会话不能进入")
        self.assertEqual(await self.trigger(foreign), [("llm", foreign.message_str)])

        manager.get_curr_conversation_id.reset_mock()
        self.guard.config["message_blacklist_qq"] = ["999"]
        blocked_history = JudgeEvent("群聊黑名单生效时仅提供可读内容", sender="123")
        self.assertEqual(await self.trigger(blocked_history), [("llm", blocked_history.message_str)])
        manager.get_curr_conversation_id.assert_not_called()

    async def test_concurrent_first_requests_share_one_conversation(self):
        first = JudgeEvent("第一句", mid="first")
        second = JudgeEvent("第二句", mid="second")
        conversation = SimpleNamespace(cid="new", user_id=first.unified_msg_origin)
        selected = None

        async def get_current(umo):
            self.assertEqual(umo, first.unified_msg_origin)
            return selected

        async def create(umo, *, platform_id):
            nonlocal selected
            self.assertEqual(umo, first.unified_msg_origin)
            self.assertEqual(platform_id, first.get_platform_id())
            await asyncio.sleep(0)
            selected = conversation.cid
            return selected

        self.guard._group_conversation_lock = asyncio.Lock()
        manager = self.guard.context.conversation_manager = SimpleNamespace(
            get_curr_conversation_id=get_current,
            get_conversation=AsyncMock(return_value=conversation),
            new_conversation=AsyncMock(side_effect=create),
        )
        replies = await asyncio.gather(self.trigger(first), self.trigger(second))
        self.assertEqual([items[0].conversation for items in replies], [conversation, conversation])
        manager.new_conversation.assert_awaited_once()

    async def test_hidden_whitelist_empty_mode_still_skips_when_whitelist_not_empty(self):
        self.guard = plugin(group_config(
            proactive_group_judge_debug="whitelist_empty",
            message_whitelist_groups=["1001"]), self.provider)
        event = JudgeEvent("这个任务怎么做")
        self.assertEqual(await self.trigger(event), [])
        self.assertFalse(event.get_extra("_livinghello_proactive_judge_requested"))

    async def test_all_mode_ignores_whitelist_but_still_skips_blacklist(self):
        self.guard = plugin(group_config(
            message_whitelist_groups=["1001"]), self.provider)
        self.assertEqual(await self.trigger(JudgeEvent("这个任务怎么做")),
                         [("llm", "这个任务怎么做")])

        self.guard = plugin(group_config(
            message_blacklist_groups=["1001"]), self.provider)
        blocked = JudgeEvent("这个任务怎么做")
        self.assertEqual(await self.trigger(blocked), [])
        self.assertFalse(blocked.get_extra("_livinghello_proactive_judge_requested"))

    async def test_disabled_lists_ignore_group_and_qq_names(self):
        for key in ("message_blacklist_groups", "message_whitelist_groups",
                    "message_graylist_groups", "message_blacklist_qq",
                    "message_whitelist_qq", "message_graylist_qq"):
            with self.subTest(key=key):
                sender = "123" if key.endswith("_qq") else "alice"
                self.guard = plugin(group_config(
                    message_lists_enabled=False, **{key: [sender]}), self.provider)
                event = JudgeEvent("这个任务怎么做", sender=sender)
                self.assertEqual(await self.trigger(event),
                                 [("llm", "这个任务怎么做")])

    async def test_disabled_lists_allow_blacklist_group_at(self):
        self.guard = plugin(group_config(
            message_lists_enabled=False,
            message_blacklist_groups=["1001"]), self.provider)
        explicit = JudgeEvent(
            "现在回我", components=[At(qq="bot"), Plain("现在回我")], explicit=True)
        self.assertEqual(await self.trigger(explicit), [])
        await self.judge(explicit)
        self.assertFalse(explicit.stopped)
        self.assertEqual(explicit.extra["_livinghello_message_policy"]["reason"], "allowed")

    async def test_disabled_lists_allow_blacklisted_qq_at(self):
        self.guard = plugin(group_config(
            message_lists_enabled=False,
            message_blacklist_qq=["123"]), self.provider)
        explicit = JudgeEvent(
            "现在回我", sender="123",
            components=[At(qq="bot"), Plain("现在回我")], explicit=True)
        self.assertEqual(await self.trigger(explicit), [])
        await self.judge(explicit)
        self.assertFalse(explicit.stopped)
        self.assertEqual(explicit.extra["_livinghello_message_policy"]["reason"], "allowed")

    async def test_disabled_lists_do_not_enable_private_when_apply_to_private_false(self):
        self.guard = plugin(group_config(
            message_lists_enabled=False,
            message_blacklist_qq=["123"],
            apply_to_private=False), self.provider)
        private = JudgeEvent("这个任务怎么做", sender="123", group="")
        self.assertFalse(self.guard._applies_to_event(private))
        req = request()
        await self.guard.guard_llm_request(private, req)
        self.assertFalse(private.stopped)
        self.assertIsNone(private.get_extra("_livinghello_decision"))
        self.assertTrue(private.get_extra("_livinghello_bypass_recorded"))
        self.assertFalse(self.guard.config.get("apply_to_private", False))

    async def test_blacklist_group_never_triggers(self):
        self.guard = plugin(group_config(message_blacklist_groups=["1001"]), self.provider)
        event = JudgeEvent("这个任务怎么做")
        self.assertEqual(await self.trigger(event), [])

    async def test_graylist_plain_message_skips_but_explicit_at_passes_through(self):
        self.guard = plugin(group_config(message_graylist_groups=["1001"]), self.provider)
        plain = JudgeEvent("这个任务怎么做")
        self.assertEqual(await self.trigger(plain), [])
        self.assertFalse(plain.get_extra("_livinghello_proactive_judge_requested"))

        explicit = JudgeEvent(
            "现在回我", components=[At(qq="bot"), Plain("现在回我")], explicit=True)
        self.assertEqual(await self.trigger(explicit), [])
        await self.judge(explicit)
        self.assertFalse(explicit.stopped)
        self.assertEqual(explicit.extra["_livinghello_message_policy"]["reason"], "gray_explicit")
        self.assertEqual(self.provider.prompts, [])

    async def test_bot_own_message_and_private_do_not_trigger(self):
        own = JudgeEvent("这个任务怎么做", sender="bot")
        self.assertEqual(await self.trigger(own), [])

        private = JudgeEvent("这个任务怎么做", group="")
        self.assertEqual(await self.trigger(private), [])

    async def test_skip_log_wording_follows_session_kind(self):
        # 私聊也会走「未补判定」，日志用词必须跟着会话类型，别印成「群消息」。
        self.guard.logger = Mock()
        await self.trigger(JudgeEvent("这个任务怎么做", group=""))
        args = self.guard.logger.warning.call_args[0]
        self.assertIn("未补判定", args[0])
        self.assertIn("key=", args[0])
        self.assertEqual(args[1], "私聊消息")
        self.assertEqual(args[3], "not_group_message")

        self.guard = plugin(group_config(message_whitelist_groups=["2002"]), self.provider)
        self.guard.logger = Mock()
        await self.trigger(JudgeEvent("这个任务怎么做", group="1001"))
        args = self.guard.logger.warning.call_args[0]
        self.assertEqual(args[1], "群消息")
        # 1001 不在白名单 2002 里，原因要落成名单拒绝而不是「非群消息」。
        self.assertEqual(args[3], "policy_outside_whitelist")

    async def test_off_mode_keeps_host_only_behavior(self):
        self.guard = plugin(group_config(
            proactive_group_judge_debug="off"), self.provider)
        event = JudgeEvent("这个任务怎么做")
        self.assertEqual(await self.trigger(event), [])

    async def test_old_proactive_group_judge_key_is_ignored(self):
        self.guard = plugin(group_config(proactive_group_judge="off"), self.provider)
        event = JudgeEvent("这个任务怎么做")
        self.assertEqual(await self.trigger(event), [("llm", "这个任务怎么做")])

    async def test_silent_decision_stops_generation(self):
        self.guard.context.provider = SequenceProvider(output("silent", 20, True, "others_talking"))
        event = JudgeEvent("这个任务怎么做")
        self.assertEqual(await self.trigger(event), [("llm", "这个任务怎么做")])
        await self.judge(event)
        self.assertTrue(event.stopped)
        self.assertEqual(event.extra["_livinghello_decision"]["action"], "silence")
        self.assertEqual(event.extra["_livinghello_decision"]["reason"], "others_talking")
        self.assertTrue(event.get_extra("_livinghello_proactive"))
        self.assertEqual(self.guard.engine.stats["gen_skipped"], 1)

    async def test_reply_decision_keeps_request_alive(self):
        self.guard.context.provider = SequenceProvider(output())
        event = JudgeEvent("这个任务怎么做")
        await self.trigger(event)
        await self.judge(event)
        self.assertFalse(event.stopped)
        self.assertTrue(event.get_extra("_livinghello_proactive"))
        self.assertEqual(event.extra["_livinghello_decision"]["action"], "reply")

    async def test_cooldown_skips_but_inflight_keeps_new_question(self):
        self.guard = plugin(group_config(proactive_cooldown_seconds=60), self.provider)
        self.guard.last_proactive_reply["1001"] = time.monotonic()
        self.assertEqual(await self.trigger(JudgeEvent("这个任务怎么做")), [])

        self.guard = plugin(group_config(), self.provider)
        self.guard.proactive_inflight_until["1001"] = time.monotonic() + 30
        self.assertEqual(await self.trigger(JudgeEvent("这个任务怎么做")),
                         [("llm", "这个任务怎么做")])

    async def test_fragment_batch_triggers_only_once_with_merged_text(self):
        clock = Clock()
        guard = plugin(gate_config(fragment_wait_seconds=3, bot_names=["助手"]), self.provider)
        guard.fragment_wait = FragmentWait(clock)
        first = JudgeEvent("我想问")
        second = JudgeEvent("这个任务怎么做", mid="2")

        clock.now = 0
        await guard.observe_message_fragments(first)
        clock.now = 2
        await guard.observe_message_fragments(second)
        clock.now = first.extra["_livinghello_fragment_ticket"].batch.deadline
        self.assertEqual(
            [item async for item in guard.coalesce_message_fragments(second)],
            [("llm", "我想问\n这个任务怎么做")])
        self.assertTrue(second.get_extra("_livinghello_proactive_judge_requested"))
        self.assertFalse(first.get_extra("_livinghello_proactive_judge_requested"))


if __name__ == "__main__":
    unittest.main()
