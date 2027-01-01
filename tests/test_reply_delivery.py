"""主回复实际发送边界与撤回保护，不接触真实平台或模型。"""
import asyncio
import time
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

from astrbot.api.message_components import At, Image, Plain, Reply
from astrbot.core.platform.message_type import MessageType
from reply.guard_reply_delivery import OWNER_KEY, ReplyDelivery
from reply.guard_native_reply import REMOVED_FIELDS, managed_regex
from main import BOT_LINE_PREFIX
from console.guard_webui import EDITABLE, _coerce, _load_schema_subset
from test_gate import GateEvent, gate_config, plugin

TEXT = "第一句话完整解释这个问题。第二句话说明具体操作步骤。第三句话提供另外一个建议。第四句话保留最后的重要提醒。"


class Chain:
    def __init__(self, chain=None, llm=True):
        self.chain, self.llm = list(chain or []), llm
        self.use_markdown_, self.use_t2i_, self.type = True, False, "test"
    def is_llm_result(self):
        return self.llm
    def derive(self, chain):
        result = Chain(chain, self.llm)
        result.use_markdown_, result.use_t2i_, result.type = self.use_markdown_, self.use_t2i_, self.type
        return result


class Event(GateEvent):
    def __init__(self, group="1001", mid="m1", notice=None):
        super().__init__("现在回我", group=group)
        self.message_obj = SimpleNamespace(message_id=mid, message=[],
            raw_message=notice or {"post_type": "message"})
        self.result, self.sent, self.after_send = Chain([Plain(TEXT)]), [], None
        self.ready, self.stream_called, self.is_at_or_wake_command = asyncio.Event(), False, True
    def get_message_type(self):
        return MessageType.GROUP_MESSAGE if self._group else MessageType.FRIEND_MESSAGE
    def get_platform_name(self):
        return "local-test"

    def get_result(self):
        return self.result
    def get_sender_id(self):
        return "123"
    def set_extra(self, key, value):
        super().set_extra(key, value)
        if key == "_livinghello_recall_record":
            self.ready.set()
    async def send(self, message, *args, **kwargs):
        self.sent.append(message)
        if self.after_send:
            await self.after_send()
    async def send_streaming(self, stream, *_):
        self.stream_called = True
        async for chunk in stream:
            await self.send(chunk)


def recall(event, mid="m1", group=None):
    return Event(group=event._group if group is None else group, mid="random-notice-uuid",
                 notice={"post_type": "notice", "notice_type": "group_recall" if event._group
                         else "friend_recall", "message_id": mid})


class DeliveryTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.guard = plugin(gate_config(gate_mode="shadow", reply_quote_enabled=False,
                                       reply_mention_enabled=False))
        self.delivery, self.event = self.guard._delivery(), Event()
        self.window(self.event)

    def test_cross_plugin_delivery_keys_keep_legacy_dual_write(self):
        from event_compat import get_extra, set_extra

        event = Event()
        set_extra(event, "_livinghello_delivery_blocked", "blocked")
        self.assertEqual(event.get_extra("_livinghello_delivery_blocked"), "blocked")
        self.assertEqual(event.get_extra("_at_guard_delivery_blocked"), "blocked")
        # 旧版 LivingEmotion 只写旧键；读取必须回退，否则主动丢弃会被误报成发送失败。
        legacy_only = Event()
        legacy_only.set_extra("_at_guard_delivery_blocked", "configuration_changed")
        self.assertEqual(get_extra(legacy_only, "_livinghello_delivery_blocked"),
                         "configuration_changed")

    @staticmethod
    def window(event):
        event.set_extra("_livinghello_fragment_ticket", SimpleNamespace(
            batch=SimpleNamespace(deadline=time.monotonic() + 60, clock=time.monotonic)))
    async def arm(self, **config):
        self.guard.config.update(expression_takeover_enabled=True, **config)
        await self.guard.prepare_reply_delivery(self.event)
        await self.guard.recheck_before_send(self.event)

    async def test_expression_disabled_does_not_patch_or_wait(self):
        original = self.event.send
        await self.delivery.prepare(self.event)
        self.assertEqual(self.event.send, original)
        self.assertIsNone(self.event.get_extra(OWNER_KEY))

    async def test_default_on_all_platforms_and_private_outside_gate(self):
        self.guard.config.pop("expression_takeover_enabled")
        for scope, group in (("qq:group:1001", "1001"), ("discord:channel:88", "88"), ("telegram:private:4", "")):
            event = Event(group=group)
            event.unified_msg_origin = scope
            await self.delivery.prepare(event)
            self.assertEqual(event.get_extra(OWNER_KEY), "livinghello")

    async def test_native_packets_preserve_text_and_consume_residue_once(self):
        await self.arm(expression_punct_cleanup=False)
        self.event.result.chain = [Plain(TEXT[:24]), Plain(TEXT[24:])]
        original = list(self.event.result.chain)
        for c in original:
            await self.event.send(self.event.result.derive([c]))
        await self.event.send(self.event.result)
        self.assertEqual(len(self.event.sent), 2)
        self.assertEqual("".join(c.text for r in self.event.sent for c in r.chain if isinstance(c, Plain)), TEXT)

    async def test_private_uses_native_whole_reply(self):
        self.event = Event(group="")
        await self.arm()
        await self.event.send(self.event.result)
        self.assertEqual(len(self.event.sent), 1)

    async def test_native_media_and_metadata_preserved(self):
        self.event.result.chain = [Reply(id="x"), At(qq="2"), Plain(TEXT), Image.fromURL("https://example.invalid/a")]
        await self.arm(expression_punct_cleanup=False)
        await self.event.send(self.event.result)
        self.assertEqual(len(self.event.sent), 1)
        self.assertEqual(self.event.sent[0].chain, self.event.result.chain)
        self.assertEqual(self.event.sent[0].type, "test")

    async def test_semantic_quote_does_not_force_private_segmentation(self):
        self.event.result.chain.insert(0, Reply(id="source"))
        await self.arm()
        await self.event.send(self.event.result)
        self.assertEqual(len(self.event.sent), 1)
        self.assertIsInstance(self.event.sent[0].chain[0], Reply)

    async def test_unrelated_direct_send_is_not_split_or_delayed(self):
        await self.arm(reply_typing_chars_per_second=2.5)
        direct = Chain([Plain("提示")], llm=False)
        with patch.object(self.delivery, "typing_pause", new_callable=AsyncMock) as wait:
            await self.event.send(direct)
        wait.assert_not_called()
        self.assertIs(self.event.sent[0], direct)

    async def test_typing_output_chars_25_gives_10_seconds(self):
        self.guard.config.update(expression_takeover_enabled=True, reply_typing_chars_per_second=2.5)
        self.assertEqual(self.delivery.typing_seconds([Plain("字" * 25)]), 10)
        self.assertEqual(self.delivery.typing_seconds([Plain("字" * 100)]), 40)
        self.assertEqual(self.delivery.typing_seconds([Plain("字 " * 25)]), 10)
        self.guard.config["reply_typing_chars_per_second"] = 5
        self.assertEqual(self.delivery.typing_seconds([Plain("字" * 25)]), 5)

    async def test_typing_off_and_owner_off_disable_delay(self):
        for config in ({"reply_typing_chars_per_second": 0}, {"reply_typing_chars_per_second": 2.5, "expression_takeover_enabled": False}):
            self.guard.config.update(config)
            self.assertEqual(self.delivery.typing_seconds([Plain("字" * 25)]), 0)

    async def test_typing_first_bubble_immediate_later_bubble_delayed(self):
        self.event.result.chain = [Plain("字" * 25)]
        await self.arm(reply_typing_chars_per_second=2.5)
        with patch.object(self.delivery, "typing_pause", new_callable=AsyncMock, return_value=True) as wait:
            await self.event.send(self.event.result)
            await self.event.send(self.event.result)
            await self.event.send(self.event.result.derive([Plain("字" * 25)]))
        # 首泡立即发；重复包不重复延迟；后续新气泡仍按字数等待。
        self.assertEqual([item.args for item in wait.await_args_list],
                         [(self.event, 0.0), (self.event, 10)])

    async def test_recall_scope_four_combinations(self):
        for group_on, private_on in ((False, False), (True, False), (False, True), (True, True)):
            self.guard.config.update(reply_recall_group=group_on, reply_recall_private=private_on)
            for group, expected in (("1001", group_on), ("", private_on)):
                event = Event(group=group, mid=f"{group_on}{private_on}{group}")
                self.window(event)
                await self.delivery.prepare(event)
                self.delivery.notice(recall(event, mid=event.message_obj.message_id))
                self.assertEqual(self.delivery.recalled(event), expected)

    async def test_no_initial_recall_window_even_if_old_key_exists(self):
        self.guard.config.update(reply_recall_group=True, reply_recall_window_seconds=30)
        with patch.object(self.delivery, "pause", new_callable=AsyncMock, return_value=True) as wait:
            await self.delivery.prepare(self.event)
        wait.assert_awaited_once_with(self.event, 0)

    async def test_early_recall_and_other_scope_isolation(self):
        self.guard.config["reply_recall_group"] = True
        self.delivery.notice(recall(self.event))
        await self.delivery.prepare(self.event)
        self.assertFalse(self.event.stopped)  # 未监听到原消息前的通知不能取消新事件。
        self.delivery.notice(recall(self.event))
        self.assertTrue(self.delivery.recalled(self.event))
        other = Event(group="2002")
        await self.delivery.prepare(other)
        self.assertFalse(self.delivery.recalled(other))
        self.assertFalse(self.delivery.recalled(Event(mid="random-notice-uuid")))

    async def test_recall_during_generation_clears_even_with_gate_off(self):
        self.guard.config["reply_recall_group"] = True
        await self.delivery.prepare(self.event)
        self.delivery.notice(recall(self.event))
        response = SimpleNamespace(completion_text="不要发", result_chain=Chain([Plain("不要发")]))
        await self.guard.suppress_no_reply_and_track(self.event, response)
        self.assertEqual(response.completion_text, "")
        self.assertEqual(response.result_chain.chain, [])

    async def test_recall_after_first_bubble_cancels_rest_without_fallback(self):
        await self.arm(reply_recall_group=True)
        self.event.after_send = AsyncMock(side_effect=lambda: self.delivery.notice(recall(self.event)))
        await self.event.send(self.event.result)
        await self.event.send(self.event.result)
        self.assertEqual(len(self.event.sent), 1)

    async def test_recall_during_typing_ends_wait_immediately(self):
        await self.arm(reply_recall_group=True, reply_typing_chars_per_second=2.5)
        await self.event.send(self.event.result.derive([Plain("开场")]))
        task = asyncio.create_task(
            self.event.send(self.event.result.derive([Plain("字" * 25)])))
        await asyncio.sleep(0)
        self.delivery.notice(recall(self.event))
        await asyncio.wait_for(task, .5)
        self.assertEqual(len(self.event.sent), 1)

    async def test_earlier_fragment_recall_wakes_current_typing_wait(self):
        await self.arm(reply_recall_group=True, reply_typing_chars_per_second=2.5)
        earlier = Event(mid="old")
        self.window(earlier)
        await self.delivery.prepare(earlier)
        self.event.set_extra("_livinghello_fragment_sources", (earlier,))
        await self.event.send(self.event.result.derive([Plain("开场")]))
        task = asyncio.create_task(
            self.event.send(self.event.result.derive([Plain("字" * 25)])))
        await asyncio.sleep(0)
        self.delivery.notice(recall(earlier, mid="old"))
        await asyncio.wait_for(task, .5)
        self.assertEqual(len(self.event.sent), 1)

    async def test_failed_partial_send_cannot_retry_full_message(self):
        await self.arm()
        self.event.after_send = AsyncMock(side_effect=OSError("platform"))
        with self.assertRaises(OSError):
            await self.event.send(self.event.result)
        await self.event.send(self.event.result)
        self.assertEqual(len(self.event.sent), 1)

    async def test_unload_cancels_typing_without_sending(self):
        await self.arm(reply_typing_chars_per_second=2.5)
        await self.event.send(self.event.result.derive([Plain("开场")]))
        task = asyncio.create_task(
            self.event.send(self.event.result.derive([Plain("字" * 25)])))
        await asyncio.sleep(0)
        await self.delivery.close()
        self.assertTrue(task.cancelled())
        self.assertEqual(len(self.event.sent), 1)

    async def test_context_change_still_cancels_between_bubbles(self):
        await self.arm()
        self.event.set_extra("_livinghello_send_check", lambda: "context_changed" if self.event.sent else "")
        await self.event.send(self.event.result)
        self.assertEqual(len(self.event.sent), 1)

    async def test_typing_excluded_from_ttl_and_context_advance_is_only_marked(self):
        self.event.set_extra("_livinghello_recorded_at", time.monotonic() - 80)
        self.event.set_extra("_livinghello_typing_seconds", 65)
        self.guard.config["gate_reply_max_age_seconds"] = 30
        self.assertEqual(self.guard._stale_reason(self.event, "1001"), "")
        self.event.set_extra("_livinghello_judged_revision", -1)
        # 新设计：上下文推进不再算过期原因，只单独打标记。
        self.assertEqual(self.guard._stale_reason(self.event, "1001"), "")
        self.assertTrue(self.guard._context_advanced(self.event, "1001"))

    async def test_generated_group_reply_survives_new_message_but_expiry_does_not(self):
        self.event.set_extra("_livinghello_judged_revision", -1)
        self.event.set_extra("_livinghello_response_ready", True)
        self.assertEqual(self.guard._stale_reason(self.event, "1001"), "")
        self.event.set_extra("_livinghello_recorded_at", time.monotonic() - 80)
        self.guard.config["gate_reply_max_age_seconds"] = 30
        self.assertEqual(self.guard._stale_reason(self.event, "1001"), "message_expired")

    async def test_valid_response_does_not_mark_actual_delivery(self):
        self.guard.config["gate_mode"] = "enforce"
        self.event.set_extra("_livinghello_proactive", True)
        self.event.set_extra("_livinghello_judged_revision", -1)
        response = SimpleNamespace(completion_text="这是一条已经生成的完整回答")
        await self.guard.suppress_no_reply_and_track(self.event, response)
        self.assertEqual(response.completion_text, "这是一条已经生成的完整回答")
        self.assertFalse(self.event.get_extra("_livinghello_response_ready"))
        self.assertEqual(self.guard.participation_stats["total"], 0)

    async def test_generated_private_reply_marks_context_advance_without_cancelling(self):
        self.event._group = ""
        self.event.set_extra("_livinghello_judged_revision", -1)
        self.event.set_extra("_livinghello_response_ready", True)
        # 私聊也走同一套新规则：新消息只标记，不再按“上下文已变”撤销。
        self.assertEqual(self.guard._stale_reason(self.event, ""), "")
        self.assertTrue(self.guard._context_advanced(self.event, ""))

    async def test_recall_only_protects_direct_send_without_owner(self):
        self.guard.config["reply_recall_group"] = True
        await self.delivery.prepare(self.event)
        self.assertIsNone(self.event.get_extra(OWNER_KEY))
        self.delivery.notice(recall(self.event))
        await self.event.send(Chain([Plain("提示")], llm=False))
        self.assertFalse(self.event.sent)

    async def test_stream_buffered_then_expressed_once(self):
        await self.arm(expression_punct_cleanup=False)
        self.event.set_extra("_livinghello_expression_done", False)
        async def stream():
            yield Chain([Plain(TEXT[:24])])
            self.assertFalse(self.event.sent)
            yield Chain([Plain(TEXT[24:])])
        await self.event.send_streaming(stream(), True)
        self.assertEqual(len(self.event.sent), 1)
        self.assertEqual("".join(c.text for r in self.event.sent for c in r.chain if isinstance(c, Plain)), TEXT)

    def enable_stream_segments(self):
        self.guard.context.get_config = lambda _: {"platform_settings": {"segmented_reply": {
            "split_mode": "regex", "enable": True, "regex": managed_regex(),
        }}}
    async def test_stream_history_updates_one_row_as_packets_succeed(self):
        self.enable_stream_segments()
        first, second = "先发出第一条。", "第二条也已送达。"
        self.guard.config.update(expression_takeover_enabled=True, expression_punct_cleanup=False,
                                 proactive_cooldown_seconds=60, duplicate_window_seconds=60)
        await self.guard.prepare_reply_delivery(self.event)
        self.event.set_extra("_livinghello_proactive", True)
        fingerprint = self.guard._fingerprint(self.event.message_str)
        self.event.set_extra("_livinghello_fingerprint", fingerprint)
        key = ("1001", fingerprint)
        started = time.monotonic()
        self.guard.proactive_inflight_until["1001"] = started + 60
        next_event = Event(mid="next")
        next_event.is_at_or_wake_command = False
        seen = []

        async def inspect_history():
            seen.append((self.guard._fresh_bot_line("1001"),
                         self.guard.last_proactive_reply.get("1001"),
                         self.guard.replied_fingerprints.get(key)))

        self.event.after_send = inspect_history

        async def stream():
            yield Chain([Plain(first + "\n" + second)])

        clock = SimpleNamespace(monotonic=lambda: started + len(self.event.sent))
        with patch("main.time", clock):
            await self.event.send_streaming(stream(), True)
            first_sent_at = started + 1
            self.assertEqual(seen, [("", None, None), (first, first_sent_at, first_sent_at)])
            self.assertEqual([packet.chain[0].text for packet in self.event.sent], [first, second])
            self.assertEqual(self.guard._fresh_bot_line("1001"), first + second)
            self.assertEqual(self.guard._fresh_bot_line("1002"), "")
            self.assertEqual(self.guard._recent_context("1002", 8), [])
            self.assertTrue(self.guard._proactive_group_request_reason(next_event).startswith("cooldown_"))
            self.assertNotIn("1001", self.guard.proactive_inflight_until)
            await self.guard.track_sent_message(self.event)
            await self.guard.track_sent_message(self.event)
            self.assertEqual(self.guard.last_proactive_reply["1001"], first_sent_at)
            self.assertEqual(self.guard.replied_fingerprints[key], first_sent_at)
        self.assertEqual([line for _, line in self.guard.recent_messages["1001"]],
                         [BOT_LINE_PREFIX + first + second])

    async def test_policy_wrapped_stream_records_reply_with_expression_disabled(self):
        await self.guard.check_incoming_message_policy(self.event)
        await self.guard.prepare_reply_delivery(self.event)
        self.assertIsNone(self.event.get_extra(OWNER_KEY))
        await self.event.send(Chain([Plain("工具提示。")], llm=False))
        self.assertEqual(self.guard._fresh_bot_line("1001"), "")

        async def stream():
            yield Chain([Plain("最终群聊回复。")])

        await self.event.send_streaming(stream(), True)
        self.assertFalse(self.event.stream_called)
        self.assertEqual([packet.chain[0].text for packet in self.event.sent],
                         ["工具提示。", "最终群聊回复。"])
        self.assertEqual(self.guard._fresh_bot_line("1001"), "最终群聊回复。")
        self.assertEqual([line for _, line in self.guard.recent_messages["1001"]],
                         [BOT_LINE_PREFIX + "最终群聊回复。"])

    async def test_policy_wrapped_stream_ignores_failed_and_blank_packets(self):
        self.guard.config.update(expression_takeover_enabled=False,
                                 proactive_cooldown_seconds=60, duplicate_window_seconds=60)
        cases = (
            ("1001", "发送失败。", False, None),
            ("1002", " \t", None, None),
            ("1003", "正文发送失败。", False, "工具提示。"),
        )
        for group, text, receipt, tool_prompt in cases:
            with self.subTest(text=text, receipt=receipt, tool_prompt=tool_prompt):
                event = Event(group=group)
                send = event.send = AsyncMock(side_effect=[None, receipt] if tool_prompt else [receipt])
                await self.guard.check_incoming_message_policy(event)
                await self.guard.prepare_reply_delivery(event)
                self.assertIsNone(event.get_extra(OWNER_KEY))
                event.set_extra("_livinghello_proactive", True)
                fingerprint = self.guard._fingerprint(event.message_str)
                event.set_extra("_livinghello_fingerprint", fingerprint)
                if tool_prompt:
                    await event.send(Chain([Plain(tool_prompt)], llm=False))

                async def stream():
                    yield Chain([Plain(text)])

                await event.send_streaming(stream(), True)
                self.assertEqual([call.args[0].chain[0].text for call in send.await_args_list],
                                 [tool_prompt, text] if tool_prompt else [text])
                self.assertEqual(self.guard._fresh_bot_line(group), "")
                await self.guard.track_sent_message(event)
                await self.guard.track_sent_message(event)
                self.assertNotIn(group, self.guard.last_proactive_reply)
                self.assertNotIn((group, fingerprint), self.guard.replied_fingerprints)
                self.assertEqual(self.guard._fresh_bot_line(group), "")
                self.assertFalse(self.guard.recent_messages.get(group))

    async def test_stream_history_keeps_only_acknowledged_prefix(self):
        self.enable_stream_segments()
        self.guard.config.update(expression_takeover_enabled=True, expression_punct_cleanup=False)
        first, second = "已送达第一条。", "这一条发送失败。"
        for receipt in (False, {"status": "failed"}, OSError("send failed")):
            with self.subTest(receipt=receipt):
                event = Event(group=f"group-{receipt!r}")
                send = AsyncMock(side_effect=[None, receipt])
                event.send = send
                await self.guard.prepare_reply_delivery(event)

                async def stream():
                    yield Chain([Plain(first + "\n" + second)])

                if isinstance(receipt, Exception):
                    with self.assertRaises(OSError):
                        await event.send_streaming(stream(), True)
                else:
                    await event.send_streaming(stream(), True)
                self.assertEqual(send.await_count, 2)
                self.assertEqual(self.guard._fresh_bot_line(event._group), first)
                self.assertEqual([line for _, line in self.guard.recent_messages[event._group]],
                                 [BOT_LINE_PREFIX + first])

    async def test_streaming_tool_step_text_is_removed(self):
        await self.arm(expression_punct_cleanup=False)
        self.event.set_extra("_livinghello_tool_step_texts", ["工具前正文。"])
        async def stream():
            yield Chain([Plain("工具前正文。")])
            yield Chain([Plain("最终正文。")])
        await self.event.send_streaming(stream(), True)
        self.assertEqual(len(self.event.sent), 1)
        self.assertEqual("".join(
            c.text for r in self.event.sent for c in r.chain if isinstance(c, Plain)),
            "最终正文。")

    async def test_recall_in_stream_discards_all_chunks(self):
        await self.arm(reply_recall_group=True)
        async def stream():
            yield Chain([Plain("前半句")])
            self.delivery.notice(recall(self.event))
            yield Chain([Plain("后半句")])
        await self.event.send_streaming(stream(), True)
        self.assertFalse(self.event.sent)
        self.assertEqual(self.guard._fresh_bot_line("1001"), "")
        self.assertEqual(self.guard._recent_context("1001", 8), [])

    async def test_capacity_retains_active_recall_reference(self):
        self.guard.config["reply_recall_group"] = True
        self.delivery.CAPACITY = 2
        await self.delivery.prepare(self.event)
        for mid in ("2", "3"):
            self.delivery._record(self.delivery.key(Event(mid=mid)))
        self.delivery.notice(recall(self.event))
        self.assertTrue(self.delivery.recalled(self.event))

    async def test_canceled_unsent_reply_does_not_create_phantom_cooldown(self):
        await self.arm(reply_recall_group=True)
        self.guard.config["gate_mode"] = "enforce"
        self.event.set_extra("_livinghello_proactive", True)
        self.delivery.notice(recall(self.event))
        await self.event.send(self.event.result)
        await self.guard.track_sent_message(self.event)
        self.assertFalse(self.guard.last_bot_line)

    async def test_expired_or_disabled_fragment_window_does_not_cancel(self):
        for batch in (None, SimpleNamespace(deadline=time.monotonic() - 1, clock=time.monotonic)):
            event = Event(mid=str(id(batch)))
            event.set_extra("_livinghello_fragment_ticket", SimpleNamespace(batch=batch))
            self.guard.config["reply_recall_group"] = True
            await self.delivery.prepare(event)
            self.delivery.notice(recall(event, mid=event.message_obj.message_id))
            self.assertFalse(self.delivery.recalled(event))

    async def test_recall_inside_window_remains_canceled_after_window_closes(self):
        self.guard.config["reply_recall_group"] = True
        await self.delivery.prepare(self.event)
        self.delivery.notice(recall(self.event))
        self.event.get_extra("_livinghello_fragment_ticket").batch.deadline = 0
        self.assertTrue(self.delivery.recalled(self.event))


class SettingsTest(unittest.TestCase):
    def test_old_features_removed_new_default_and_limits(self):
        schema = _load_schema_subset()
        self.assertTrue(schema["expression_takeover_enabled"]["default"])
        self.assertNotIn("reply_typing_enabled", schema)
        self.assertEqual(schema["reply_typing_chars_per_second"]["default"], 0)
        self.assertEqual(schema["private_watermark_window_seconds"]["default"], 15)
        for key in ("reply_delivery_enabled", "reply_hesitation_enabled", "reply_recall_window_seconds"):
            self.assertNotIn(key, EDITABLE)
            self.assertNotIn(key, schema)
        self.assertEqual(_coerce("reply_typing_chars_per_second", 0), 0)
        self.assertEqual(schema["gate_reply_max_age_seconds"]["slider"]["max"], 300)
        self.assertEqual(_coerce("gate_reply_max_age_seconds", 300), 300)
        for key, value in (("reply_typing_chars_per_second", -1), ("understand_forward_max_depth", 9)):
            with self.assertRaises(ValueError):
                _coerce(key, value)
        for key in REMOVED_FIELDS:
            self.assertNotIn(key, EDITABLE)
            self.assertNotIn(key, schema)


if __name__ == "__main__":
    unittest.main()
