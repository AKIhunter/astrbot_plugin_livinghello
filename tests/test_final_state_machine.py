import asyncio
import json
import time
import unittest
from types import SimpleNamespace

from astrbot.api.event import ResultContentType
from astrbot.api.message_components import At, Plain
from astrbot.core.platform.message_type import MessageType

from gate.guard_message_policy import MessagePolicy
from input.guard_fragments import FragmentWait
from main import Main
from test_gate import gate_config, plugin as gate_plugin
from test_reply_delivery import Event
from test_watermark import TurnEvent, plugin


class ShortHistoryViewTest(unittest.TestCase):
    def test_short_line_keeps_quote_and_escapes_body(self):
        raw = json.dumps({
            "sender_name": "甲<",
            "sender_id": "123",
            "text": '他说"<hi>"',
            "reply_to": [{"text": "原话"}],
            "mention_targets": ["999"],
            "unread_media": ["Image"],
        }, ensure_ascii=False)
        line = Main._short_history_line(raw, 5)
        self.assertTrue(line.startswith("[5秒前] 甲\\u003c(123): "))
        self.assertIn('"他说\\"\\\\u003chi\\\\u003e\\""', line)
        self.assertIn("引用: \"原话\"", line)
        self.assertIn("@999", line)
        self.assertIn("未解析媒体:Image", line)
        # 发送视图不再嵌套 JSON 对象/HTML 转义整行。
        self.assertNotIn("&quot;", line)
        self.assertNotIn("sender_name", line)


class ShortFragmentLineTest(unittest.TestCase):
    def test_merged_body_is_omitted_but_quote_mention_and_media_stay(self):
        row = {
            "sender_name": "甲<",
            "sender_id": "123",
            "text": "第一段",
            "reply_to": [{"text": "原话"}],
            "mention_targets": ["999"],
            "unread_media": ["Image"],
        }
        line = Main._short_fragment_line(row, 3, "第一段\n第二段")
        self.assertTrue(line.startswith("[3s] 甲\\u003c(123):"))
        self.assertNotIn("第一段", line)
        self.assertIn('引用: "原话"', line)
        self.assertIn("@999", line)
        self.assertIn("未解析媒体:Image", line)
        self.assertNotIn("&quot;", line)

    def test_unmerged_body_is_json_quoted_and_escaped(self):
        row = {"sender_name": "甲", "sender_id": "123", "text": '他说"<hi>"'}
        line = Main._short_fragment_line(row, 1, "别的内容")
        self.assertIn('"他说\\"\\\\u003chi\\\\u003e\\""', line)

    def test_three_merged_fragments_fit_a_small_budget(self):
        def snapshot(index, text, **extra):
            return {
                "platform": "qq",
                "message_policy_revision": 12,
                "explicit_call": False,
                "session_id": "qq:group:1001:GroupMessage:1001",
                "session_type": "group",
                "group_id": "1001",
                "private_qq": "",
                "sender_id": "123456789",
                "sender_name": "甲",
                "bot_id": "bot",
                "bot_names": ["助手"],
                "reply_to": [],
                "unread_media": [],
                "has_images": False,
                "age_seconds": index,
                "text": text,
                "mention_targets": [],
                "concrete": True,
                "message_id": str(index),
                **extra,
            }
        rows = [
            snapshot(1, "第一段"),
            snapshot(2, "第二段", reply_to=[{"sender_id": "1", "text": "原话"}]),
            snapshot(3, "第三段", unread_media=["Image"]),
        ]
        old = json.dumps(rows, ensure_ascii=False)
        lines = Main._short_fragment_lines(rows, (), "第一段\n第二段\n第三段")
        new = "\n".join(lines)
        self.assertGreater(len(old), 1200)
        self.assertLess(len(new), 130)
        self.assertLess(len(new) * 8, len(old))
        for text in ("第一段", "第二段", "第三段"):
            self.assertNotIn(text, new)
        self.assertIn('引用: "原话"', new)
        self.assertIn("未解析媒体:Image", new)


