import asyncio
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, patch

from images import guard_media as media


class Picture:
    def __init__(self, url):
        self.url = self.file = url

    def model_dump(self):
        return {"url": self.url}

    async def convert_to_file_path(self):
        return self.url


class Quote:
    def __init__(self, *parts):
        self.chain = list(parts)


class QuoteDownloadTests(IsolatedAsyncioTestCase):
    def setUp(self):
        filters = SimpleNamespace(CustomFilter=object, custom_filter=lambda cls: cls())
        self.guard = media.quoted_image_filter(filters, Picture, Quote)
        self.original = Picture("https://example.invalid/photo")
        self.local = Picture("/tmp/local")
        self.quote = Quote(self.original, self.local)
        self.event = SimpleNamespace(
            get_platform_name=lambda: "aiocqhttp", is_private_chat=lambda: True,
            get_messages=lambda: [self.quote, self.original],
        )

    def apply(self):
        self.assertTrue(self.guard.filter(self.event, {}))
        return self.quote.chain[0]

    async def test_only_private_qq_remote_quotes(self):
        self.event.is_private_chat = lambda: False
        self.assertIs(self.apply(), self.original)
        self.event.is_private_chat = lambda: True
        self.event.get_platform_name = lambda: "webchat"
        self.assertIs(self.apply(), self.original)
        self.event.get_platform_name = lambda: "aiocqhttp"
        part = self.apply()
        self.assertIsNot(part, self.original)
        self.assertIs(part, self.apply())
        self.assertIs(self.quote.chain[1], self.local)
        self.assertIs(self.event.get_messages()[1], self.original)

    async def test_stall_is_cancelled_then_one_success(self):
        part = self.apply()
        calls = []

        async def fetch():
            if not calls:
                try:
                    await asyncio.Event().wait()
                finally:
                    calls.append("cancelled")
            calls.append("complete")
            return "/tmp/complete"

        with patch.object(Picture, "convert_to_file_path", side_effect=fetch), \
                patch.object(media, "QUOTE_FETCH_SECONDS", 0.02):
            self.assertEqual(await part.convert_to_file_path(), "/tmp/complete")
        self.assertEqual(calls, ["cancelled", "complete"])
        self.assertFalse(media.quoted_image_failed(self.event))

    async def test_bounded_failure_stops_before_model(self):
        from main import Main
        part = self.apply()
        with patch.object(Picture, "convert_to_file_path", side_effect=asyncio.TimeoutError) as fetch:
            for _ in range(2):
                with self.assertRaises(OSError):
                    await part.convert_to_file_path()
            self.assertEqual(fetch.await_count, 2)
        self.assertTrue(media.quoted_image_failed(self.event))
        self.event.send = AsyncMock()
        self.event.stop_event = lambda: setattr(self.event, "stopped", True)
        plugin = SimpleNamespace(
            _is_onebot_poke=lambda e: False,
            _delivery=lambda: SimpleNamespace(notice=lambda e: False),
            _event_policy=lambda e: dict(read_allowed=True, reply_allowed=True),
        )
        await Main.check_incoming_message_policy(plugin, self.event)
        self.assertTrue(self.event.stopped)
        self.event.send.assert_awaited_once()

    async def test_permanent_failure_and_cancellation(self):
        part = self.apply()
        with patch.object(Picture, "convert_to_file_path", side_effect=asyncio.CancelledError) as fetch:
            with self.assertRaises(asyncio.CancelledError):
                await part.convert_to_file_path()
            self.assertEqual(fetch.await_count, 1)
        self.assertFalse(media.quoted_image_failed(self.event))
        with patch.object(Picture, "convert_to_file_path", side_effect=ValueError) as fetch:
            with self.assertRaises(OSError):
                await part.convert_to_file_path()
            self.assertEqual(fetch.await_count, 1)

    async def test_shared_deadline(self):
        self.quote.chain.append(Picture("https://example.invalid/second"))
        first = self.apply()
        with patch.object(media, "QUOTE_TOTAL_SECONDS", 0.005):
            await first.convert_to_file_path()
        await asyncio.sleep(0.01)
        with patch.object(Picture, "convert_to_file_path", return_value="bad") as fetch:
            with self.assertRaises(OSError):
                await self.quote.chain[-1].convert_to_file_path()
            fetch.assert_not_awaited()

    async def test_host_component_preserves_fields_and_hides_budget(self):
        from astrbot.api.message_components import Image, Reply
        if not (hasattr(Image, "model_dump") or hasattr(Image, "dict")):
            self.skipTest("requires AstrBot message components")
        filters = SimpleNamespace(CustomFilter=object, custom_filter=lambda cls: cls())
        guard = media.quoted_image_filter(filters, Image, Reply)
        img = Image(file="qq-image", url="https://example.invalid/test")
        reply = Reply(id="test", chain=[img])
        self.event.get_messages = lambda: [reply]
        self.assertTrue(guard.filter(self.event, {}))
        bounded = reply.chain[0]
        self.assertIsInstance(bounded, Image)
        self.assertIsNot(bounded, img)
        dump = Image.model_dump if hasattr(Image, "model_dump") else Image.dict
        self.assertEqual(dump(bounded), dump(img))
        with patch.object(Image, "convert_to_file_path", side_effect=asyncio.TimeoutError) as fetch:
            with self.assertRaises(OSError):
                await bounded.convert_to_file_path()
            self.assertEqual(fetch.await_count, 2)
        self.assertTrue(media.quoted_image_failed(self.event))
        self.assertEqual(dump(bounded), dump(img))
