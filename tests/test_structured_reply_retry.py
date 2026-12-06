"""非法 ID：重试一次；两次非法退回纯文本；不丢原回复、不重复发送。"""
import unittest
from types import SimpleNamespace

from astrbot.api.message_components import At, Plain, Reply
from astrbot.core.platform.message_type import MessageType
from main import Main
from reply.guard_structured_reply import structured_retry_prompt


class FakeEvent:
    unified_msg_origin = "test:FriendMessage:10001"

    def __init__(self, message_type=MessageType.FRIEND_MESSAGE, messages=None):
        self.message_type = message_type
        self.message_obj = SimpleNamespace(message_id="m1")
        self.messages = messages or []
        self.extra = {}

    def get_extra(self, key, default=None):
        return self.extra.get(key, default)

    def set_extra(self, key, value):
        self.extra[key] = value

    def get_message_type(self):
        return self.message_type

    def get_messages(self):
        return self.messages

    def get_sender_id(self):
        return "u1"

    def get_self_id(self):
        return "bot"


class FakeResult:
    def __init__(self, text):
        self.chain = [Plain(text)]


class StructuredReplyRetryTest(unittest.IsolatedAsyncioTestCase):
    def _main(self, retry_text):
        main = Main.__new__(Main)
        main.config = {"content_validation_repair_timeout_seconds": 1}

        async def fake_generate(*_args, **_kwargs):
            return retry_text

        main._validation_generate = fake_generate
        return main

    async def test_first_invalid_retry_success(self):
        main = self._main(
            '{"reply_text":"重试回复","reply_to_message_id":"m1","mention_user_ids":[]}'
        )
        result = FakeResult('{"reply_text":"原回复","reply_to_message_id":"bad"}')
        event = FakeEvent()
        await main._apply_structured_reply(event, result)
        self.assertIsInstance(result.chain[0], Reply)
        self.assertEqual(str(result.chain[0].id), "m1")
        self.assertIsInstance(result.chain[1], Plain)
        self.assertEqual(result.chain[1].text, "重试回复")
        self.assertEqual(event.get_extra("_livinghello_structured_retry_count"), 1)
        self.assertEqual(event.get_extra("_livinghello_structured_final_mode"), "structured")

    async def test_two_invalid_degrade_to_plain(self):
        main = self._main(
            '{"reply_text":"重试回复","reply_to_message_id":"bad2"}'
        )
        result = FakeResult('{"reply_text":"原回复","reply_to_message_id":"bad"}')
        event = FakeEvent()
        await main._apply_structured_reply(event, result)
        self.assertEqual(len(result.chain), 1)
        self.assertIsInstance(result.chain[0], Plain)
        self.assertEqual(result.chain[0].text, "重试回复")
        self.assertFalse(any(isinstance(item, (Reply, At)) for item in result.chain))
        self.assertEqual(event.get_extra("_livinghello_structured_final_mode"), "plain")

    async def test_retry_empty_keeps_original_text_without_invalid_id(self):
        main = self._main("")
        result = FakeResult('{"reply_text":"原回复","reply_to_message_id":"bad"}')
        event = FakeEvent()
        await main._apply_structured_reply(event, result)
        self.assertEqual(len(result.chain), 1)
        self.assertIsInstance(result.chain[0], Plain)
        self.assertEqual(result.chain[0].text, "原回复")
        self.assertFalse(any(isinstance(item, (Reply, At)) for item in result.chain))

    async def test_group_retry_renders_only_allowed_mention(self):
        main = self._main(
            '{"reply_text":"收到","reply_to_message_id":"m1","mention_user_ids":["u2"]}'
        )
        result = FakeResult('{"reply_text":"原回复","reply_to_message_id":"bad"}')
        event = FakeEvent(message_type=MessageType.GROUP_MESSAGE,
                          messages=[At(qq="u2")])
        await main._apply_structured_reply(event, result)
        self.assertIsInstance(result.chain[0], Reply)
        self.assertIsInstance(result.chain[1], At)
        self.assertEqual(str(result.chain[1].qq), "u2")
        self.assertEqual(result.chain[2].text, "收到")

    def test_retry_prompt_has_ids_but_no_tool_schema(self):
        prompt = structured_retry_prompt(
            "unknown_reply_to", allowed_reply_ids={"m1"},
            allowed_mention_ids={"u2"}, original_text="原回复",
        )
        self.assertIn("unknown_reply_to", prompt)
        self.assertIn("m1", prompt)
        self.assertIn("u2", prompt)
        self.assertNotIn("parameters", prompt)
        self.assertNotIn("工具说明", prompt)
        self.assertLess(len(prompt), 1200)


if __name__ == "__main__":
    unittest.main()
