"""碎片安静期、单次判断、归档原文及撤回配套的离线时序回归。"""
import asyncio
import json
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from astrbot.api.message_components import At, Image, Plain, Reply
from input.guard_fragments import FragmentWait
from console.guard_webui import EDITABLE, _coerce, _load_schema_subset
from test_context_policy import SequenceProvider, output
from test_gate import gate_config, plugin
from test_reply_delivery import Event, recall as delivery_recall


class Clock:
    now = 0

    def __call__(self):
        return self.now


class FragmentEvent(Event):
    def __init__(self, text="现在的问题", sender="alice", group="1001", mid="1",
                 components=None, explicit=False, scope=None):
        super().__init__(group, mid)
        self.message_str = text
        self.sender = sender
        self.components = components if components is not None else [Plain(text)]
        self.is_at_or_wake_command = explicit
        self.unified_msg_origin = scope or f"qq:{'group' if group else 'friend'}:{group or sender}"

    def get_sender_id(self):
        return self.sender

    def get_messages(self):
        return self.components

    def plain_result(self, text):
        return ("plain", text)

    def request_llm(self, *, prompt):
        return ("llm", prompt)


def request():
    return SimpleNamespace(prompt="宿主已经构造的原始问题", image_urls=[], extra_user_content_parts=[])


def recall(event, mid="1"):
    notice = delivery_recall(event, mid)
    notice.unified_msg_origin = event.unified_msg_origin
    return notice


class QueueTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.clock = Clock()
        self.queue = FragmentWait(self.clock)

    def observe(self, mid, key=("qq:group:1001", "alice"), explicit=False, text="问",
                max_wait=0):
        return self.queue.observe(object(), key, {"text": text, "message_id": mid}, 3,
                                  explicit, mid, max_wait=max_wait)

    async def test_three_seconds_restart_after_each_same_user_message(self):
        a = self.observe("a", explicit=True)
        self.assertEqual(a.batch.deadline, 3)
        self.clock.now = 2
        b = self.observe("b")
        self.assertEqual(b.batch.deadline, 5)
        self.clock.now = 4
        c = self.observe("c")
        self.assertEqual(c.batch.deadline, 7)
        self.assertTrue(c.batch.explicit)
        self.assertIsNone(await self.queue.wait(a))
        self.assertIsNone(await self.queue.wait(b))
        self.clock.now = 7
        self.assertEqual(await self.queue.wait(c), (a, b, c))
        self.assertIsNone(await self.queue.wait(c))
        self.assertFalse(self.queue.batches)

    async def test_total_cap_is_ignored_when_user_keeps_talking(self):
        a = self.observe("a", max_wait=5)
        self.assertEqual(a.batch.deadline, 3)
        self.clock.now = 2
        b = self.observe("b", max_wait=5)
        self.assertEqual(b.batch.deadline, 5)
        self.clock.now = 4
        c = self.observe("c", max_wait=5)
        # 废弃总上限：续发继续重置静默期。
        self.assertEqual(c.batch.deadline, 7)
        self.assertIsNone(await self.queue.wait(a))
        self.assertIsNone(await self.queue.wait(b))
        self.clock.now = 7
        self.assertEqual(await self.queue.wait(c), (a, b, c))

    async def test_total_cap_shorter_than_quiet_window_is_ignored(self):
        a = self.observe("a", max_wait=2)
        self.assertEqual(a.batch.deadline, 3)
        self.clock.now = 1
        b = self.observe("b", max_wait=2)
        self.assertEqual(b.batch.deadline, 4)
        self.clock.now = 4
        self.assertEqual(await self.queue.wait(b), (a, b))
        c = self.observe("c", max_wait=2)
        self.assertIsNot(b.batch, c.batch)
        self.assertEqual(c.batch.deadline, 7)

    async def test_zero_total_cap_keeps_extending(self):
        a = self.observe("a", max_wait=0)
        self.clock.now = 2
        b = self.observe("b", max_wait=0)
        self.assertEqual(b.batch.deadline, 5)
        self.clock.now = 4
        c = self.observe("c", max_wait=0)
        # 0=不限：续发继续重置静默期，不产生总上限。
        self.assertEqual(c.batch.deadline, 7)
        self.clock.now = 7
        self.assertEqual(await self.queue.wait(c), (a, b, c))

    async def test_other_user_and_other_scope_never_reset_deadline(self):
        a = self.observe("a")
        self.clock.now = 2
        b = self.observe("b", ("qq:group:1001", "bob"))
        c = self.observe("c", ("telegram:group:1001", "alice"))
        d = self.observe("d", ("qq:friend:alice", "alice"))
        self.assertEqual(a.batch.deadline, 3)
        self.clock.now = 5
        for ticket in (a, b, c, d):
            self.assertEqual(await self.queue.wait(ticket), (ticket,))

    async def test_new_message_at_deadline_starts_next_batch(self):
        a = self.observe("a", explicit=True)
        self.clock.now = 3
        b = self.observe("b")
        self.assertIsNot(a.batch, b.batch)
        self.assertFalse(b.batch.explicit)
        self.assertEqual(await self.queue.wait(a), (a,))
        self.assertIs(self.queue.batches[b.batch.key], b.batch)
        self.clock.now = 6
        self.assertEqual(await self.queue.wait(b), (b,))

    async def test_duplicate_platform_id_does_not_extend_quiet_period(self):
        a = self.observe("a")
        self.clock.now = 2
        duplicate = self.observe("a")
        self.assertEqual(duplicate.reason, "fragment_duplicate")
        self.assertEqual(a.batch.deadline, 3)
        self.assertIsNone(await self.queue.wait(duplicate))
        self.clock.now = 3
        self.assertEqual(await self.queue.wait(a), (a,))
        self.assertEqual(self.observe("a").reason, "fragment_duplicate")

    async def test_message_ids_are_isolated_by_full_scope(self):
        a = self.observe("a")
        b = self.observe("a", ("qq:group:1002", "alice"))
        self.assertIsNot(a.batch, b.batch)
        self.assertFalse(b.reason)

    async def test_waiter_is_released_immediately_when_superseded(self):
        a = self.observe("a")
        task = asyncio.create_task(self.queue.wait(a))
        await asyncio.sleep(0)
        self.clock.now = 1
        b = self.observe("b")
        self.assertIsNone(await asyncio.wait_for(task, 0.2))
        self.clock.now = 4
        self.assertEqual(await self.queue.wait(b), (a, b))

    async def test_cancellation_does_not_replay_partial_batch(self):
        a = self.observe("a")
        task = asyncio.create_task(self.queue.wait(a))
        await asyncio.sleep(0)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        self.clock.now = 3
        self.assertIsNone(await self.queue.wait(a))
        self.assertFalse(self.queue.batches)

    async def test_reload_cancels_waiters_and_clears_transient_state(self):
        a = self.observe("a")
        task = asyncio.create_task(self.queue.wait(a))
        await asyncio.sleep(0)
        await self.queue.close()
        self.assertTrue(task.cancelled())
        self.assertFalse(self.queue.batches)
        self.assertFalse(self.queue.seen)
        self.assertEqual(self.observe("b").reason, "fragment_closed")

    async def test_overflow_closes_batch_without_dropping(self):
        self.queue.MAX_MESSAGES = 3
        a = self.observe("a")
        b = self.observe("b")
        c = self.observe("c")
        self.assertTrue(c.batch.finished)
        self.assertFalse(c.batch.blocked)
        self.assertEqual(c.batch.close_reason, "max_messages")
        self.assertEqual(await self.queue.wait(c), (a, b, c))
        self.clock.now = 3
        d = self.observe("d")
        self.clock.now = 6
        self.assertEqual(await self.queue.wait(d), (d,))

    async def test_character_limit_closes_without_truncating(self):
        self.queue.MAX_CHARACTERS = 2
        a = self.observe("a", text="完整问题不能被截断")
        self.assertTrue(a.batch.finished)
        self.assertEqual(a.batch.close_reason, "max_characters")
        self.assertEqual(await self.queue.wait(a), (a,))
        self.assertEqual(a.batch.items[0], a)

    async def test_capacity_rejects_new_session_without_evicting_waiter(self):
        self.queue.CAPACITY = 1
        a = self.observe("a")
        b = self.observe("b", ("other", "bob"))
        self.assertEqual(b.reason, "fragment_capacity")
        self.clock.now = 3
        self.assertEqual(await self.queue.wait(a), (a,))

    async def test_real_quiet_timer_never_finishes_early(self):
        queue = FragmentWait()
        started = time.monotonic()
        a = queue.observe(object(), ("scope", "alice"), {"text": "问"}, 0.02)
        result = await queue.wait(a)
        self.assertEqual(result, (a,))
        self.assertGreaterEqual(time.monotonic() - started, 0.02)


class PipelineTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.clock = Clock()
        self.provider = SequenceProvider(output())
        self.guard = plugin(gate_config(fragment_wait_seconds=3, bot_names=["助手"]),
                            self.provider)
        self.guard.fragment_wait = FragmentWait(self.clock)
        self.archived = []

    async def incoming(self, event, stamp=0):
        self.clock.now = stamp
        await self.guard.observe_message_fragments(event)
        await self.guard.prepare_reply_delivery(event)
        if event.get_group_id():
            results = [item async for item in self.guard.apply_hard_group_rules(event)]
            self.assertEqual(results, [])
        # 在淘汰旧触发前逐条记录原始消息，保留每条来源的作者与时间。
        self.archived.append((event.message_str, list(event.get_messages())))
        return event

    async def finish(self, event):
        ticket = event.get_extra("_livinghello_fragment_ticket")
        if ticket and ticket.batch:
            self.clock.now = ticket.batch.deadline
        return [item async for item in self.guard.coalesce_message_fragments(event)]

    async def judge(self, event):
        req = request()
        await self.guard.guard_llm_request(event, req)
        return req

    async def test_pre_gate_schema_and_runtime_default_are_off(self):
        schema = _load_schema_subset()
        self.assertIs(schema["fragment_pre_gate_enabled"]["default"], False)
        config = gate_config(fragment_wait_seconds=3)
        config.pop("fragment_pre_gate_enabled")
        self.guard = plugin(config, self.provider)
        self.guard.fragment_wait = FragmentWait(self.clock)
        event = FragmentEvent("普通聊天")
        await self.guard.observe_message_fragments(event)
        self.assertIsNotNone(event.get_extra("_livinghello_fragment_ticket"))
        self.assertEqual(len(self.provider.prompts), 0)

    async def test_pre_gate_off_keeps_final_gate_path(self):
        config = gate_config(fragment_wait_seconds=3,
                             fragment_pre_gate_enabled=False)
        self.guard = plugin(config, self.provider)
        self.guard.fragment_wait = FragmentWait(self.clock)
        event = FragmentEvent("普通聊天")
        await self.guard.observe_message_fragments(event)
        self.assertEqual(len(self.provider.prompts), 0)
        await self.guard.prepare_reply_delivery(event)
        requests = await self.finish(event)
        self.assertEqual(len(requests), 1)
        await self.judge(event)
        self.assertFalse(event.stopped)
        # 关闭预 gate 后，只保留封批后的最终 gate 一次模型调用。
        self.assertEqual(len(self.provider.prompts), 1)

    async def test_one_incoming_group_message_increments_revision_once(self):
        base = self.guard.context_revision["1001"]
        await self.incoming(FragmentEvent("一句话", mid="rev1"))
        self.assertEqual(self.guard.context_revision["1001"], base + 1)
        await self.incoming(FragmentEvent("第二句", mid="rev2"))
        self.assertEqual(self.guard.context_revision["1001"], base + 2)

    async def test_pre_gate_on_calls_model_before_wait(self):
        self.guard.config.update(fragment_pre_gate_enabled=True,
                                 fragment_wait_seconds=3)
        event = FragmentEvent("普通聊天")
        await self.guard.observe_message_fragments(event)
        self.assertIsNotNone(event.get_extra("_livinghello_fragment_ticket"))
        self.assertEqual(len(self.provider.prompts), 1)

    async def test_pre_gate_silent_does_not_wait_or_create_batch(self):
        provider = SequenceProvider(output("silent", 20, False, "others_talking"))
        self.guard.context.provider = provider
        self.guard.config.update(fragment_pre_gate_enabled=True, fragment_wait_seconds=3)
        event = FragmentEvent("普通聊天")
        await self.guard.observe_message_fragments(event)
        self.assertIsNone(event.get_extra("_livinghello_fragment_ticket"))
        self.assertEqual(event.get_extra("_livinghello_pre_gate"), "silence")
        await self.guard.prepare_reply_delivery(event)
        results = [item async for item in self.guard.coalesce_message_fragments(event)]
        self.assertEqual(results, [])
        self.assertTrue(event.stopped)
        self.assertEqual(len(provider.prompts), 1)

    async def test_fragment_batch_yields_one_request_and_one_judgement(self):
        provider = SequenceProvider(output())
        self.guard.context.provider = provider
        self.guard.config.update(fragment_pre_gate_enabled=True, fragment_wait_seconds=3)
        first = FragmentEvent("第一段", mid="1")
        second = FragmentEvent("第二段", mid="2")
        await self.guard.observe_message_fragments(first)
        await self.guard.observe_message_fragments(second)
        await self.guard.prepare_reply_delivery(second)
        requests = await self.finish(second)
        self.assertEqual(len(requests), 1)
        await self.judge(second)
        self.assertFalse(second.stopped)
        self.assertEqual(len(provider.prompts), 1)

    async def test_silent_message_stays_in_context_for_next_judgement(self):
        provider = SequenceProvider(
            output("silent", 20, True, "others_talking"), output())
        self.guard.context.provider = provider
        self.guard.config.update(fragment_pre_gate_enabled=True, fragment_wait_seconds=3)
        first = FragmentEvent("A_SILENT_CONTEXT", sender="alice", mid="a")
        await self.guard.observe_message_fragments(first)
        self.assertIsNone(first.get_extra("_livinghello_fragment_ticket"))
        self.assertEqual(first.get_extra("_livinghello_pre_gate"), "silence")
        self.assertEqual(await self.finish(first), [])
        self.assertTrue(first.stopped)
        rows = self.guard.recent_messages[self.guard._group_key(first)]
        self.assertTrue(any("A_SILENT_CONTEXT" in row for _, row in rows))

        second = FragmentEvent("B_NEW_QUESTION", sender="bob", mid="b")
        await self.guard.observe_message_fragments(second)
        self.assertIsNotNone(second.get_extra("_livinghello_fragment_ticket"))
        await self.guard.prepare_reply_delivery(second)
        await self.finish(second)
        req = await self.judge(second)
        self.assertFalse(second.stopped)
        # B 的闸门 prompt 和主模型注入都应包含 A；A 不应再次进入回复流程。
        self.assertIn("A_SILENT_CONTEXT", provider.prompts[1])
        joined = "\n".join(getattr(part, "text", "") for part in req.extra_user_content_parts)
        self.assertIn("A_SILENT_CONTEXT", joined)
        self.assertEqual(len(provider.prompts), 2)
        self.assertIsNone(first.get_extra("_livinghello_fragment_ticket"))

    async def test_pre_gate_reply_enters_wait_then_no_second_decision(self):
        # 只给一次输出：若封批后再次 engine.decide，SequenceProvider 会耗尽并报错。
        provider = SequenceProvider(output())
        self.guard.context.provider = provider
        self.guard.config.update(fragment_pre_gate_enabled=True, fragment_wait_seconds=3)
        event = FragmentEvent("普通聊天")
        await self.guard.observe_message_fragments(event)
        ticket = event.get_extra("_livinghello_fragment_ticket")
        self.assertIsNotNone(ticket)
        await self.guard.prepare_reply_delivery(event)
        await self.finish(event)
        await self.judge(event)
        self.assertFalse(event.stopped)
        self.assertEqual(len(provider.prompts), 1)

    async def test_pre_gate_uses_recent_context_and_memory(self):
        provider = SequenceProvider(output())
        self.guard.context.provider = provider
        self.guard.config.update(fragment_pre_gate_enabled=True, fragment_wait_seconds=3)
        old = FragmentEvent("上一句背景", sender="bob", mid="old")
        self.guard._record_incoming(old, self.guard._group_key(old))
        self.guard._recall_gate_memory = AsyncMock(return_value=["记忆里的关键事实"])
        event = FragmentEvent("接着聊")
        await self.guard.observe_message_fragments(event)
        self.assertIsNotNone(event.get_extra("_livinghello_pre_gate_decision"))
        self.assertIn("上一句背景", provider.prompts[0])
        self.assertIn("记忆里的关键事实", provider.prompts[0])
        cost = event.get_extra("_livinghello_pre_gate_cost")
        self.assertGreaterEqual(cost["context_count"], 1)
        self.assertGreaterEqual(cost["memory_lines"], 1)
        self.assertGreater(cost["latency_ms"], -1)
        self.assertGreater(cost["prompt_chars"], 0)
        self.assertGreater(cost["estimated_tokens"], 0)
        self.assertGreaterEqual(cost["model_calls"], 1)
        self.assertIs(self.guard._recall_gate_memory.await_args.kwargs["include_emotion"],
                      False)

    async def test_pre_gate_memory_does_not_read_emotion_state(self):
        event = FragmentEvent("普通聊天")
        with patch("main.state_lines", AsyncMock(
                side_effect=AssertionError("预 gate 不应读取 LE 情绪"))):
            lines = await self.guard._recall_gate_memory(
                event, None, include_emotion=False)
        self.assertEqual(lines, [])

    async def test_pre_gate_includes_image_summary(self):
        provider = SequenceProvider(output())
        self.guard.context.provider = provider
        self.guard.config.update(fragment_pre_gate_enabled=True, fragment_wait_seconds=3)
        image = Image.fromURL("https://example.invalid/gate.png")
        event = FragmentEvent("看图", components=[Plain("看图"), image])
        event.set_extra("_livinghello_understanding",
                        SimpleNamespace(vision_summary="画面里是一只猫"))
        await self.guard.observe_message_fragments(event)
        self.assertIsNotNone(event.get_extra("_livinghello_pre_gate_decision"))
        self.assertIn("画面里是一只猫", provider.prompts[0])
        self.assertGreaterEqual(event.get_extra("_livinghello_pre_gate_cost")["image_count"], 0)

    async def test_fragments_share_one_pre_gate_decision(self):
        provider = SequenceProvider(output())
        self.guard.context.provider = provider
        self.guard.config.update(fragment_pre_gate_enabled=True, fragment_wait_seconds=3)
        first = FragmentEvent("第一段")
        second = FragmentEvent("第二段", mid="2")
        await self.guard.observe_message_fragments(first)
        await self.guard.observe_message_fragments(second)
        await self.guard.prepare_reply_delivery(second)
        await self.finish(second)
        await self.judge(second)
        self.assertFalse(second.stopped)
        # 首条预 gate 一次；续发不再调用，封批后也不再调用。
        self.assertEqual(len(provider.prompts), 1)
        self.assertIsNotNone(second.get_extra("_livinghello_pre_gate_decision"))

    async def test_fragment_gate_prompt_uses_short_lines_and_keeps_save_view(self):
        provider = SequenceProvider(output())
        self.guard.context.provider = provider
        self.guard.config.update(fragment_wait_seconds=3)
        events = [FragmentEvent("第一段", mid="1"),
                  FragmentEvent("第二段", mid="2"),
                  FragmentEvent("第三段", mid="3")]
        for event in events:
            await self.guard.observe_message_fragments(event)
        last = events[-1]
        await self.guard.prepare_reply_delivery(last)
        ticket = last.get_extra("_livinghello_fragment_ticket")
        self.clock.now = ticket.batch.deadline
        # 普通批封批会产出宿主请求；这里只要它把碎片挂到事件上。
        [item async for item in self.guard.coalesce_message_fragments(last)]
        await self.guard.guard_llm_request(last, request())
        self.assertEqual(len(provider.prompts), 1)
        data = json.loads(provider.prompts[0].splitlines()[1])
        current = data["current_message"]
        self.assertEqual(current["text"], "第一段\n第二段\n第三段")
        lines = current["fragment_messages"]
        self.assertEqual(len(lines), 3)
        for line, text in zip(lines, ("第一段", "第二段", "第三段")):
            self.assertTrue(line.startswith("["))
            self.assertNotIn(text, line)
        for key in ("platform", "message_policy_revision", "explicit_call",
                    "recent_images_available", "session_id", "session_type",
                    "group_id", "private_qq", "bot_id"):
            self.assertNotIn(key, current)
        save = self.guard.engine.log.ring[-1]["chat_data"]
        self.assertIn("platform", save["current_message"])
        self.assertIn("session_id", save["current_message"])
        self.assertEqual(save["current_message"]["fragment_messages"][0]["text"],
                         "第一段")
        self.assertIn("platform",
                      save["current_message"]["fragment_messages"][0])

    async def test_pre_gate_reply_is_not_redecided_after_fragments(self):
        provider = SequenceProvider(output())
        self.guard.context.provider = provider
        self.guard.config.update(fragment_pre_gate_enabled=True, fragment_wait_seconds=3)
        event = FragmentEvent("普通聊天")
        await self.guard.observe_message_fragments(event)
        self.assertIsNotNone(event.get_extra("_livinghello_fragment_ticket"))
        await self.guard.prepare_reply_delivery(event)
        await self.finish(event)
        await self.judge(event)
        self.assertFalse(event.stopped)
        self.assertEqual(len(provider.prompts), 1)

    async def test_empty_at_then_question_merges_into_one_direct_reply(self):
        a = await self.incoming(FragmentEvent("", components=[At(qq="bot")]))
        b = await self.incoming(FragmentEvent("我想问", mid="2"), 2)
        c = await self.incoming(FragmentEvent("怎么加点", mid="3"), 4)
        await self.finish(a)
        await self.finish(b)
        self.assertTrue(a.stopped and b.stopped)
        self.assertEqual(await self.finish(c), [])
        self.assertFalse(c.stopped)
        self.assertTrue(c.is_at_or_wake_command)
        req = await self.judge(c)
        self.assertEqual(self.provider.prompts, [])
        self.assertEqual(len(c.extra["_livinghello_fragments"]), 3)
        self.assertTrue(c.extra["_livinghello_fragment_judged"])
        self.assertNotIn("_livinghello_empty_mention_persona", c.extra)
        self.assertIn("我想问", req.extra_user_content_parts[0].text)
        self.assertEqual(req.prompt, "宿主已经构造的原始问题")
        self.assertEqual([row[0] for row in self.archived], ["", "我想问", "怎么加点"])
        self.assertEqual(a.message_str, "")
        self.assertIs(a.get_messages()[0], self.archived[0][1][0])
        self.assertEqual(c.message_str, "怎么加点")

    async def test_native_at_is_not_silenced_as_other_talk_or_missing_context(self):
        for reason in ("others_talking", "context_missing"):
            with self.subTest(reason=reason):
                provider = SequenceProvider(output("silent", 20, False, reason))
                self.guard.context.provider = provider
                event = await self.incoming(FragmentEvent(
                    "现在回我", mid=reason, components=[At(qq="bot"), Plain("现在回我")]))
                await self.finish(event)
                await self.judge(event)
                self.assertFalse(event.stopped)
                self.assertEqual(provider.prompts, [])
                self.assertNotIn("_livinghello_decision", event.extra)
                self.assertEqual(self.guard.engine.stats["model_calls"], 0)

    async def test_native_at_works_without_host_wake_flag(self):
        event = await self.incoming(FragmentEvent(
            "现在回我", components=[At(qq="bot"), Plain("现在回我")]))
        await self.finish(event)
        event.is_at_or_wake_command = False
        await self.judge(event)
        self.assertFalse(event.stopped)
        self.assertEqual(self.provider.prompts, [])

    async def test_only_at_other_user_still_blocks_but_bot_and_other_can_reply(self):
        other = FragmentEvent("帮我看看", mid="other", components=[At(qq="bob"), Plain("帮我看看")])
        # 硬规则可能已在归档之前阻断；请求边界也必须阻断，不能靠宿主唤醒标记放行。
        other.is_at_or_wake_command = True
        await self.judge(other)
        self.assertTrue(other.stopped)
        both = await self.incoming(FragmentEvent(
            "帮他看看", mid="both", components=[At(qq="bot"), At(qq="bob"), Plain("帮他看看")]))
        await self.finish(both)
        await self.judge(both)
        self.assertFalse(both.stopped)
        self.assertEqual(self.provider.prompts, [])

    async def test_plain_text_containing_name_is_explicit(self):
        self.guard.context.provider = SequenceProvider(output("silent", 20, False, "others_talking"))
        event = await self.incoming(FragmentEvent("@助手 现在回我"))
        await self.finish(event)
        await self.judge(event)
        self.assertFalse(event.stopped)
        self.assertEqual(len(self.guard.context.provider.prompts), 0)
        self.assertTrue(event.get_extra("_livinghello_bypass_reply"))

    async def test_native_at_keeps_active_proactive_request_and_duplicate_protection(self):
        self.guard.last_proactive_reply["1001"] = time.monotonic()
        self.guard.config["proactive_cooldown_seconds"] = 60
        self.guard.config["duplicate_window_seconds"] = 120
        self.guard.proactive_inflight_until["1001"] = time.monotonic() + 30
        inflight = self.guard.proactive_inflight_until["1001"]
        event = await self.incoming(FragmentEvent(
            "现在回我", components=[At(qq="bot"), Plain("现在回我")]))
        await self.finish(event)
        await self.judge(event)
        response = SimpleNamespace(completion_text="收到")
        await self.guard.suppress_no_reply_and_track(event, response)
        self.assertEqual(response.completion_text, "收到")
        self.assertFalse(event.stopped)
        self.assertFalse(event.get_extra("_livinghello_proactive", False))
        self.assertEqual(self.guard.proactive_inflight_until["1001"], inflight)
        await self.guard.recheck_before_send(event)
        await event.send(event.result)
        await self.guard.track_sent_message(event)
        repeat = await self.incoming(FragmentEvent(
            "现在回我", mid="repeat", components=[At(qq="bot"), Plain("现在回我")]))
        await self.finish(repeat)
        await self.judge(repeat)
        self.assertTrue(repeat.stopped)
        self.assertEqual(self.provider.prompts, [])

    async def test_native_at_keeps_expiry_check_but_context_advance_only_marks(self):
        expired = await self.incoming(FragmentEvent(
            "现在回我", mid="expired", components=[At(qq="bot"), Plain("现在回我")]))
        await self.finish(expired)
        await self.judge(expired)
        self.assertFalse(expired.stopped)
        expired.set_extra("_livinghello_recorded_at",
                          time.monotonic() - self.guard.engine.reply_max_age() - 1)
        await self.guard.recheck_before_send(expired)
        self.assertTrue(expired.stopped)
        self.assertEqual(expired.extra["_livinghello_delivery_blocked"], "message_expired")
        self.assertEqual(expired.result.chain, [])
        self.assertEqual(self.provider.prompts, [])

        advanced = await self.incoming(FragmentEvent(
            "现在回我", mid="advanced", components=[At(qq="bot"), Plain("现在回我")]))
        await self.finish(advanced)
        await self.judge(advanced)
        self.assertFalse(advanced.stopped)
        # 新设计：群友插话只刷新上下文，已生成的回复照常发送。
        self.guard.context_revision["1001"] += 1
        await self.guard.recheck_before_send(advanced)
        self.assertFalse(advanced.stopped)
        self.assertTrue(advanced.result.chain)
        self.assertTrue(advanced.get_extra("_livinghello_context_advanced"))
        self.assertIsNone(advanced.get_extra("_livinghello_delivery_blocked"))
        self.assertEqual(self.provider.prompts, [])

    async def test_native_at_ignores_recall_after_fragment_window(self):
        self.guard.config.update(reply_recall_group=True, reply_recall_private=True)
        a = await self.incoming(FragmentEvent(
            "原问题", components=[At(qq="bot"), Plain("原问题")]))
        b = await self.incoming(FragmentEvent("补充", mid="2"), 2)
        await self.finish(a)
        await self.finish(b)
        await self.judge(b)
        self.assertFalse(b.stopped)
        self.assertEqual(self.provider.prompts, [])
        await self.guard.prepare_reply_delivery(recall(a, mid="1"))
        response = SimpleNamespace(completion_text="不能发送的回答")
        await self.guard.suppress_no_reply_and_track(b, response)
        self.assertEqual(response.completion_text, "不能发送的回答")
        await b.send(b.result)
        self.assertTrue(b.sent)

    async def test_native_at_keeps_generated_reply_and_no_reply_checks(self):
        for reason in ("context_changed", "no_reply"):
            with self.subTest(reason=reason):
                event = await self.incoming(FragmentEvent(
                    "现在回我", mid=reason, components=[At(qq="bot"), Plain("现在回我")]))
                await self.finish(event)
                await self.judge(event)
                if reason == "context_changed":
                    self.guard.context_revision["1001"] += 1
                response = SimpleNamespace(completion_text=(
                    "旧回复" if reason == "context_changed" else "[[ASTRBOT_NO_REPLY]]"))
                await self.guard.suppress_no_reply_and_track(event, response)
                self.assertEqual(response.completion_text, "旧回复" if reason == "context_changed" else "")
                self.assertEqual(self.provider.prompts, [])

    async def test_name_call_fragment_bypasses_gate_and_arms_early_ack(self):
        self.guard.config.update(
            reply_early_ack_seconds=0.001, reply_early_ack_cooldown_seconds=0)
        self.guard.context.send_message = AsyncMock()
        event = await self.incoming(FragmentEvent("助手，在吗"))
        await self.finish(event)
        self.assertTrue(event.is_at_or_wake_command)
        await self.judge(event)
        self.assertFalse(event.stopped)
        self.assertEqual(self.provider.prompts, [])
        self.assertTrue(event.extra["_livinghello_fragment_judged"])
        task = event.get_extra("_livinghello_early_ack")
        self.assertIsNotNone(task)
        await task
        self.guard.context.send_message.assert_awaited_once()

    async def test_name_call_bypasses_gate_like_at(self):
        self.guard.context.provider = SequenceProvider(output("silent", 20, True, "conversation_ended"))
        a = await self.incoming(FragmentEvent("助手，帮我看看"))
        b = await self.incoming(FragmentEvent("算了，不用回了", mid="2"), 2)
        await self.finish(a)
        await self.finish(b)
        await self.judge(b)
        self.assertFalse(b.stopped)
        self.assertEqual(self.guard.context.provider.prompts, [])
        self.assertTrue(b.extra["_livinghello_fragment_judged"])

    async def test_explicit_batch_bypasses_cooldown_and_preserves_other_inflight(self):
        self.guard.last_proactive_reply["1001"] = time.monotonic()
        self.guard.config["proactive_cooldown_seconds"] = 60
        self.guard.proactive_inflight_until["1001"] = time.monotonic() + 30
        inflight = self.guard.proactive_inflight_until["1001"]
        event = await self.incoming(FragmentEvent("助手，在吗"))
        await self.finish(event)
        await self.judge(event)
        self.assertFalse(event.stopped)
        self.assertTrue(event.extra["_livinghello_fragment_judged"])
        self.assertFalse(event.get_extra("_livinghello_proactive", False))
        response = SimpleNamespace(completion_text="在呢。")
        await self.guard.suppress_no_reply_and_track(event, response)
        self.assertEqual(self.guard.proactive_inflight_until["1001"], inflight)

    async def test_silent_explicit_batch_does_not_unlock_other_proactive_request(self):
        self.guard.context.provider = SequenceProvider(output("silent", 20, True, "conversation_ended"))
        self.guard.proactive_inflight_until["1001"] = time.monotonic() + 30
        inflight = self.guard.proactive_inflight_until["1001"]
        event = await self.incoming(FragmentEvent("助手，别回"))
        await self.finish(event)
        await self.judge(event)
        self.assertFalse(event.stopped)
        response = SimpleNamespace(completion_text="[[ASTRBOT_NO_REPLY]]")
        await self.guard.suppress_no_reply_and_track(event, response)
        self.assertEqual(self.guard.proactive_inflight_until["1001"], inflight)

    async def test_ordinary_messages_are_also_coalesced_once(self):
        a = await self.incoming(FragmentEvent("我想问"))
        b = await self.incoming(FragmentEvent("这个任务怎么做", mid="2"), 2)
        await self.finish(a)
        await self.finish(b)
        await self.judge(b)
        self.assertTrue(a.stopped)
        self.assertFalse(b.stopped)
        self.assertTrue(b.extra["_livinghello_proactive"])
        self.assertEqual(len(self.provider.prompts), 1)

    async def test_other_user_not_in_batch_and_does_not_reset_original_deadline(self):
        a = await self.incoming(FragmentEvent("助手，我想问"))
        await self.incoming(FragmentEvent("别人说话", sender="bob", mid="2"), 2)
        self.assertEqual(a.extra["_livinghello_fragment_ticket"].batch.deadline, 3)
        await self.finish(a)
        req = await self.judge(a)
        self.assertEqual(len(a.extra["_livinghello_fragments"]), 1)
        self.assertNotIn("别人说话", req.extra_user_content_parts[0].text)

    async def test_private_switch_is_independent_of_participation_filter(self):
        self.guard.config["fragment_wait_private"] = True
        a = await self.incoming(FragmentEvent("我想问", group=""))
        b = await self.incoming(FragmentEvent("这个任务怎么做", group="", mid="2"), 2)
        await self.finish(a)
        await self.finish(b)
        req = await self.judge(b)
        self.assertTrue(a.stopped)
        self.assertFalse(b.stopped)
        self.assertIn("我想问", req.extra_user_content_parts[0].text)
        self.assertEqual(self.provider.prompts, [])

    async def test_group_batch_has_no_independent_total_cap(self):
        self.guard.config["fragment_max_wait_seconds"] = 5
        a = await self.incoming(FragmentEvent("我想问"))
        first_deadline = a.extra["_livinghello_fragment_ticket"].batch.deadline
        b = await self.incoming(FragmentEvent("再补充", mid="2"), 2)
        second_deadline = b.extra["_livinghello_fragment_ticket"].batch.deadline
        c = await self.incoming(FragmentEvent("还有", mid="3"), 4)
        third_deadline = c.extra["_livinghello_fragment_ticket"].batch.deadline
        # 续发只重置静默期；fragment_max_wait_seconds 已废弃，不再截断总时长。
        self.assertEqual(first_deadline, 3)
        self.assertEqual(second_deadline, 5)
        self.assertEqual(third_deadline, 7)
        await self.finish(a)
        await self.finish(b)
        await self.finish(c)
        self.assertEqual(len(c.extra["_livinghello_fragments"]), 3)

    async def test_private_batch_honors_total_cap_only_when_switch_is_on(self):
        self.guard.config.update(fragment_wait_private=True, fragment_max_wait_seconds=5)
        a = await self.incoming(FragmentEvent("我想问", group=""))
        first_deadline = a.extra["_livinghello_fragment_ticket"].batch.deadline
        b = await self.incoming(FragmentEvent("再补充", group="", mid="2"), 2)
        second_deadline = b.extra["_livinghello_fragment_ticket"].batch.deadline
        self.assertEqual(first_deadline, 3)
        self.assertEqual(second_deadline, 5)
        await self.finish(a)
        await self.finish(b)
        self.assertTrue(a.stopped)
        self.assertFalse(b.stopped)
        self.assertIn("我想问", b.extra["_livinghello_fragments"][0]["text"])

    async def test_private_without_switch_has_no_fragment_batch(self):
        self.guard.config["fragment_max_wait_seconds"] = 5
        a = await self.incoming(FragmentEvent("我想问", group=""))
        b = await self.incoming(FragmentEvent("再补充", group="", mid="2"), 2)
        self.assertIsNone(a.get_extra("_livinghello_fragment_ticket"))
        self.assertIsNone(b.get_extra("_livinghello_fragment_ticket"))

    async def test_private_filter_and_fragment_wait_can_both_be_enabled(self):
        self.guard.config.update(fragment_wait_private=True, apply_to_private=True)
        event = await self.incoming(FragmentEvent("我想问任务怎么做", group=""))
        await self.finish(event)
        await self.judge(event)
        self.assertFalse(event.stopped)
        # 私聊接管后不跑参与闸门，直接放行给主模型。
        self.assertEqual(len(self.provider.prompts), 0)
        self.assertTrue(event.get_extra("_livinghello_bypass_reply"))

    async def test_private_default_does_not_wait_even_when_filter_is_on(self):
        self.guard.config["apply_to_private"] = True
        event = await self.incoming(FragmentEvent(group=""))
        self.assertIsNone(event.get_extra("_livinghello_fragment_ticket"))
        await self.judge(event)
        self.assertEqual(len(self.provider.prompts), 0)
        self.assertTrue(event.get_extra("_livinghello_bypass_reply"))

    async def test_private_wait_is_independent_from_shadow_participation(self):
        self.guard.config.update(gate_mode="shadow", fragment_wait_private=True)
        event = await self.incoming(FragmentEvent(group=""))
        await self.finish(event)
        req = await self.judge(event)
        self.assertTrue(req.extra_user_content_parts)
        self.assertFalse(self.provider.prompts)

    async def test_zero_wait_keeps_explicit_call_direct_behavior(self):
        self.guard.config["fragment_wait_seconds"] = 0
        event = await self.incoming(FragmentEvent(explicit=True))
        self.assertIsNone(event.get_extra("_livinghello_fragment_ticket"))
        await self.judge(event)
        self.assertFalse(self.provider.prompts)
        self.assertFalse(event.stopped)

    async def test_empty_at_only_replies_after_quiet_period(self):
        event = await self.incoming(FragmentEvent("", components=[At(qq="bot")]))
        results = await self.finish(event)
        self.assertEqual(results, [("plain", "嗯？有事就说。")])
        self.assertTrue(event.stopped)
        self.assertFalse(self.provider.prompts)

    async def test_empty_at_persona_stays_with_selected_persona_after_wait(self):
        self.guard.config["empty_mention_mode"] = "persona"
        event = await self.incoming(FragmentEvent("", components=[At(qq="bot")]))
        result = await self.finish(event)
        self.assertEqual(result[0][0], "llm")
        self.assertIn("当前会话", result[0][1])
        await self.judge(event)
        self.assertFalse(self.provider.prompts)

    async def test_earlier_image_and_reply_metadata_are_passed_to_model(self):
        image = Image.fromURL("https://example.invalid/fragment.png")
        quoted = Reply(id="old", sender_id="bob", message_str="被引用的问题")
        a = await self.incoming(FragmentEvent("助手，看看", components=[Plain("助手，看看"), image, quoted]))
        b = await self.incoming(FragmentEvent("这张图片", mid="2"), 2)
        await self.finish(a)
        await self.finish(b)
        req = await self.judge(b)
        # 宿主 4.29 的 fromURL 把地址放在 file 上，url 为空。
        self.assertIn(image.file, req.image_urls)
        self.assertIn("被引用的问题", req.extra_user_content_parts[0].text)
        self.assertEqual(self.guard._gate_images(b, "1001")[0]["message_id"], "1")
        self.assertIs(a.components[1], image)

    async def test_long_earlier_text_is_not_lost_to_current_text_limit(self):
        text = "背景" * 600 + "末尾关键要求"
        a = await self.incoming(FragmentEvent(text))
        b = await self.incoming(FragmentEvent("请统一回答", mid="2"), 2)
        await self.finish(a)
        await self.finish(b)
        req = await self.judge(b)
        self.assertIn("末尾关键要求", self.provider.prompts[0])
        self.assertIn("末尾关键要求", req.extra_user_content_parts[0].text)

    async def test_new_context_after_judgment_keeps_explicit_generated_reply(self):
        event = await self.incoming(FragmentEvent("助手，看看这个问题"))
        await self.finish(event)
        await self.judge(event)
        self.guard._record_incoming(FragmentEvent("后续新内容", mid="2"), "1001")
        response = SimpleNamespace(completion_text="过时的回答")
        await self.guard.suppress_no_reply_and_track(event, response)
        self.assertEqual(response.completion_text, "过时的回答")
        self.assertIsNone(event.get_extra("_livinghello_delivery_blocked"))

    async def test_earlier_source_recall_blocks_complete_batch_before_generation(self):
        self.guard.config.update(reply_recall_group=True, reply_recall_private=True)
        a = await self.incoming(FragmentEvent("助手，原问题"))
        b = await self.incoming(FragmentEvent("补充", mid="2"), 2)
        await self.guard.prepare_reply_delivery(recall(a, mid="1"))
        await self.finish(a)
        await self.finish(b)
        self.assertTrue(b.stopped)
        self.assertFalse(self.provider.prompts)
        self.assertFalse(b.sent)

    async def test_earlier_recall_after_window_does_not_block_response(self):
        self.guard.config.update(reply_recall_group=True, reply_recall_private=True)
        a = await self.incoming(FragmentEvent("助手，原问题"))
        b = await self.incoming(FragmentEvent("补充", mid="2"), 2)
        await self.finish(a)
        await self.finish(b)
        await self.judge(b)
        await self.guard.prepare_reply_delivery(recall(a, mid="1"))
        response = SimpleNamespace(completion_text="不能发送的回答")
        await self.guard.suppress_no_reply_and_track(b, response)
        self.assertEqual(response.completion_text, "不能发送的回答")
        await b.send(b.result)
        self.assertTrue(b.sent)

    async def test_notice_and_bot_own_message_do_not_reset_wait(self):
        event = await self.incoming(FragmentEvent("助手，问题"))
        self.clock.now = 2
        notice = recall(event)
        notice.message_str = "不是用户消息"
        await self.guard.observe_message_fragments(notice)
        own = FragmentEvent(sender="bot", mid="2")
        await self.guard.observe_message_fragments(own)
        self.assertIsNone(notice.get_extra("_livinghello_fragment_ticket"))
        self.assertIsNone(own.get_extra("_livinghello_fragment_ticket"))
        self.assertEqual(event.extra["_livinghello_fragment_ticket"].batch.deadline, 3)

    async def test_recall_registration_does_not_delay_fragment_arrival_clock(self):
        self.guard.config.update(reply_recall_group=True)
        a = FragmentEvent("助手，我想问")
        await self.guard.observe_message_fragments(a)
        await self.guard.prepare_reply_delivery(a)
        self.clock.now = 2
        b = FragmentEvent("补充问题", mid="2")
        await self.guard.observe_message_fragments(b)
        self.assertEqual(b.extra["_livinghello_fragment_ticket"].batch.deadline, 5)
        self.assertIs(a.extra["_livinghello_fragment_ticket"].batch, b.extra["_livinghello_fragment_ticket"].batch)

    async def test_arrival_keeps_generated_reply_before_new_message_processing(self):
        self.guard.config.update(reply_recall_group=True)
        event = await self.incoming(FragmentEvent("助手，旧问题"))
        await self.finish(event)
        await self.judge(event)
        new = FragmentEvent("更新的问题", mid="2")
        await self.guard.observe_message_fragments(new)
        await self.guard.prepare_reply_delivery(new)
        response = SimpleNamespace(completion_text="旧回答")
        await self.guard.suppress_no_reply_and_track(event, response)
        self.assertEqual(response.completion_text, "旧回答")
        self.assertIsNone(event.get_extra("_livinghello_delivery_blocked"))

    async def test_reload_stops_pending_pipeline_without_reply(self):
        event = await self.incoming(FragmentEvent("助手，问题"))
        waiting = asyncio.create_task(self.guard.coalesce_message_fragments(event).__anext__())
        await asyncio.sleep(0)
        await self.guard.terminate()
        self.assertTrue(waiting.cancelled())
        self.assertFalse(self.provider.prompts)
        self.assertFalse(event.sent)


