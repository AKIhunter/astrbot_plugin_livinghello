"""引用成图宿主本地化失败时的回执找回、reference_missing 失败归类与补引用 prompt。"""
import json
import logging
import time
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock

from astrbot.api.message_components import Image, Plain, Reply
from images.guard_image_settings import ImageSettings
from images.continuation import CID
from images.reference_choice import Choices, SELECTED

PROMPT = ("浅色地毯上W形坐，两只脚掌朝镜头。黑色蕾丝吊带睡裙，低胸贴身，裙摆堆在腿根；"
          "白色连裤丝袜包住整只脚。半眯眼眼神勾人地看镜头，全身入镜，白布幕前。")


class Event:
    unified_msg_origin = "test:FriendMessage:user-one"

    def __init__(self, mid="message-one", components=None):
        self.message_obj = SimpleNamespace(message_id=mid)
        self.extra = {}
        self.components = components or []
        self.send = AsyncMock(return_value=True)

    def get_extra(self, key, default=None):
        return self.extra.get(key, default)

    def set_extra(self, key, value):
        self.extra[key] = value

    def get_sender_id(self):
        return "user-one"

    def get_messages(self):
        return self.components

    def chain_result(self, chain):
        return SimpleNamespace(chain=chain)


class ReceiptRecoveryTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.folder = TemporaryDirectory()
        self.addCleanup(self.folder.cleanup)
        self.native = SimpleNamespace(provider_config=dict(id="native-image", type="openai",
            api_base="https://example.invalid/v1", key=["secret-marker"]),
            get_model=lambda: "image-one")
        self.router = SimpleNamespace(provider_config=dict(id="router", type="multi_api_router"),
            upstreams=[SimpleNamespace(client=self.native, slot=2, name="绘图上游")])
        self.context = SimpleNamespace(get_all_providers=lambda: [self.native, self.router],
                                       get_registered_star=lambda _: self.fail("不得依赖BiliBot"))
        self.plugin = SimpleNamespace(context=self.context, data_dir=Path(self.folder.name),
            config={}, _delivery=lambda: SimpleNamespace(recalled=lambda e: False),
            _judged_event=lambda e: False, _gate_mode=lambda: "enforce")
        self.service = ImageSettings(self.plugin)
        self.service.ensure_tool = lambda: object()
        self.service.values.update(enabled=True, provider_id="native-image", daily_limit=2)
        self.output = Path(self.folder.name) / "generated.png"
        self.output.write_bytes(b"\x89PNG\r\n\x1a\n" + b"test-image")
        self.service._request = AsyncMock(return_value=(self.output, "一只橙色猫"))
        self.plugin._image_generation = lambda: self.service
        self.plugin.logger = logging.getLogger("livinghello-image-offline")

    def quoted_event(self, mid="m-quote", quote_id="-895395056", image_file="3881afe897249ea4c18c94d2bc88ec87.png"):
        quoted = Reply(id=quote_id, sender_id="bot", chain=[Image(file=image_file)])
        event = Event(mid=mid, components=[quoted])
        event.set_extra("_livinghello_fragment_sources", (event,))
        return event

    def save_sent_receipt(self, request_id, platform_message_id, path):
        with self.service._connect() as db:
            db.execute(
                "INSERT OR REPLACE INTO image_receipts(request_id, scope, status, payload, updated, settled) "
                "VALUES(?,?,?,?,?,?)",
                (request_id, "scope", "sent", json.dumps({
                    "request_id": request_id, "status": "sent",
                    "platform_message_id": platform_message_id,
                    "path": str(path)}, ensure_ascii=False), time.time(), 1))

    async def test_prepare_recovers_quoted_bot_image_from_receipt(self):
        self.save_sent_receipt("req-0313", "-895395056", self.output)
        event = self.quoted_event()
        reply = await self.service.prepare_image_job(event, PROMPT, True)
        job = event.get_extra("_livinghello_image_job")
        self.assertEqual(job["status"], "prepared")
        self.assertIsNotNone(job.get("reference"))
        self.assertEqual(job["reference"][0], self.output.read_bytes())
        self.assertIn("生图已准备", reply)
        self.service._request.assert_not_awaited()

    async def test_generate_uses_receipt_reference_when_host_image_unreadable(self):
        self.save_sent_receipt("req-0313", "-895395056", self.output)
        event = self.quoted_event()
        result = await self.service.generate(event, PROMPT, True)
        self.assertIn("照片已经拍好了", result)
        self.service._request.assert_awaited_once()
        self.assertIsNotNone(self.service._request.await_args.args[3])

    async def test_missing_reference_is_explicit_failure_not_result_unknown(self):
        event = self.quoted_event(quote_id="-1", image_file="missing.png")
        result = await self.service.generate(event, PROMPT, True)
        self.assertEqual(result, "这张照片我这边没打开，你重新发我一下原图？")
        failure = event.get_extra("_livinghello_image_failure")
        self.assertEqual(failure["kind"], "reference_missing")
        self.assertEqual(failure["failure_class"], "reference_missing")
        self.service._request.assert_not_awaited()
        with self.service._connect() as db:
            rows = db.execute("SELECT payload FROM image_receipts WHERE status='failed'").fetchall()
        self.assertTrue(any(json.loads(row[0]).get("kind") == "reference_missing" for row in rows))

    def test_resume_keeps_fresh_full_prompt_over_waiting_user_words(self):
        choices = Choices()
        first = Event(mid="m-0322")
        first.set_extra(CID, "cid-1")
        choices.unreadable(first, "这不是一模一样嘛 换套骚点的衣服宝贝", "livinghello")
        event = self.quoted_event(mid="m-0323")
        event.set_extra(CID, "cid-1")
        args = {"material_choice": "resume", "material_source": "quoted",
                "use_reference": True, "prompt": PROMPT}
        self.assertIsNone(choices.resolve(event, args))
        self.assertEqual(args["prompt"], PROMPT)
        self.assertIsNotNone(event.get_extra(SELECTED))


if __name__ == "__main__":
    unittest.main()
