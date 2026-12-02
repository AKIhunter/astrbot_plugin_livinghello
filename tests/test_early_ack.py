"""用离线群聊事件和发送替身验证垫场随机句库。"""

import json
import random
import time
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

from astrbot.api.message_components import At

from console.guard_webui import _coerce
from test_gate import FakeProvider, GateEvent, gate_config, plugin


def schema_texts():
    schema = Path(__file__).resolve().parents[1] / "_conf_schema.json"
    return json.loads(schema.read_text(encoding="utf-8"))["reply_early_ack_texts"]["default"]


def seeded(seed=20261130):
    """注入固定随机种子，避免测试互相影响或依赖全局 random。"""
    return patch("main.random", random.Random(seed))


def fragment(text):
    return {
        "text": text, "images": [], "mention_targets": [],
        "sender_name": "tester", "sender_id": "tester", "message_id": "m1",
    }


class EarlyAckTest(unittest.IsolatedAsyncioTestCase):
    async def test_name_call_with_fragments_arms_early_ack(self):
        provider = FakeProvider("不应触发参与判定")
        guard = plugin(gate_config(
            bot_names=["恰比姐"],
            reply_early_ack_texts=["我看看"],
            reply_early_ack_seconds=0.001,
            reply_early_ack_cooldown_seconds=0,
        ), provider)
        guard.context.send_message = send = AsyncMock()
        event = GateEvent(text="恰比姐在吗")
        event.is_at_or_wake_command = True
        event.set_extra("_livinghello_fragments", [fragment("恰比姐在吗")])
        req = SimpleNamespace(extra_user_content_parts=[], contexts=[])

        await guard.guard_llm_request(event, req)

        self.assertTrue(guard._starts_with_bot_name("恰比姐在吗"))
        self.assertFalse(event.stopped)
        self.assertEqual(provider.calls, 0)
        self.assertEqual(guard.engine.log.recent(1)[0]["reason"], "wake")
        task = event.get_extra("_livinghello_early_ack")
        self.assertIsNotNone(task)
        await task
        send.assert_awaited_once()
        self.assertIn(send.await_args.args[1].chain[0].text, schema_texts())

    async def test_name_call_with_fragments_respects_group_cooldown(self):
        guard = plugin(gate_config(
            bot_names=["恰比姐"],
            reply_early_ack_seconds=0.001,
            reply_early_ack_cooldown_seconds=3600,
        ))
        guard.context.send_message = AsyncMock()
        guard.early_ack_at["1001"] = time.monotonic() - 3599
        event = GateEvent(text="恰比姐在吗")
        event.is_at_or_wake_command = True
        event.set_extra("_livinghello_fragments", [fragment("恰比姐在吗")])
        req = SimpleNamespace(extra_user_content_parts=[], contexts=[])

        await guard.guard_llm_request(event, req)

        self.assertFalse(event.stopped)
        self.assertIsNone(event.get_extra("_livinghello_early_ack"))
        self.assertEqual(guard.engine.log.recent(1)[0]["reason"], "wake")

    async def test_at_and_wake_share_group_random_library(self):
        provider = FakeProvider("不应触发参与判定")
        guard = plugin(gate_config(
            reply_early_ack_texts=["我看看"],
            reply_early_ack_seconds=0.001,
            reply_early_ack_cooldown_seconds=0,
        ), provider)
        guard.context.send_message = send = AsyncMock()

        async def trigger(group, at):
            event = GateEvent(mentions=[At(qq="bot")] if at else [], group=group)
            event.is_at_or_wake_command = not at  # 宿主已经匹配到唤醒词。
            req = SimpleNamespace(extra_user_content_parts=[], contexts=[])
            await guard.guard_llm_request(event, req)
            self.assertFalse(event.stopped)
            self.assertEqual(guard.engine.log.recent(1)[0]["reason"], "at_call" if at else "wake")
            task = event.get_extra("_livinghello_early_ack")
            self.assertIsNotNone(task)
            await task
            route, chain = send.await_args.args
            self.assertEqual(route, event.unified_msg_origin)
            return chain.chain[0].text

        library = schema_texts()
        sent = []
        with seeded():
            for index in range(80):
                sent.append(await trigger("1001", at=index % 2 == 0))
        self.assertTrue(set(sent) <= set(library))
        # 同群连续两次不会重复；80 次内 20 句都应被抽到。
        self.assertTrue(all(a != b for a, b in zip(sent, sent[1:])))
        self.assertEqual(set(sent), set(library))
        self.assertEqual(send.await_count, len(sent))
        self.assertEqual(provider.calls, 0)

    async def test_judged_reply_does_not_arm_early_ack(self):
        guard = plugin(gate_config(
            reply_early_ack_seconds=0.001,
            reply_early_ack_cooldown_seconds=0,
        ))
        event = GateEvent()
        event.set_extra("_livinghello_fragment_judged", True)
        event.set_extra("_livinghello_decision", {"action": "reply"})
        guard._arm_early_ack(event)
        self.assertIsNone(event.get_extra("_livinghello_early_ack"))

    async def test_bypass_respects_one_hour_cooldown(self):
        guard = plugin(gate_config(
            reply_early_ack_seconds=0.001,
            reply_early_ack_cooldown_seconds=3600,
        ))
        guard.context.send_message = AsyncMock()
        event = GateEvent()
        event.set_extra("_livinghello_bypass_reply", True)
        guard.early_ack_at["1001"] = time.monotonic() - 3599
        guard._arm_early_ack(event)
        self.assertIsNone(event.get_extra("_livinghello_early_ack"))

        event = GateEvent()
        event.set_extra("_livinghello_bypass_reply", True)
        guard.early_ack_at["1001"] = time.monotonic() - 3601
        guard._arm_early_ack(event)
        task = event.get_extra("_livinghello_early_ack")
        self.assertIsNotNone(task)
        task.cancel()

    def test_cooldown_default_is_one_hour(self):
        guard = plugin(gate_config())
        self.assertEqual(guard._early_ack_cooldown_seconds(), 3600.0)
        schema = json.loads(
            (Path(__file__).resolve().parents[1] / "_conf_schema.json").read_text(
                encoding="utf-8"))
        self.assertEqual(schema["reply_early_ack_cooldown_seconds"]["default"], 3600)

    def test_new_instance_first_pick_is_not_fixed(self):
        library = schema_texts()
        firsts = set()
        for seed in range(24):
            guard = plugin(gate_config(reply_early_ack_texts=["我看看"]))
            with seeded(seed):
                firsts.add(guard._early_ack_text("1001"))
        self.assertTrue(firsts <= set(library))
        self.assertGreater(len(firsts), 1)
        self.assertNotEqual(firsts, {library[0]})

    def test_old_defaults_expand_but_custom_texts_still_win(self):
        expected = schema_texts()
        cases = (
            (None, expected),
            (" 我看看 ", expected),
            (["稍等，我想一下。", "我看一下，马上说。", "等一下，我确认下。"], expected),
            (expected[:12], expected),
            (["稍等我看下"], ["稍等我看下"]),
            ("先别急 | 我先确认一下", ["先别急", "我先确认一下"]),
        )
        for saved, sequence in cases:
            with self.subTest(saved=saved):
                guard = plugin(gate_config(reply_early_ack_texts=saved))
                with seeded():
                    picked = [guard._early_ack_text("1001") for _ in range(60)]
                self.assertTrue(set(picked) <= set(sequence))
                if len(sequence) == 1:
                    # 只有一句自定义文案时无法避免重复。
                    self.assertEqual(picked, [sequence[0]] * 60)
                else:
                    self.assertTrue(all(a != b for a, b in zip(picked, picked[1:])))
                    self.assertGreater(len(set(picked)), 1)

    def test_save_validation_accepts_full_default_and_reset(self):
        key = "reply_early_ack_texts"
        self.assertEqual(_coerce(key, schema_texts()), schema_texts())
        self.assertEqual(_coerce(key, []), [])
        self.assertEqual(_coerce(key, "先别急 | 我先确认一下\n稍等哈"), [
            "先别急", "我先确认一下", "稍等哈",
        ])