class SettingsTest(unittest.TestCase):
    def test_default_three_seconds_and_independent_private_console_switch(self):
        schema = _load_schema_subset()
        self.assertEqual(schema["fragment_wait_seconds"]["default"], 3)
        self.assertIs(schema["fragment_wait_private"]["default"], False)
        self.assertIn("fragment_wait_private", EDITABLE)
        self.assertIs(_coerce("fragment_wait_private", "true"), True)
        self.assertIs(_coerce("fragment_wait_private", "false"), False)
        self.assertEqual(_coerce("fragment_wait_seconds", 3), 3)
        for value in (6, -1, float("nan")):
            with self.assertRaises(ValueError):
                _coerce("fragment_wait_seconds", value)

    def test_total_cap_default_range_and_engine_clamp(self):
        schema = _load_schema_subset()
        field = schema["fragment_max_wait_seconds"]
        self.assertEqual(field["default"], 0)
        self.assertEqual(field["slider"]["min"], 0)
        self.assertEqual(field["slider"]["max"], 30)
        self.assertIn("fragment_max_wait_seconds", EDITABLE)
        self.assertEqual(_coerce("fragment_max_wait_seconds", 10), 10)
        for value in (31, -1, float("nan")):
            with self.assertRaises(ValueError):
                _coerce("fragment_max_wait_seconds", value)
        self.assertEqual(schema["fragment_max_messages"]["default"], 10)
        # 运行时与调试入口统一走 engine 夹取；默认已废弃为 0。
        self.assertEqual(plugin(gate_config()).engine.fragment_max_wait(), 0)
        self.assertEqual(plugin(gate_config(fragment_max_wait_seconds=99)).engine.fragment_max_wait(), 30)
        self.assertEqual(plugin(gate_config(fragment_max_wait_seconds=-3)).engine.fragment_max_wait(), 0)

    def test_old_total_cap_help_is_removed_from_ui_and_docs(self):
        root = Path(__file__).resolve().parents[1]
        page = (root / "pages/guard/index.html").read_text(encoding="utf-8")
        docs = (root / "docs/configuration.md").read_text(encoding="utf-8")
        for text in (page, docs):
            self.assertNotIn("fragment_max_wait_seconds", text)
            self.assertNotIn("批次总等待上限", text)
            self.assertIn("fragment_max_messages", text)