class ExplicitNameTest(unittest.TestCase):
    def test_group_multichar_name_matches_anywhere_and_single_char_needs_boundary(self):
        instance = plugin({"bot_names": ["恰比姐", "龙"]})
        event = TurnEvent(text="我觉得恰比姐说得对", private=False, origin="group:g1")
        self.assertTrue(instance._is_explicit_call(event))
        event = TurnEvent(text="龙珠很好看", private=False, origin="group:g1")
        self.assertFalse(instance._is_explicit_call(event))
        event = TurnEvent(text="龙 帮我看看", private=False, origin="group:g1")
        self.assertTrue(instance._is_explicit_call(event))
        event = TurnEvent(text="一条龙", private=False, origin="group:g1")
        self.assertFalse(instance._is_explicit_call(event))

    def test_private_never_name_explicit(self):
        instance = plugin({"bot_names": ["恰比姐"]})
        event = TurnEvent(text="恰比姐 帮我", private=True)
        self.assertFalse(instance._is_explicit_call(event))

    def test_explicit_mention_sets_call(self):
        instance = plugin({"bot_names": ["恰比姐"]})
        event = TurnEvent(text="在吗", private=False, origin="group:g1")
        event.messages = [At(qq="bot"), Plain("在吗")]
        self.assertTrue(instance._is_explicit_call(event))


class OwnerWatermarkTest(unittest.TestCase):
    def test_same_owner_new_message_cancels_before_injection(self):
        instance = plugin({"watermark_scope": "all", "private_watermark_window_seconds": 10})
        old = TurnEvent(text="旧问题", private=False, origin="group:g1", received_at=time.monotonic())
        instance._note_reply_turn(old)
        new = TurnEvent(text="追问", private=False, origin="group:g1",
                        received_at=time.monotonic() + 1)
        instance._note_reply_turn(new)
        self.assertTrue(old.get_extra("_livinghello_superseded"))

    def test_other_user_does_not_cancel_owner(self):
        instance = plugin({"watermark_scope": "all", "private_watermark_window_seconds": 10})
        old = TurnEvent(text="旧问题", private=False, origin="group:g1", received_at=time.monotonic())
        instance._note_reply_turn(old)
        other = TurnEvent(text="别人说话", private=False, origin="group:g1",
                          received_at=time.monotonic() + 1)
        other.get_sender_id = lambda: "u2"
        instance._on_new_message(other)
        self.assertFalse(old.get_extra("_livinghello_superseded"))

    def test_output_ready_gate_prevents_cancel(self):
        instance = plugin({"watermark_scope": "all", "private_watermark_window_seconds": 10})
        old = TurnEvent(text="旧问题", private=False, origin="group:g1", received_at=time.monotonic())
        instance._note_reply_turn(old)
        turn = instance.active_reply_turns[("g1", "u1")]
        turn.mark_injected(time.monotonic())
        turn.mark_output_ready(time.monotonic())
        new = TurnEvent(text="追问", private=False, origin="group:g1",
                        received_at=time.monotonic() + 1)
        instance._note_reply_turn(new)
        self.assertFalse(old.get_extra("_livinghello_superseded"))


class FragmentSceneBatchTest(unittest.TestCase):
    def test_ordinary_scene_batch_is_shared_across_senders(self):
        queue = FragmentWait()
        a = queue.observe(object(), ("scene", "ordinary"), {"text": "A"},
                          2, False, "1", max_messages=10, owner_sender="a")
        b = queue.observe(object(), ("scene", "ordinary"), {"text": "B"},
                          2, False, "2", max_messages=10, owner_sender="b")
        self.assertIs(a.batch, b.batch)
        self.assertEqual(len(b.batch.items), 2)
        self.assertEqual(b.batch.owner_sender, "a")

    def test_explicit_batch_is_per_sender(self):
        queue = FragmentWait()
        a = queue.observe(object(), ("scene", "explicit", "a"), {"text": "A"},
                          2, True, "1", max_messages=10, owner_sender="a")
        b = queue.observe(object(), ("scene", "explicit", "b"), {"text": "B"},
                          2, True, "2", max_messages=10, owner_sender="b")
        self.assertIsNot(a.batch, b.batch)

    def test_ten_messages_close_batch_without_dropping(self):
        queue = FragmentWait()
        tickets = [queue.observe(object(), ("scene", "ordinary"), {"text": str(i)},
                                 2, False, str(i), max_messages=10, owner_sender="a")
                   for i in range(10)]
        self.assertTrue(tickets[-1].batch.finished)
        self.assertEqual(tickets[-1].batch.close_reason, "max_messages")
        self.assertEqual(len(tickets[-1].batch.items), 10)
        self.assertFalse(tickets[-1].batch.blocked)


