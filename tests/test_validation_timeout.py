"""repair 超时/降级：log-only 不替换，enforce 超时保留原回复。"""
import asyncio
import unittest

from astrbot.api.message_components import Plain
from main import Main


class FakeEvent:
    unified_msg_origin = "test:FriendMessage:10001"

    def __init__(self):
        self.extra = {}

    def get_extra(self, key, default=None):
        return self.extra.get(key, default)

    def set_extra(self, key, value):
        self.extra[key] = value

    def get_message_type(self):
        return "private"

    def get_messages(self):
        return []

    def get_sender_id(self):
        return "10001"

    def get_self_id(self):
        return "bot"


class FakeResult:
    def __init__(self, text):
        self.chain = [Plain(text)]


class SlowProvider:
    async def text_chat(self, **_kwargs):
        await asyncio.sleep(2)


class FakeContext:
    async def get_using_provider_async(self, _umo):
        return SlowProvider()


class ValidationTimeoutTest(unittest.IsolatedAsyncioTestCase):
    def _main(self, mode, fallback=False):
        main = Main.__new__(Main)
        main.config = {
            "content_validation_mode": mode,
            "content_validation_repair_timeout_seconds": 1,
            "content_validation_fallback_enabled": fallback,
        }
        main.context = FakeContext()
        main._content_sources = lambda _event: []
        main._image_validation_status = lambda _event: ""
        return main

    async def test_log_mode_keeps_original(self):
        main = self._main("log")
        result = FakeResult("我查完了")
        event = FakeEvent()
        self.assertTrue(await main._validate_before_send(event, result))
        self.assertEqual(result.chain[0].text, "我查完了")
        self.assertEqual(event.get_extra("_livinghello_content_repair"), "log_only")

    async def test_repair_timeout_keeps_original_without_fallback(self):
        main = self._main("enforce", fallback=False)
        result = FakeResult("我查完了")
        event = FakeEvent()
        self.assertTrue(await main._validate_before_send(event, result))
        self.assertEqual(result.chain[0].text, "我查完了")
        self.assertEqual(event.get_extra("_livinghello_content_repair"), "kept_original")


if __name__ == "__main__":
    unittest.main()
