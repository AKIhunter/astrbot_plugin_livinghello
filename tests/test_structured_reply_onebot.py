"""结构化 Reply/At 能落到 OneBot v11 段；离线 stub 环境自动跳过。"""
import unittest

try:
    from astrbot.api.event import MessageChain
    from astrbot.api.message_components import At, Plain, Reply
    from astrbot.core.platform.sources.aiocqhttp.aiocqhttp_message_event import (
        AiocqhttpMessageEvent,
    )
except ImportError:  # LH 离线测试的 astrbot stub 不含 OneBot adapter
    AiocqhttpMessageEvent = None


@unittest.skipUnless(AiocqhttpMessageEvent is not None, "astrbot OneBot adapter unavailable")
class StructuredReplyOneBotTest(unittest.IsolatedAsyncioTestCase):
    async def test_reply_at_text_segments(self):
        chain = MessageChain([Reply(id="m1"), At(qq="u2"), Plain(text="收到")])
        segments = await AiocqhttpMessageEvent._parse_onebot_json(chain)
        self.assertEqual(segments[0], {"type": "reply", "data": {"id": "m1"}})
        self.assertEqual(segments[1], {"type": "at", "data": {"qq": "u2"}})
        # OneBot 适配器会在 At 后补一个空格，避免与后续文本粘连。
        self.assertEqual(segments[2], {"type": "text", "data": {"text": " "}})
        self.assertEqual(segments[3], {"type": "text", "data": {"text": "收到"}})


if __name__ == "__main__":
    unittest.main()