class SceneSendQueueTest(unittest.IsolatedAsyncioTestCase):
    async def test_streaming_finish_keeps_decoration_without_waiting_for_send_lock(self):
        instance = gate_plugin(gate_config())
        owner = Event(mid="sending")
        self.assertTrue(await instance._acquire_scene_send_lock(owner))

        finished = Event(mid="streaming")
        finished.set_extra("_livinghello_fragment_judged", True)
        finished.result.result_content_type = ResultContentType.STREAMING_FINISH
        await asyncio.wait_for(instance.recheck_before_send(finished), 0.5)

        self.assertTrue(finished.result.chain)
        self.assertTrue(finished.get_extra("_livinghello_sent_has_content"))
        self.assertIsNone(finished.get_extra("_livinghello_scene_send_lock"))
        self.assertTrue(instance._scene_send_locks[owner.get_group_id()].locked())
        await instance.release_scene_send_lock(owner)

    async def test_pipeline_exit_releases_lock_after_send_failure_or_cancellation(self):
        for cancel in (False, True):
            with self.subTest(cancel=cancel):
                instance = plugin({"watermark_scope": "all"})
                owner, waiter = Event(mid="owner"), Event(mid="waiter")
                sending, fail = asyncio.Event(), asyncio.Event()

                async def send():
                    self.assertTrue(await instance._acquire_scene_send_lock(owner))
                    sending.set()
                    await fail.wait()
                    raise OSError("发送失败")

                task = asyncio.create_task(send())
                await asyncio.wait_for(sending.wait(), 0.5)
                queued = asyncio.create_task(instance._acquire_scene_send_lock(waiter))
                await asyncio.sleep(0)
                self.assertFalse(queued.done())
                if cancel:
                    task.cancel()
                else:
                    fail.set()
                with self.assertRaises(asyncio.CancelledError if cancel else OSError):
                    await task
                self.assertTrue(await asyncio.wait_for(queued, 0.5))
                self.assertIsNone(owner.get_extra("_livinghello_scene_send_lock"))

    async def test_cancelled_waiter_leaves_owner_lock_held_and_stops_event(self):
        instance = plugin({"watermark_scope": "all"})
        owner, waiter = Event(mid="owner"), Event(mid="waiter")
        self.assertTrue(await instance._acquire_scene_send_lock(owner))
        queued = asyncio.create_task(instance._acquire_scene_send_lock(waiter))
        await asyncio.sleep(0)
        queued.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await queued
        self.assertTrue(waiter.stopped)
        self.assertFalse(waiter.result.chain)
        self.assertIsNone(waiter.get_extra("_livinghello_scene_send_lock"))
        self.assertTrue(instance._scene_send_locks[owner.get_group_id()].locked())
        await instance.release_scene_send_lock(owner)

    async def test_multi_user_same_scene_sends_are_serialized(self):
        instance = plugin({"watermark_scope": "all"})
        first = TurnEvent(text="一号", private=False, origin="group:g1")
        second = TurnEvent(text="二号", private=False, origin="group:g1")
        second.get_sender_id = lambda: "u2"
        self.assertTrue(await instance._acquire_scene_send_lock(first))
        task = asyncio.create_task(instance._acquire_scene_send_lock(second))
        await asyncio.sleep(0)
        self.assertFalse(task.done())
        instance._release_scene_send_lock(first)
        self.assertTrue(await asyncio.wait_for(task, 1))
        instance._release_scene_send_lock(second)

    async def test_cancelled_turn_does_not_enter_send_queue(self):
        instance = plugin({"watermark_scope": "all"})
        event = TurnEvent(text="取消", private=False, origin="group:g1")
        event.set_extra("_livinghello_superseded", True)
        self.assertFalse(await instance._acquire_scene_send_lock(event))
        self.assertTrue(event.stopped)
        self.assertIsNone(event.get_extra("_livinghello_scene_send_lock"))


class MessagePolicyTest(unittest.TestCase):
    def policy(self, **values):
        config = {key: [] for key in (
            "message_blacklist_qq", "message_blacklist_groups",
            "message_whitelist_qq", "message_whitelist_groups",
            "message_graylist_qq", "message_graylist_groups")}
        config.update(values)
        return MessagePolicy(config)

    def test_group_blacklist_is_listen_memory_only(self):
        result = self.policy(message_blacklist_groups=["1001"]).check(
            platform="aiocqhttp", session_kind="group", sender_id="123456", group_id="1001")
        self.assertTrue(result["read_allowed"])
        self.assertFalse(result["reply_allowed"])
        self.assertFalse(result["proactive_allowed"])
        self.assertTrue(result["memory_allowed"])

    def test_qq_blacklist_stays_unread(self):
        result = self.policy(message_blacklist_qq=["123456"]).check(
            platform="aiocqhttp", session_kind="group", sender_id="123456", group_id="1001")
        self.assertFalse(result["read_allowed"])
        self.assertFalse(result["reply_allowed"])


if __name__ == "__main__":
    unittest.main()
